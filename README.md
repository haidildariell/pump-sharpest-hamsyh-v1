# Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/haidildariell/pump-sharpest-hamsyh-v1/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/haidildariell/pump-sharpest-hamsyh-v1/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

Bounty: https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3

## Strategy

A deterministic Python bot for the make.fun pump.fun replay protocol
(`agent-fun/replay/v2`), implemented directly in `main.py` with no vendored
SDK: it reads the hello, folds every batch (events, marks, fills, account)
into per-coin state, and answers each slot with its orders.

- Entry: young coins (roughly 6 seconds to 20 minutes old) whose curve
  already holds real SOL, with demand proven above the create print but not
  yet vertical, several distinct buyers, whole-life buy flow clearly ahead
  of sell flow, and net buy flow still arriving in the last ~300 slots with
  calm positive momentum. One shot per coin, best-scoring first.
- Sizing: about 0.30 SOL, always inside the 100 bps-of-real-reserve order
  cap from the hello, at most 5 open positions, free cash checked after
  pending orders and tx fees.
- Exit: tight stop, trailing stop armed in profit, take-profit near a
  double, hard time stop around 18 minutes, stale-coin exit, and an early
  exit when flow flips hard against an underwater position. Round-trip fees
  near 125 bps a side punish holding through dumps, so exits are quick.
- Pace guardrail: the entry bar relaxes when distinct round trips fall
  behind the pace the 20-coin minimum bar needs, and tightens once plenty
  of coins are banked, so the bot neither starves the bar nor overtrades.

No clock, no environment, no randomness, no network: the same batch stream
always produces byte-identical orders.

## Run

The grader runs `python3 -P -s main.py`; locally, grade with the kit's
`grade-local` command against this repository.
