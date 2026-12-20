# Hourly Solana Trading Bot

[![License](https://img.shields.io/github/license/Tienne0809/solana-hourly-entry-dec20)](https://github.com/Tienne0809/solana-hourly-entry-dec20)
[![Last commit](https://img.shields.io/github/last-commit/Tienne0809/solana-hourly-entry-dec20)](https://github.com/Tienne0809/solana-hourly-entry-dec20)
[![Repo size](https://img.shields.io/github/repo-size/Tienne0809/solana-hourly-entry-dec20)](https://github.com/Tienne0809/solana-hourly-entry-dec20)

A deterministic, long-only momentum rotation bot for hourly bars across
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF. Paper account of
$10,000; no shorts, no leverage.

## Strategy

- **Signal.** Per symbol, momentum over 6h / 24h / 72h horizons blended
  with a trend term (close versus a 24-bar EMA), then divided by a
  volatility penalty from the trailing 24 hourly log returns. Only
  names with a positive score, price near or above trend, and a
  non-negative 24h drift are eligible.
- **Rotation.** Capital rotates into the top 4 ranked names with
  score-proportional weights, water-filled under a 24% per-symbol cap
  (inside the 25% limit).
- **Regime brake.** Total exposure follows market breadth: 96% when
  most names trend up, stepping down through 80% / 55% to 30% — or
  full cash when nothing is eligible — in broad downtrends. Avoiding
  drawdowns is how the bot aims to beat buy-and-hold.
- **Staged entries.** First entries scale in 40% / 35% / 25% across the
  first three rebalances, reducing single-bar timing luck and keeping
  the trade count above the minimum even in flat tapes.
- **Rebalance discipline.** Scheduled rebalances every 12 bars with
  hysteresis (drift under ~3% of equity is ignored) and incumbent
  stickiness (a held name ranked in the top 6 keeps its slot), so fees
  and pool impact are not burned on noise. Sideways tapes (median 24h
  drift near zero) are traded at half size. Orders that would move a thin pool
  too far are shrunk or skipped using the quoted impact.
- **Risk brakes.** An 8% trailing stop per position (with negative 6h
  momentum), exposure halved at 10% portfolio drawdown, and a full
  exit plus 12-bar cooldown at 15% drawdown — well inside the 25%
  drawdown guardrail.
- **Execution hygiene.** Sells are sent alone and buys follow on the
  next bar, since sell proceeds do not fund same-reply buys. Buys are
  capped by available cash (1% buffer kept) and per-symbol weight
  room, respect the $1 minimum notional, and never exceed 16 orders
  per bar.

The bot is fully deterministic: no clock, no environment reads, no
randomness. Warmup bars are recorded for signal history but never
traded; missing bars and short histories are handled gracefully.

## Run

```bash
python3 main.py
```

`main.py` wires its `on_batch(state, batch)` handler into the bundled
`vendor/makefun_bars.py` runner, which feeds hourly batches and
collects order replies.

## License

MIT — see [LICENSE](LICENSE).

[![make.fun](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Tienne0809/solana-hourly-entry-dec20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Tienne0809/solana-hourly-entry-dec20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
