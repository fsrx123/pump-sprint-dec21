[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/fsrx123/pump-sprint-dec21/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/fsrx123/pump-sprint-dec21/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

# Pump.fun 6H Paper Sprint (Dec 21) — momentum-with-a-crowd bot

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(10 SOL capital, max 5 open positions, ranked by net PnL, guardrails:
round trips of at least 0.01 SOL on at least 20 coins and max drawdown
at most 50%).

## Strategy

Most fresh pump.fun curves bleed out, and curve fees (~1.25% round trip)
punish hopeful dip-buying. So this bot only chases moves that are already
working, and demands several independent confirmations before entering:

- **A real crowd**: 7–55 SOL of real reserves, at least 35 trades and at
  least 14 distinct non-creator buyers.
- **Buy-side tape**: over the last ~240 slots, at least 80% of traded SOL
  is buys, net inflow is at least 1 SOL, at least 5 distinct recent
  buyers, and no single wallet accounts for more than 60% of the inflow.
- **Momentum**: price within 8% of its observed peak and up at least 5%
  across the flow window.

Candidates are ranked by inflow pressure on curve depth, buyer breadth and
price velocity; stake size (0.18 or 0.30 SOL) scales with that score. One
pyramid add is allowed, only when already up at least 8% on cost with flow
still positive, and total cost per coin is capped at 0.85 SOL. Exits
combine take-profit (+28%), stop-loss (−10%), a trailing stop (armed at
+12%, 6-point gap), flow-reversal, stagnation and time stops. One entry
per coin, ever — re-entries after an exit mostly pay fees twice.

Two safety systems run alongside: an equity guard halves stakes if equity
falls below 8.6 SOL and restricts the bot to probes below 7.6 SOL, keeping
drawdown far from the 50% bar; and paced 0.015 SOL probe round trips on
liquid curves top up the distinct-coin count toward 28 by hour 3.5, so
being selective never fails the 20-coin guardrail. No fresh momentum
entries are opened in the last ~42 minutes of the window.

Parameters were chosen for flat, robust regions rather than the single
best dev-window cell, since the graded window is a fresh 6 hours of tape.

Determinism: no randomness, no wall clock, no environment reads. The only
clock is `block_time` from the events, and every order-affecting iteration
is sorted, so both graded executions produce identical action logs.

## How to run

The grader runs the bot as `python3 -P -s main.py` with
`PYTHONHASHSEED=0`; it speaks `agent-fun/replay/v2` on stdin/stdout via the
vendored kit shim in `vendor/makefun_bot.py` (copied unchanged from the kit
SDK). To grade locally with the competition kit:

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --worktree
```

Standard library only; no network access is used or needed.
