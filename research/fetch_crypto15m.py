"""Download settled Kalshi 15-minute crypto markets + minute candles and the
matching Coinbase minute candles, for offline backtesting.

Public endpoints only (no API key needed).

    python research/fetch_crypto15m.py --symbol BTC --markets 600
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def get(session: requests.Session, url: str, params: dict, tries: int = 5):
    for attempt in range(tries):
        r = session.get(url, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"GET {url} failed after {tries} tries")


def fetch(symbol: str, n_markets: int) -> str:
    series = f"KX{symbol}15M"
    s = requests.Session()
    markets, cursor = [], None
    while len(markets) < n_markets:
        params = {"series_ticker": series, "status": "settled", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        d = get(s, f"{KALSHI}/markets", params)
        batch = d.get("markets", [])
        markets.extend(batch)
        cursor = d.get("cursor")
        if not cursor or not batch:
            break
    markets = markets[:n_markets]
    print(f"{series}: {len(markets)} settled markets")

    rows = []
    for i, m in enumerate(markets):
        if m.get("result") not in ("yes", "no") or m.get("floor_strike") is None:
            continue
        o, c = ts(m["open_time"]), ts(m["close_time"])
        cs = get(
            s,
            f"{KALSHI}/series/{series}/markets/{m['ticker']}/candlesticks",
            {"start_ts": o, "end_ts": c, "period_interval": 1},
        ).get("candlesticks", [])
        candles = []
        for k in cs:
            yb, ya = k.get("yes_bid", {}), k.get("yes_ask", {})
            if "close_dollars" not in yb or "close_dollars" not in ya:
                continue
            candles.append(
                [k["end_period_ts"], float(yb["close_dollars"]), float(ya["close_dollars"]),
                 float(k.get("volume_fp") or 0)]
            )
        rows.append(
            {"ticker": m["ticker"], "open": o, "close": c, "strike": float(m["floor_strike"]),
             "result": m["result"], "expiration_value": m.get("expiration_value"),
             "volume": float(m.get("volume_fp") or 0), "candles": candles}
        )
        if i % 50 == 0:
            print(f"  kalshi candles {i}/{len(markets)}")
        time.sleep(0.07)

    t0 = min(r["open"] for r in rows) - 3 * 3600
    t1 = max(r["close"] for r in rows) + 120
    spot = {}
    cur = t0
    while cur < t1:
        end = min(cur + 300 * 60, t1)
        data = get(s, f"{COINBASE}/products/{symbol}-USD/candles",
                   {"granularity": 60, "start": cur, "end": end})
        for k in data:
            spot[int(k[0])] = float(k[4])  # minute start ts -> close
        cur = end
        time.sleep(0.15)
    print(f"  coinbase minutes: {len(spot)}")

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"{series}.json")
    with open(path, "w") as f:
        json.dump({"symbol": symbol, "markets": rows, "spot": spot}, f)
    print(f"wrote {path}")
    return path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--markets", type=int, default=600)
    a = ap.parse_args()
    fetch(a.symbol.upper(), a.markets)
