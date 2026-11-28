# Kalshi Trading Bot

[![CI](https://github.com/Neel-Sh/kalshi-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Neel-Sh/kalshi-bot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)

An automated trading bot for [Kalshi](https://kalshi.com) prediction markets, with a paper-trading simulator, a live web dashboard, and the backtests its rules come from.

> [!WARNING]
> With `TRADING_MODE=live` this bot places real orders with real money. Nothing here is a guarantee of profit, and a small account can lose all of it. The default is **paper mode**, which never sends an order. Run paper first and read the results before going live.

## What it does

The bot rests **post-only (maker) bids on the side a market already favours** and holds to settlement. It runs two tiers side by side so it is always doing something:

| Tier | Markets | Risk | Cadence |
|---|---|---|---|
| Slow, low risk | Daily temperature brackets, favourite priced 80–95¢ | Wins often, small payoff | ~22 city markets a day |
| Slow, high risk | Same markets, favourite priced 50–80¢ | Loses more often, bigger payoff | same |
| Fast, high risk | 15-minute BTC/ETH/SOL/XRP up/down, favourite 60–90¢ | Experimental (see below) | a new market every 15 min per coin |

The high-risk tiers share 40% of the exposure budget (`HIGH_RISK_SHARE`); the low-risk tier gets the rest.

### Why these rules (measured, not assumed)

Everything below is reproducible with the scripts in `research/`.

**Forecast models do not beat these markets.** A multi-model weather forecast with a walk-forward error distribution scored a Brier of 0.143 against the market's 0.110 on 2,316 bracket quotes (9 cities, 75 days). Trading the model's disagreements as a taker lost 16–22% (z ≈ −3.4 to −4.2). A volatility model on 1,000 settled BTC 15-minute markets scored 0.1638 vs the market's 0.1615 and lost about 2¢ per contract after fees. Both models still run, but only to be *scored* on the dashboard's "Model vs market" panel.

**The favourite side is underpriced, but only if you don't pay the spread.** On the same weather data, resting a bid on every side priced 50–95¢ returned +4.1% (evening before) to +6.6% (morning of) per contract if filled at the bid, with event-clustered z of 2.7–3.8. Buying the same contracts at the ask returned roughly zero. This matches the published evidence: Bürgi, Deng & Whelan (2025) find contracts above 50¢ earn small positive returns while longshots lose heavily, and makers do better than takers.

**The fast crypto tier loses in backtests.** Resting favourite bids on BTC 15-minute markets broke even if always filled, and lost about 12¢ per contract when counting only fills that happen because the price moved against the order, which is how resting orders actually fill there (`research/backtest_crypto_maker.py`). It is included because it trades constantly; it runs in paper mode by default and needs an explicit `CRYPTO_MODE=live` to use real money.

Caveats: 75 days is a short sample, "filled at the bid" is optimistic, and edges like this shrink once people trade them. Paper mode uses a deliberately pessimistic fill rule (a resting bid fills only when a public trade prints *through* its price) so its results are closer to what live would be.

### Risk controls

- Quarter-Kelly sizing on an assumed 2¢ edge, at least one contract.
- At most 8% of equity in one event and 60% at risk overall.
- New entries stop after a 15% daily loss or a 40% drawdown from peak.
- Resting orders are re-priced or pulled when the market moves, and expire on their own.
- Weather entries stop about 11am local on the market's day, when prices become least reliable.

### What to expect from $25

One contract is the typical order. At a real edge of 2–4¢ per contract and a few dozen fills a day, the expected gain is cents per day, with single losses of 50–95¢. The sensible goal for a $25 account is to find out whether the edge is real before adding money.

## Project layout

```
bot.py              # CLI entry point
dashboard.py        # Flask dashboard (http://localhost:5050)
templates/          # Dashboard HTML
kalshi_bot/
  client.py         # Kalshi Trade API v2 (fixed-point prices, /portfolio/events/orders)
  strategies.py     # Signals: favourite-side maker, weather + crypto shadow models
  risk.py           # Kelly sizing, exposure caps, loss limits
  broker.py         # Paper simulator and live execution
  engine.py         # The loop: scan -> size -> place -> manage -> settle
  feeds.py          # Coinbase prices, Open-Meteo forecasts, NWS observations
  store.py          # SQLite: orders, positions, predictions, equity
research/           # Data download + backtests
tests/              # Offline unit tests
legacy/             # The previous bot, kept for reference (it no longer runs: Kalshi removed its order endpoints)
```

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### Paper mode (no API key needed)

```bash
python dashboard.py
```

Open http://localhost:5050 and press **Start paper trading**. Or from the terminal:

```bash
python bot.py
```

`python bot.py --once` runs one scan and prints what it would do; `python bot.py --report` prints the account and calibration summary.

### Live mode

1. Create an API key at [kalshi.com](https://kalshi.com) under **Account → Settings → API Keys** and save the private key as `kalshi_private_key.pem` in this folder.
2. In `.env` set `TRADING_MODE=live`, `KALSHI_ENV=prod`, `KALSHI_ACCOUNT_1_API_KEY` and `KALSHI_ACCOUNT_1_PRIVATE_KEY_PATH`.
3. Start the bot or dashboard as above. The dashboard asks for confirmation before starting live.

Kalshi keeps balances per exchange shard: weather markets trade on shard 0 and crypto on shard 2. Deposits land on shard 0, so the fast crypto tier needs funds moved to the crypto shard on kalshi.com before it can trade live.

Every tunable is listed with a comment in `.env.example`.

## Research

Public endpoints only, no API key:

```bash
python research/fetch_crypto15m.py --symbol BTC --markets 1000
python research/backtest_crypto15m.py
python research/backtest_crypto_maker.py

python research/fetch_weather.py --days 75
python research/backtest_weather.py 3     # decision time, hour UTC
```

Downloaded data goes to `research/data/` (gitignored). `fetch_weather.py` saves after each city and resumes if interrupted.

## Tests

```bash
python -m pytest -q
```

## Security

Your `.env`, `.pem` keys and databases are gitignored. Never commit them. See [SECURITY.md](SECURITY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
