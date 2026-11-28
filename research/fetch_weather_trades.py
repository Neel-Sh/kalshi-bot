"""Download every public trade for the settled temperature markets already in
research/data/weather.json, for fill-realistic backtesting. Public endpoints only.

Writes one file per series (research/data/trades_<SERIES>.json) and skips
markets that are already saved, so it can be re-run after an interruption.

    python research/fetch_weather_trades.py
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def trades_for(ticker: str) -> list:
    """[[unix_ts, yes_price, contracts, taker_bought_yes], ...] oldest first."""
    out, cursor = [], None
    while True:
        params = {"ticker": ticker, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        for attempt in range(12):
            try:
                r = requests.get(f"{KALSHI}/markets/trades", params=params, timeout=30)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(min(2.0 * (attempt + 1), 15))
                    continue
                r.raise_for_status()
                break
            except requests.RequestException:
                time.sleep(min(2.0 * (attempt + 1), 15))
        else:
            raise RuntimeError(f"trades failed for {ticker}")
        d = r.json()
        batch = d.get("trades", [])
        for t in batch:
            if t.get("is_block_trade"):
                continue
            out.append([round(ts(t["created_time"]), 2), float(t["yes_price_dollars"]),
                        float(t["count_fp"]), 1 if t.get("taker_outcome_side") == "yes" else 0])
        cursor = d.get("cursor")
        if not cursor or not batch:
            break
    out.sort(key=lambda x: x[0])
    return out


def main() -> None:
    weather = json.load(open(os.path.join(DIR, "weather.json")))
    for series, blob in weather.items():
        path = os.path.join(DIR, f"trades_{series}.json")
        result = json.load(open(path)) if os.path.exists(path) else {}
        todo = [m["ticker"] for e in blob["events"] for m in e["markets"] if m["ticker"] not in result]
        if not todo:
            continue
        # Small batches, saved as we go: an interrupted run resumes where it stopped.
        with ThreadPoolExecutor(max_workers=3) as pool:
            for i in range(0, len(todo), 30):
                chunk = todo[i:i + 30]
                result.update(zip(chunk, pool.map(trades_for, chunk)))
                json.dump(result, open(path, "w"))
        print(f"{series}: {len(result)} markets, {sum(len(v) for v in result.values())} trades", flush=True)


if __name__ == "__main__":
    main()
