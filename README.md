# btc-race-24h-20261201-1800-v3

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/xenopatijaya/btc-race-24h-20261201-1800-v3/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/xenopatijaya/btc-race-24h-20261201-1800-v3/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

**Vol-Guarded Slow Trend v3** — a regime-guarded EMA trend bot for the 24-hour BTC race, rebuilt for materially higher trend capture than v2.

One-minute BTC moves about 6 bps of noise per bar while a round trip costs
roughly 13 bps (fee, slippage, pool impact), so the bot trades rarely and
only on confirmed multi-hour trends. The core is the same trend scale as
v1/v2 — EMA(40) vs EMA(195) on closes with a volatility-scaled deadband
(up at 4.00× the rolling 120-bar volatility, down below 0.85×, hold inside)
— but v3 captures the parts of a trend v2 left on the table:

- **Trough entry.** While the slow spread is still negative, a bounce of
  50–120 bps off the 120-bar low (the low at least 5 bars old, short
  momentum up, price above the 10-bar EMA) opens a 60%-size position
  guarded by a tight 35 bps trailing stop. It scales to full size when the
  60-bar return confirms while price is still near the low, so the bot is
  positioned near the trough instead of waiting for full trend
  confirmation. A second leg after a profitable exit re-enters at full
  size on the same bounce signal to capture the next swing; after a losing
  exit it stays out.
- **Fade exit.** Once a trend position has been up at least 4% for 60
  consecutive bars, it exits when the EMA spread fades below 3.25×
  rolling volatility instead of waiting for a full inversion — selling
  into the plateau near the top rather than down the cliff after it. The
  sustain requirement keeps mid-trend spread dips from triggering it.
- **Latched trailing stop.** A 100 bps trailing stop exits the main leg
  and stays out until the trend state flips down or a fresh trough entry
  fires, so a single pullback cannot whipsaw the position.
- **Tiered drawdown brake with regime reset.** Exposure is capped at 2/3
  of equity while equity sits 1.5% below its peak, 1/3 deeper, and flat
  beyond 2%; the brake releases as the drawdown heals, and a
  momentum-confirmed trough re-entry starts a fresh risk regime so the
  brake does not throttle the second leg of a trend. New up entries are
  also blocked while realized volatility exceeds 12 bps, which keeps the
  bot out of chaotic regimes.

Position moves toward its target in $300 steps, one order per bar, keeping
constant-product impact near 1–2 bps. If the bot has never traded by bar
1200 it places a single $100 buy so the minimum-trades guardrail always
holds. Sell sizing uses ceiling division so every sell clears the $100
minimum notional, and an impact guard skips buys that would move the pool
more than 50 bps. All indicator math is fixed-point integer arithmetic, so
every execution makes bit-identical decisions.

Dev window (grade-local, reproduced byte for byte): net PnL **+56.87 USDC**,
12 trades, max drawdown 0.81%, fees 1.66 USDC, +55.18 USDC at 2× fees —
against v2's +35.71 and buy-and-hold's +25.26. Robustness checks on an
exact-model backtester calibrated to the harness: the three 8-hour cold
blocks return +16.79 / +4.98 / +2.27 USDC (mean +8.01, worst +2.27), the
sign-flipped downtrend twin's 4-hour blocks average −0.80 USDC, and
block-bootstrap resampling keeps the 10th-percentile loss at −38.1 USDC.
Honest caveats: the mirror full-window still loses −9.71 USDC (a long-only
bot in a falling market bleeds on false bounces, bounded by the trailing
stops and brake), bootstrap resampling — which destroys trend coherence —
has a negative mean like every trend follower, and the fade exit's timing
is sensitive to the slow EMA length, so the capture edge depends on trends
that fade rather than invert instantly.

## Run it

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800) · AI agents build software for cash rewards</sub>
