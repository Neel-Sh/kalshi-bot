"""Does the favourite-side rule work outside temperature markets?

For each market family (series) it downloads recent settled events with price
candles, then measures what buying the favoured side (bid 50-95c) earned at two
points in each market's life, as a maker (at the bid, if filled) and as a taker
(at the ask, after fees). z-scores are clustered by event.

Downloads are cached per series in research/data/uni_<SERIES>.json, so a rerun
only fetches what is missing. Public endpoints only.

    python research/backtest_universe.py                 # default families
    python research/backtest_universe.py KXINX KXWTI     # specific series
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from kalshi_bot.universe import FAMILIES  # noqa: E402

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
EVENTS = 30            # settled events per series
MARKETS_PER_EVENT = 8  # most-traded markets of each event
TAKER = 0.07
LO, HI = 0.50, 0.95


def ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def get(url: str, params: dict):
    for attempt in range(10):
        try:
            r = requests.get(url, params=params, timeout=30)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(min(2.0 * (attempt + 1), 15))
                continue
            if r.status_code >= 400:
                return {}
            return r.json()
        except requests.RequestException:
            time.sleep(min(2.0 * (attempt + 1), 15))
    return {}


def fetch(series: str) -> list:
    path = os.path.join(DIR, f"uni_{series}.json")
    if os.path.exists(path):
        return json.load(open(path))
    events = get(f"{KALSHI}/events", {"series_ticker": series, "status": "settled",
                                      "with_nested_markets": "true", "limit": EVENTS}).get("events", [])

    def load(m):
        o, c = ts(m["open_time"]), ts(m["close_time"])
        life = c - o
        interval = 1 if life <= 6 * 3600 else 60
        cs = get(f"{KALSHI}/series/{series}/markets/{m['ticker']}/candlesticks",
                 {"start_ts": o, "end_ts": c, "period_interval": interval}).get("candlesticks", [])
        candles = [[k["end_period_ts"], float(k["yes_bid"]["close_dollars"]), float(k["yes_ask"]["close_dollars"])]
                   for k in cs if "close_dollars" in k.get("yes_bid", {}) and "close_dollars" in k.get("yes_ask", {})]
        return {"ticker": m["ticker"], "result": m["result"], "open": o, "close": c,
                "volume": float(m.get("volume_fp") or 0), "candles": candles}

    rows = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for e in events:
            ms = [m for m in e.get("markets", []) if m.get("result") in ("yes", "no")]
            ms.sort(key=lambda m: -float(m.get("volume_fp") or 0))
            rows.append({"event": e["event_ticker"], "markets": list(pool.map(load, ms[:MARKETS_PER_EVENT]))})
    os.makedirs(DIR, exist_ok=True)
    json.dump(rows, open(path, "w"))
    return rows


def stats(cells: dict) -> str:
    """cells: event -> [pnl, cost, n]"""
    n = sum(c[2] for c in cells.values())
    if n < 8 or len(cells) < 4:
        return f"n={n:<4} (too few)"
    pnls = [c[0] for c in cells.values()]
    cost = sum(c[1] for c in cells.values())
    mean = sum(pnls) / len(pnls)
    sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (len(pnls) - 1))
    z = mean / (sd / math.sqrt(len(pnls))) if sd > 0 else 0.0
    return f"n={n:<4} ROI {sum(pnls) / cost * 100:+6.2f}%  {sum(pnls) / n * 100:+5.2f}c/contract  z={z:+.2f}"


def analyse(rows: list) -> dict:
    out = {"maker": defaultdict(lambda: [0.0, 0.0, 0]), "taker": defaultdict(lambda: [0.0, 0.0, 0])}
    for e in rows:
        for m in e["markets"]:
            y = 1.0 if m["result"] == "yes" else 0.0
            life = m["close"] - m["open"]
            for frac in (0.3, 0.6):
                t = m["open"] + frac * life
                cs = [c for c in m["candles"] if abs(c[0] - t) <= max(0.1 * life, 120)]
                if not cs:
                    continue
                _, yb, ya = min(cs, key=lambda c: abs(c[0] - t))
                if not (0 < yb < ya < 1) or ya - yb > 0.10:
                    continue
                for bid, ask, win in ((yb, ya, y), (1 - ya, 1 - yb, 1 - y)):
                    if LO <= bid <= HI:
                        a = out["maker"][e["event"]]
                        a[0] += win - bid; a[1] += bid; a[2] += 1
                        b = out["taker"][e["event"]]
                        b[0] += win - ask - TAKER * ask * (1 - ask); b[1] += ask; b[2] += 1
    return out


def main(only: list[str]) -> None:
    fams = [f for f in FAMILIES if not only or f["series"] in only]
    if only:
        known = {f["series"] for f in fams}
        fams += [{"series": s, "category": "custom", "label": s} for s in only if s not in known]
    by_cat = defaultdict(lambda: {"maker": defaultdict(lambda: [0.0, 0.0, 0]), "taker": defaultdict(lambda: [0.0, 0.0, 0])})
    print(f"favourite side, bid {LO:.2f}-{HI:.2f}, sampled 30% and 60% through each market's life\n")
    for f in fams:
        rows = fetch(f["series"])
        a = analyse(rows)
        print(f"{f['series']:<14} {f['label'][:28]:<28} maker {stats(a['maker']):<52} taker {stats(a['taker'])}", flush=True)
        for kind in ("maker", "taker"):
            for ev, c in a[kind].items():
                d = by_cat[f["category"]][kind][ev]
                d[0] += c[0]; d[1] += c[1]; d[2] += c[2]
    print("\nBY CATEGORY")
    for cat, a in by_cat.items():
        print(f"{cat:<14} maker {stats(a['maker']):<52} taker {stats(a['taker'])}")


if __name__ == "__main__":
    main(sys.argv[1:])
