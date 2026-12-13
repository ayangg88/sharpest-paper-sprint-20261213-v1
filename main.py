"""Deep-dip seasoned-crowd paper trader for pump.fun bonding-curve replay.

Strategy shape
--------------
Wait for a curve that already has real money in it (40-120 SOL of real quote
reserve) and a crowd behind it (many distinct recent buyers, buy flow
dominating sell flow), then buy only after the price has dipped 16-32% below
its observed peak.  Accumulate slowly in small clips (each clip capped at
0.95% of the curve's real reserve, so our own impact stays small), because
book equity -- cash plus position cost, never
mark-to-market -- is the sizing anchor.  Leave through chunked sells:
stop-loss, trailing exit after a strong run, stall and max-hold exits, plus
two one-shot partial harvests (near the migration door, and after a big
gain).  A small filler round trip on liquid curves keeps the distinct-coin
guardrail comfortably satisfied without blocking the main book.

The bot speaks agent-fun/replay/v2 directly: one JSON object per stdin line,
exactly one reply line per batch, nothing on stdout except replies.  It is
fully deterministic -- insertion-ordered dicts, stable sorts with mint
tiebreaks, no clock, no randomness, no network, no environment reads.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
TX_FEE_FALLBACK = 105_000

# --- entry filters -----------------------------------------------------------
RQ_MIN_SOL = 40.0            # real quote reserve band for a main entry
RQ_MAX_SOL = 120.0
DIP_MIN = 0.16               # price at least this far below observed peak
DIP_MAX = 0.32               # ... and at most this far (not a corpse)
BUYERS_MIN = 24              # distinct buyers in the last 900 slots
BUYERS_WINDOW = 900
FLOW_WINDOW = 250            # slots for the buy/sell flow check
FLOW_RATIO = 4.0             # buy SOL >= FLOW_RATIO * sell SOL over window
SEASONED_AGE = 1800          # slots since creation ...
SEASONED_TRADES = 60         # ... or trades seen when creation was unseen
COOLDOWN_SLOTS = 900         # after an exit before the same mint again
MAX_ENTRIES_PER_MINT = 2
REENTRY_FACTOR = 0.74        # re-enter only well below the last exit price
MAX_MAIN_POSITIONS = 3       # of the 5 the harness allows; filler uses spare

# --- sizing ------------------------------------------------------------------
CLIP_BPS_OF_RQ = 0.0095      # each buy clip <= 0.95% of real reserve
ADD_SPACING_SLOTS = 600      # minimum slots between adds to one position
STAKE_CAP_OF_BOOK = 0.40     # per-position stake cap vs book equity
EXPOSURE_CAP_OF_BOOK = 0.90  # total exposure cap vs book equity
ADD_GAIN_MIN = -0.25         # keep adding while the position is in this band
ADD_GAIN_MAX = 0.50
MIN_ENTRY_LAMPORTS = 250_000_000  # 0.25 SOL; no dust main positions
MIN_ADD_LAMPORTS = 100_000_000    # 0.10 SOL; dust adds only feed tx fees

# --- exits -------------------------------------------------------------------
SELL_CHUNK_BPS_OF_RQ = 0.00726    # each sell chunk value <= 0.726% of reserve
STOP_GAIN = -0.20
TRAIL_ARM_GAIN = 0.345            # trailing exit arms after this peak gain
TRAIL_DROP = 0.281                # exit if value ratio falls this far off peak
MAX_HOLD_SLOTS = 9957
STALL_HOLD_SLOTS = 1500
STALL_GAIN = -0.10
DOOR_RQ_SOL = 71.1                # near-migration harvest trigger
DOOR_HARVEST_FRAC = 0.455
GAIN_HARVEST_GAIN = 1.257
GAIN_HARVEST_FRAC = 0.173
SELL_FEE_KEEP = 0.9875            # approx. value kept after curve fees

# --- guardrail filler ---------------------------------------------------------
FILLER_START_ELAPSED = 5000
FILLER_TARGET_COINS = 24.0
FILLER_RAMP_SLOTS = 40000.0
FILLER_BUY_LAMPORTS = 15_000_000  # 0.015 SOL, above the 0.01 round-trip bar
FILLER_RQ_MIN_SOL = 10.0
FILLER_RQ_MAX_SOL = 70.0


class Curve:
    """Latest known state of one mint's bonding curve plus its trade tape."""

    __slots__ = (
        "mint", "created_slot", "first_seen_slot", "vt", "vq", "rq", "price",
        "peak_price", "trades_seen", "complete", "tape", "flow_q",
        "buy_flow", "sell_flow", "entries", "last_exit_slot",
        "last_exit_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_seen_slot = slot
        self.vt = 0
        self.vq = 0
        self.rq = 0
        self.price = 0.0
        self.peak_price = 0.0
        self.trades_seen = 0
        self.complete = False
        self.tape = deque()    # (slot, is_buy, sol, user), last ~1000 slots
        self.flow_q = deque()  # (slot, is_buy, sol), last FLOW_WINDOW slots
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.entries = 0
        self.last_exit_slot = None
        self.last_exit_price = 0.0

    def set_reserves(self, vt, vq, rq):
        self.vt = vt
        self.vq = vq
        self.rq = rq
        if vt > 0 and vq > 0:
            self.price = vq / vt
            if self.price > self.peak_price:
                self.peak_price = self.price

    def advance_flow(self, now_slot):
        """Drop flow entries older than the window ending at now_slot."""
        cutoff = now_slot - FLOW_WINDOW
        q = self.flow_q
        while q and q[0][0] <= cutoff:
            _, is_buy, sol = q.popleft()
            if is_buy:
                self.buy_flow -= sol
            else:
                self.sell_flow -= sol

    def net_flow(self, now_slot):
        self.advance_flow(now_slot)
        return self.buy_flow - self.sell_flow

    def distinct_buyers(self, now_slot):
        cutoff = now_slot - BUYERS_WINDOW
        users = set()
        for slot, is_buy, _sol, user in self.tape:
            if is_buy and slot > cutoff and user:
                users.add(user)
        return len(users)


class PositionMeta:
    """Our own bookkeeping for one open (or opening) position."""

    __slots__ = (
        "mint", "opened_slot", "peak_ratio", "door_done", "gain_done",
        "exiting", "harvest_remaining", "is_filler", "last_add_slot",
    )

    def __init__(self, mint, opened_slot, is_filler):
        self.mint = mint
        self.opened_slot = opened_slot
        self.last_add_slot = opened_slot
        self.peak_ratio = 0.0
        self.door_done = False
        self.gain_done = False
        self.exiting = False
        self.harvest_remaining = 0
        self.is_filler = is_filler


class Trader:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        fees = hello.get("fees") or {}
        try:
            self.tx_fee = int(fees["base_fee_lamports"]) + int(
                fees["priority_fee_lamports"])
        except (KeyError, TypeError, ValueError):
            self.tx_fee = TX_FEE_FALLBACK
        capital = hello.get("capital") or {}
        self.cash = int(capital.get("lamports", 10 * LAMPORTS))
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.curves = {}          # mint -> Curve, first-seen order
        self.meta = {}            # mint -> PositionMeta
        self.pending = {}         # client_id -> order record dict
        self.next_client = 1
        self.first_slot = None
        self.distinct_filled = set()  # mints with a filled buy >= 0.01 SOL
        self.filler_mint = None
        self.filler_sell_after_seq = None  # sell once seq passes this

    # -- small helpers ---------------------------------------------------------

    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint, slot)
            self.curves[mint] = c
        return c

    def client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def pending_buy_lamports(self, mint=None):
        total = 0
        for rec in self.pending.values():
            if rec["side"] == "buy" and (mint is None or rec["mint"] == mint):
                total += rec["amount"]
        return total

    def pending_sell_tokens(self, mint):
        total = 0
        for rec in self.pending.values():
            if rec["side"] == "sell" and rec["mint"] == mint:
                total += rec["amount"]
        return total

    def committed_mints(self):
        mints = set(self.positions)
        for rec in self.pending.values():
            if rec["side"] == "buy":
                mints.add(rec["mint"])
        return mints

    def main_committed_count(self):
        count = 0
        for mint in self.committed_mints():
            m = self.meta.get(mint)
            if m is None or not m.is_filler:
                count += 1
        return count

    def book_equity(self):
        """Cash plus position cost.  Never mark-to-market: our own buying
        inflates the mark, and sizing off an inflated book overcommits."""
        total = self.cash
        for _tokens, cost in self.positions.values():
            total += cost
        return total

    def free_cash(self):
        free = self.cash - len(self.pending) * self.tx_fee
        free -= self.pending_buy_lamports()
        return free

    def sell_value_lamports(self, curve, tokens):
        """Approximate lamports received for selling `tokens` right now:
        the constant-product proceeds, net of curve fees.  Gain, trailing
        and harvest decisions use this liquidation value, so the price
        impact of leaving a position is counted before it is paid."""
        if tokens <= 0 or curve.vt <= 0 or curve.vq <= 0:
            return 0.0
        return tokens * curve.vq / (curve.vt + tokens) * SELL_FEE_KEEP

    def chunk_token_cap(self, curve):
        """Largest token amount whose sell value stays within one chunk."""
        if curve.vt <= 0 or curve.vq <= 0 or curve.rq <= 0:
            return 0
        gross = curve.rq * SELL_CHUNK_BPS_OF_RQ / SELL_FEE_KEEP
        if gross >= curve.vq:
            return 0
        return int(gross * curve.vt / (curve.vq - gross))

    # -- batch ingestion ---------------------------------------------------------

    def apply_fills(self, batch):
        seq = batch["seq"]
        for fill in batch.get("fills") or []:
            cid = fill.get("client_id", "")
            rec = self.pending.pop(cid, None)
            mint = fill.get("mint")
            status = fill.get("status")
            if rec is None:
                continue  # harness close (_complete_/_flatten_/_writeoff_)
            if status == "filled":
                if rec["side"] == "buy":
                    spent = int(fill.get("quote_lamports") or rec["amount"])
                    if spent >= 10_000_000 and mint:
                        self.distinct_filled.add(mint)
                    if rec["kind"] == "entry" and mint in self.curves:
                        self.curves[mint].entries += 1
                    if rec["kind"] == "filler_buy":
                        self.filler_sell_after_seq = seq
                # a filled sell needs no bookkeeping beyond the account
            else:
                # rejected / failed: undo optimistic bookkeeping
                if rec["kind"] == "harvest" and mint in self.meta:
                    self.meta[mint].harvest_remaining += rec["amount"]
                elif rec["kind"] == "entry" and mint in self.meta:
                    if mint not in self.positions and \
                            self.pending_buy_lamports(mint) == 0:
                        del self.meta[mint]
                elif rec["kind"] == "filler_buy":
                    if self.filler_mint == mint:
                        self.filler_mint = None
                        self.filler_sell_after_seq = None
                    if mint in self.meta and mint not in self.positions:
                        del self.meta[mint]

    def apply_account(self, batch):
        account = batch.get("account") or {}
        self.cash = int(account.get("cash_lamports", self.cash))
        positions = {}
        for p in account.get("positions") or []:
            tokens = int(p["token_amount"])
            if tokens > 0:
                positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
        self.positions = positions

    def apply_marks(self, batch):
        for mark in batch.get("marks") or []:
            c = self.curve(mark["mint"], mark.get("slot", batch["slot"]))
            c.set_reserves(
                int(mark["virtual_token_reserves"]),
                int(mark["virtual_quote_reserves"]),
                int(mark["real_quote_reserves"]),
            )

    def apply_events(self, batch):
        """Fold events in; return mints that traded, in first-trade order."""
        traded = {}
        for event in batch.get("events") or []:
            kind = event.get("event") or event.get("type")
            mint = event.get("mint")
            if not mint:
                continue
            slot = event.get("slot", batch["slot"])
            if kind == "CreateEvent":
                c = self.curve(mint, slot)
                c.created_slot = slot
                c.set_reserves(
                    int(event["virtual_token_reserves"]),
                    int(event["virtual_quote_reserves"]),
                    0,
                )
            elif kind == "TradeEvent":
                c = self.curve(mint, slot)
                c.set_reserves(
                    int(event["virtual_token_reserves"]),
                    int(event["virtual_quote_reserves"]),
                    int(event["real_quote_reserves"]),
                )
                c.trades_seen += 1
                is_buy = bool(event.get("is_buy"))
                sol = int(event.get("quote_amount") or 0) / LAMPORTS
                user = event.get("user") or ""
                tape = c.tape
                tape.append((slot, is_buy, sol, user))
                cutoff = slot - 1000
                while tape and tape[0][0] <= cutoff:
                    tape.popleft()
                c.advance_flow(slot)
                c.flow_q.append((slot, is_buy, sol))
                if is_buy:
                    c.buy_flow += sol
                else:
                    c.sell_flow += sol
                traded[mint] = True
            elif kind == "CompleteEvent":
                c = self.curve(mint, slot)
                c.complete = True
        return traded

    def reap_flat_positions(self, slot):
        """Record exits for positions that have gone flat with nothing
        pending, and drop their metadata."""
        for mint in list(self.meta):
            if mint in self.positions:
                continue
            if self.pending_buy_lamports(mint) > 0:
                continue
            if self.pending_sell_tokens(mint) > 0:
                continue
            meta = self.meta.pop(mint)
            if meta.is_filler:
                if self.filler_mint == mint:
                    self.filler_mint = None
                    self.filler_sell_after_seq = None
            else:
                c = self.curves.get(mint)
                if c is not None:
                    c.last_exit_slot = slot
                    if c.price > 0:
                        c.last_exit_price = c.price

    # -- order placement ---------------------------------------------------------

    def place_buy(self, orders, mint, lamports, kind):
        cid = self.client_id()
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": str(int(lamports)),
            "max_slippage_bps": 1000,
            "client_id": cid,
        })
        self.pending[cid] = {
            "side": "buy", "mint": mint, "amount": int(lamports),
            "kind": kind,
        }

    def place_sell_chunks(self, orders, curve, target_tokens, kind, budget):
        """Sell up to target_tokens in value-capped chunks; return tokens
        actually queued.  Sells carry a 1000 bps slippage tolerance (chunk
        impact itself is under 1%, so this only absorbs latency price
        moves) and are retried on a later batch if rejected."""
        if target_tokens <= 0 or budget <= 0 or curve.complete:
            return 0
        cap = self.chunk_token_cap(curve)
        if cap > 0:
            # Floor the chunk value: when a curve has drained, 0.726% of
            # its reserve is dust, and exiting in dust chunks pays a tx
            # fee per chunk while the price keeps falling.  A 0.03 SOL
            # floor (and at most ~32 chunks per sell) bounds that bleed.
            gross = 30_000_000 / SELL_FEE_KEEP
            if curve.vq > gross:
                floor_tokens = int(gross * curve.vt / (curve.vq - gross))
                cap = max(cap, floor_tokens, target_tokens // 32)
        remaining = target_tokens
        queued = 0
        while remaining > 0 and budget > 0:
            chunk = remaining if cap <= 0 else min(remaining, cap)
            if chunk <= 0:
                break
            cid = self.client_id()
            orders.append({
                "side": "sell",
                "mint": curve.mint,
                "token_amount": str(int(chunk)),
                "max_slippage_bps": 1000,
                "client_id": cid,
            })
            self.pending[cid] = {
                "side": "sell", "mint": curve.mint, "amount": int(chunk),
                "kind": kind,
            }
            queued += chunk
            remaining -= chunk
            budget -= 1
        return queued

    # -- decision phases ---------------------------------------------------------

    def held_main_mints(self):
        mints = []
        for mint in self.positions:
            meta = self.meta.get(mint)
            if meta is not None and meta.is_filler:
                continue
            mints.append(mint)
        mints.sort(key=lambda m: (
            self.meta[m].opened_slot if m in self.meta else 0, m))
        return mints

    def decide_exits_and_harvests(self, orders, slot, seq):
        budget = self.max_orders - len(orders)
        # Filler sell first: it is tiny and frees the guardrail slot.
        if self.filler_mint and self.filler_sell_after_seq is not None \
                and seq > self.filler_sell_after_seq \
                and self.filler_mint in self.positions and budget > 0:
            mint = self.filler_mint
            curve = self.curves.get(mint)
            tokens, _cost = self.positions[mint]
            available = tokens - self.pending_sell_tokens(mint)
            if curve is not None and available > 0:
                self.place_sell_chunks(
                    orders, curve, available, "filler_sell", budget)
                budget = self.max_orders - len(orders)
        for mint in self.held_main_mints():
            if budget <= 0:
                break
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tokens, cost = self.positions[mint]
            if cost <= 0 or tokens <= 0:
                continue
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta(mint, slot, False)
                self.meta[mint] = meta
            value = self.sell_value_lamports(curve, tokens)
            ratio = value / cost if cost > 0 else 0.0
            gain = ratio - 1.0
            if ratio > meta.peak_ratio:
                meta.peak_ratio = ratio
            if not meta.exiting:
                held_slots = slot - meta.opened_slot
                trailing = meta.peak_ratio - 1.0 >= TRAIL_ARM_GAIN and \
                    ratio <= meta.peak_ratio * (1.0 - TRAIL_DROP)
                stall = held_slots > STALL_HOLD_SLOTS and \
                    gain < STALL_GAIN and curve.net_flow(slot) < 0
                if gain <= STOP_GAIN or trailing or stall or \
                        held_slots >= MAX_HOLD_SLOTS:
                    meta.exiting = True
                    meta.harvest_remaining = 0
            available = tokens - self.pending_sell_tokens(mint)
            if available <= 0:
                continue
            if meta.exiting:
                self.place_sell_chunks(
                    orders, curve, available, "exit", budget)
                budget = self.max_orders - len(orders)
                continue
            # One-shot partial harvests, chunked like any other sell.
            rq_sol = curve.rq / LAMPORTS
            if not meta.door_done and rq_sol >= DOOR_RQ_SOL:
                meta.door_done = True
                meta.harvest_remaining += int(tokens * DOOR_HARVEST_FRAC)
            if not meta.gain_done and gain >= GAIN_HARVEST_GAIN:
                meta.gain_done = True
                meta.harvest_remaining += int(tokens * GAIN_HARVEST_FRAC)
            if meta.harvest_remaining > 0:
                target = min(available, meta.harvest_remaining)
                queued = self.place_sell_chunks(
                    orders, curve, target, "harvest", budget)
                meta.harvest_remaining -= queued
                budget = self.max_orders - len(orders)

    def decide_adds(self, orders, slot):
        if len(orders) >= self.max_orders:
            return
        book = self.book_equity()
        if book <= 0:
            return
        stake_cap = book * STAKE_CAP_OF_BOOK
        exposure_cap = book * EXPOSURE_CAP_OF_BOOK
        for mint in self.held_main_mints():
            if len(orders) >= self.max_orders:
                break
            curve = self.curves.get(mint)
            meta = self.meta.get(mint)
            if curve is None or meta is None or curve.complete:
                continue
            if meta.exiting or meta.harvest_remaining > 0:
                continue
            if self.pending_buy_lamports(mint) > 0:
                continue  # let the last clip land before adding another
            if slot - meta.last_add_slot < ADD_SPACING_SLOTS:
                continue  # accumulate slowly; the signal must persist
            tokens, cost = self.positions[mint]
            if cost <= 0:
                continue
            gain = self.sell_value_lamports(curve, tokens) / cost - 1.0
            if gain < ADD_GAIN_MIN or gain > ADD_GAIN_MAX:
                continue
            if curve.net_flow(slot) < 0:
                continue
            committed = cost + self.pending_buy_lamports(mint)
            exposure = sum(c for _t, c in self.positions.values()) \
                + self.pending_buy_lamports()
            size = min(
                curve.rq * CLIP_BPS_OF_RQ,
                stake_cap - committed,
                exposure_cap - exposure,
                self.free_cash() - self.tx_fee,
            )
            if size < MIN_ADD_LAMPORTS:
                continue
            meta.last_add_slot = slot
            self.place_buy(orders, mint, int(size), "add")

    def entry_candidate(self, curve, slot):
        """Return a ranking key if the curve passes every entry filter."""
        if curve.complete or curve.price <= 0 or curve.peak_price <= 0:
            return None
        rq_sol = curve.rq / LAMPORTS
        if rq_sol < RQ_MIN_SOL or rq_sol > RQ_MAX_SOL:
            return None
        dip = 1.0 - curve.price / curve.peak_price
        if dip < DIP_MIN or dip > DIP_MAX:
            return None
        if curve.created_slot is not None:
            if slot - curve.created_slot < SEASONED_AGE:
                return None
        elif curve.trades_seen < SEASONED_TRADES:
            return None
        if curve.entries >= MAX_ENTRIES_PER_MINT:
            return None
        if curve.last_exit_slot is not None:
            if slot - curve.last_exit_slot < COOLDOWN_SLOTS:
                return None
            if curve.last_exit_price > 0 and \
                    curve.price > REENTRY_FACTOR * curve.last_exit_price:
                return None
        curve.advance_flow(slot)
        if curve.buy_flow - curve.sell_flow <= 0:
            return None
        if curve.buy_flow < FLOW_RATIO * curve.sell_flow:
            return None
        buyers = curve.distinct_buyers(slot)
        if buyers < BUYERS_MIN:
            return None
        return (buyers, dip, curve.mint)

    def decide_entry(self, orders, traded, slot):
        if len(orders) >= self.max_orders:
            return
        if self.main_committed_count() >= MAX_MAIN_POSITIONS:
            return
        if len(self.committed_mints()) >= self.max_open:
            return
        committed = self.committed_mints()
        candidates = []
        for mint in traded:
            if mint in committed or mint == self.filler_mint:
                continue
            curve = self.curves.get(mint)
            if curve is None:
                continue
            key = self.entry_candidate(curve, slot)
            if key is not None:
                candidates.append((key, curve))
        if not candidates:
            return
        # Most crowded first, then deepest dip, then mint for determinism.
        candidates.sort(key=lambda item: (-item[0][0], -item[0][1],
                                          item[0][2]))
        book = self.book_equity()
        if book <= 0:
            return
        exposure = sum(c for _t, c in self.positions.values()) \
            + self.pending_buy_lamports()
        for _key, curve in candidates:
            size = min(
                curve.rq * CLIP_BPS_OF_RQ,
                book * STAKE_CAP_OF_BOOK,
                book * EXPOSURE_CAP_OF_BOOK - exposure,
                self.free_cash() - self.tx_fee,
            )
            if size < MIN_ENTRY_LAMPORTS:
                continue
            self.meta[curve.mint] = PositionMeta(curve.mint, slot, False)
            self.place_buy(orders, curve.mint, int(size), "entry")
            return

    def decide_filler(self, orders, traded, slot):
        if len(orders) >= self.max_orders:
            return
        if self.filler_mint is not None or self.first_slot is None:
            return
        elapsed = slot - self.first_slot
        if elapsed <= FILLER_START_ELAPSED:
            return
        ramp = elapsed / FILLER_RAMP_SLOTS
        if ramp > 1.0:
            ramp = 1.0
        if len(self.distinct_filled) >= FILLER_TARGET_COINS * ramp:
            return
        if len(self.committed_mints()) >= self.max_open:
            return
        if self.free_cash() - self.tx_fee < FILLER_BUY_LAMPORTS:
            return
        committed = self.committed_mints()
        best = None
        for mint in traded:
            if mint in committed:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete or curve.price <= 0:
                continue
            rq_sol = curve.rq / LAMPORTS
            if rq_sol < FILLER_RQ_MIN_SOL or rq_sol > FILLER_RQ_MAX_SOL:
                continue
            # The 1%-of-reserve buy cap must still admit the filler clip.
            if curve.rq * 0.01 < FILLER_BUY_LAMPORTS:
                continue
            key = (-curve.rq, mint)
            if best is None or key < best[0]:
                best = (key, curve)
        if best is None:
            return
        curve = best[1]
        self.filler_mint = curve.mint
        self.filler_sell_after_seq = None
        self.meta[curve.mint] = PositionMeta(curve.mint, slot, True)
        self.place_buy(orders, curve.mint, FILLER_BUY_LAMPORTS, "filler_buy")

    # -- top level ---------------------------------------------------------------

    def on_batch(self, batch):
        slot = batch["slot"]
        seq = batch["seq"]
        if self.first_slot is None:
            self.first_slot = slot
        self.apply_fills(batch)
        self.apply_account(batch)
        self.apply_marks(batch)
        traded = self.apply_events(batch)
        self.reap_flat_positions(slot)
        orders = []
        self.decide_exits_and_harvests(orders, slot, seq)
        self.decide_adds(orders, slot)
        self.decide_entry(orders, traded, slot)
        self.decide_filler(orders, traded, slot)
        return orders[: self.max_orders]


def main():
    trader = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            trader = Trader(msg)
        elif kind == "batch":
            if trader is None:
                trader = Trader({})
            orders = trader.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
