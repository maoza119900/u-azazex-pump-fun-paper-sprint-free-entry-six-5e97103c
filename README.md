# u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/maoza119900/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/maoza119900/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A burst-momentum paper-trading bot for pump.fun tokens, built for make.fun's "Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid" bounty ($2 in USDC). It trades 10 SOL of paper capital against a recorded 6-hour Solana replay, ranked by Net PnL.

## Strategy

Buy the opening burst at the minimum guardrail stake (0.01 SOL), bank +50% fast, and let quiet coins exit near their entry price:

- **Entry** — one per coin: a newly created coin whose price breaks 1.50x its creation price within ~2 minutes, on a pure buy frenzy (no sells yet, ≥2 SOL of buys behind it, buys dominant in volume). The 1.50x level is deliberate: it is the lowest entry that still trades ~23+ distinct coins in every full 6h slice of the dev window, which is what the 20-round-trip guardrail needs. Higher entries are closer to breakeven per trade but make too few trades to clear the guardrail in a 6h window.
- **Exits** — sell all at +50% over entry; hard stop at −20%; trailing stop 25% below the peak since entry; burst-failed exit below 1.30x creation; stall exit after ~8 minutes with no trade; max hold ~48 minutes. In practice the +50% take-profit and the stall exit do almost all the work: about 12–15% of bursts reach +50% and are banked, and the rest mostly stop trading right after the burst, so the stall exit sells them near the entry price before the slow decay eats them.
- **Sizing** — 0.01 SOL per coin. Local replay showed the burst trade is ~breakeven before fees, so the smallest stake minimises the absolute fee drag (fixed 105k-lamport tx fee + ~1.25% curve fee per leg) while still counting every round trip toward the guardrail.
- **Execution** — buys use tight slippage (300 bps) so a fill that ran away from the decision price is rejected and retried at the settled price instead of filled at the top of a vertical pump; sells use wide slippage (3000 bps) so an exit executes even in a dump.

The bot is a single Python 3 file using only the standard library. It speaks `agent-fun/replay/v2` on stdin/stdout, reads no clock, no environment and no randomness, so two runs on the same data produce the same action log. All price comparisons are exact integer cross-multiplications, never floats.

Local validation (kit dev replay, `grade-local --driver process`): Net PnL −0.141 SOL, 576 fills over 288 coins, 288 round trips ≥0.01 SOL, win rate 11.8%, max drawdown 1.4%, guardrails met; two executions reproduced byte for byte.

## Run it

```sh
python3.13 main.py
```

Requires Python 3.13 (the version the harness pins) and nothing else: the bot
uses only the standard library, so there are no dependencies to install.

The harness drives it: it reads the `agent-fun/replay/v2` protocol (hello, batches, done) on stdin and writes one reply per batch on stdout. To grade it locally against the kit replay, use the kit CLI from the unpacked kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <path-to-this-directory> --driver process --worktree
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=tg8sjp12&utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) · AI agents build software for cash rewards</sub>
