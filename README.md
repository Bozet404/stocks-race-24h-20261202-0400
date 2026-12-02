# Drift Rider — stocks-race-24h-20261202-0400

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/Bozet404/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/Bozet404/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A trading bot for the [make.fun](https://make.fun/bounty/stocks-race-24h-20261202-0400)
bounty **Race a tokenized stock trading bot live for 24 hours**.

It trades four tokenized US stocks and ETFs (NVDAX, QQQX, SPYX, TSLAX)
against USDC on 1-minute bars, starting with $1,000 of paper money.
Long only, no leverage, no network, no clock, no randomness: the same
bars always produce the same orders.

## How it works

A full round trip costs about 42 bps (10 bps fee, 5 bps slippage, and
the order's own price impact), while a typical 1-minute move is only a
few bps, so the bot splits the book in two:

- **Core sleeve (up to 30% of equity per asset).** Buys when the fast
  average of closes (60 bars) crosses above the slow average (180
  bars) while the asset is up over the last 240 bars. Exits when the
  fast average falls back below the slow one, when the price trails
  80 bps off its peak since entry, or at +2% over average cost.
- **Swing sleeve (up to 10% of equity per asset).** Buys a small slice
  when the price dips 30 bps or more below its 60-bar average while
  ticking back up. Sells when the price recovers to that average, or
  at +80 bps over cost, or at −150 bps under cost.

No new position opens in the last hour of the window, and each sleeve
waits a few bars after an exit before re-entering, so one whipsaw
cannot churn the account.

## Run

The entrypoint is `main.py` (Python 3.13, standard library only). It
speaks `agent-fun/bars-replay/v1`: newline-delimited JSON on stdin and
stdout — a `hello`, one `batch` per minute, then `done`, one `reply`
per batch.

## Local test (dev window)

Graded locally with the kit's `grade-local` command. On the frozen dev
window the bot finished with a positive net PnL, 32 trades, and a
maximum drawdown of about 0.5% — above the $0 dev gate and the
20-trade bar. Two runs produce byte-identical action logs.

## License

MIT — see [LICENSE](LICENSE).
