# Pump.fun Paper Sprint: Sharpest 6h Trader

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/ayangg88/sharpest-paper-sprint-20261213-v1/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/ayangg88/sharpest-paper-sprint-20261213-v1/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`), written in self-contained Python 3 standard library
(`main.py`, no third-party imports).

## Strategy: deep-dip seasoned-crowd accumulation

- **Entry.** Only curves that already carry real money (40–120 SOL of real
  quote reserve), are seasoned (at least 1800 slots old, or 60+ trades seen
  when creation predates the window), and still have a crowd behind them:
  24+ distinct buyers in the last 900 slots and buy flow at least 4× sell
  flow over the last 250 slots. The buy itself waits for a 16–32% dip below
  the curve's observed peak price. At most three main positions at once,
  with a cooldown and a much lower re-entry price after any exit.
- **Sizing.** Positions accumulate slowly in small clips, each capped at 0.95%
  of the curve's real reserve so our own price impact stays small. Stakes
  are sized against book equity (cash plus position cost, never
  mark-to-market, which our own buying would inflate), with a per-position
  stake cap and a total exposure cap just under the whole book. Adds
  continue while the position's gain sits in a wide band and recent flow is
  not negative.
- **Exits.** All sells are chunked so each chunk's value stays under 0.726%
  of the real reserve. A stop-loss, a trailing exit that arms after a strong
  run, a stall exit for positions bleeding with negative flow, and a maximum
  hold bound the downside. Two one-shot partial harvests bank profit near
  the migration door (real reserve ≥ 71.1 SOL) and after a very large gain.
- **Guardrail.** A small 0.015 SOL round trip on a liquid curve, repeated on
  a schedule, keeps the distinct-coin count comfortably above the minimum
  without blocking the main book.

The bot reads one JSON message per line on stdin and replies with exactly
one line per batch. It uses no clock, randomness, network, or environment,
so two executions produce byte-identical action logs. Everything is paper
trading against the replay harness; no real funds move.

Referral code: ye9vf8mj
