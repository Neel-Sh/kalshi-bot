"""Market families the bot can trade with the favourite-side rule.

A family is one recurring Kalshi series. Every family here is fee-free for
resting orders (fee_type "quadratic") and recurs daily, hourly or weekly, so
it produces a steady flow of new markets. Families whose outcome an insider
can know or move (mentions, entertainment rankings, single-company events)
and sports (maker fees, in-play latency) are left out on purpose.

`min_minutes_left` stops new entries close to settlement, when resting bids
are most likely to be picked off. `shard` is Kalshi's exchange shard: cash is
held per shard, and deposits land on shard 0.

Which categories actually trade is set by UNIVERSE_CATEGORIES in .env; see
research/backtest_universe.py for the evidence behind each one.
"""
from __future__ import annotations

from .stations import LOW_SERIES, STATIONS


def _f(series, category, label, min_minutes_left, shard=0, max_days=3):
    return {"series": series, "category": category, "label": label,
            "min_minutes_left": min_minutes_left, "shard": shard, "max_days": max_days}


FAMILIES: list[dict] = (
    [_f(s, "weather", f"{st['city']} high temp", 13 * 60) for s, st in STATIONS.items()]
    + [_f(s, "weather", f"{s[6:]} low temp", 13 * 60) for s in LOW_SERIES]
    + [
        # Stock indices and FX
        _f("KXINX", "financials", "S&P 500 daily range", 120),
        _f("KXNASDAQ100", "financials", "Nasdaq daily range", 120),
        _f("KXINXU", "financials", "S&P 500 above/below", 20),
        _f("KXNASDAQ100U", "financials", "Nasdaq above/below", 20),
        _f("KXUSDJPY", "financials", "USD/JPY daily range", 120),
        _f("KXEURUSD", "financials", "EUR/USD daily range", 120),
        _f("KXTNOTED", "financials", "10Y Treasury yield daily", 120),
        # Slow-moving published prices
        _f("KXAAAGASD", "economics", "US gas price daily", 240),
        _f("KXAAAGASW", "economics", "US gas price weekly", 720, max_days=8),
        _f("KXDIESELD", "economics", "Diesel price daily", 240),
        _f("KXTSAW", "economics", "TSA check-ins weekly", 720, max_days=8),
        # Commodities (shard 2)
        _f("KXWTI", "commodities", "WTI oil daily", 120, shard=2),
        _f("KXBRENTD", "commodities", "Brent oil daily", 120, shard=2),
        _f("KXGOLDD", "commodities", "Gold daily", 120, shard=2),
        _f("KXGOLDH", "commodities", "Gold hourly", 15, shard=2),
        _f("KXSILVERD", "commodities", "Silver daily", 120, shard=2),
        _f("KXNATGASD", "commodities", "Natural gas daily", 120, shard=2),
        # Crypto price levels, hourly and daily (shard 2)
        _f("KXBTCD", "crypto", "Bitcoin above/below", 15, shard=2),
        _f("KXBTC", "crypto", "Bitcoin range", 15, shard=2),
        _f("KXETHD", "crypto", "Ethereum above/below", 15, shard=2),
        _f("KXETH", "crypto", "Ethereum range", 15, shard=2),
        _f("KXSOLD", "crypto", "Solana above/below", 15, shard=2),
        _f("KXXRPD", "crypto", "XRP above/below", 15, shard=2),
    ]
)

CATEGORIES = ["weather", "financials", "economics", "commodities", "crypto"]

# Starting estimate of edge per contract (dollars) for each category, from the
# backtests in research/. The allocator treats it as ~60 contracts of evidence
# and lets real results override it. crypto15m starts negative on purpose.
PRIOR_EDGE: dict[str, float] = {
    "weather": 0.02,
    "financials": 0.01,
    "economics": 0.01,
    "commodities": 0.01,
    "crypto": 0.005,
    "crypto15m": -0.005,
}
