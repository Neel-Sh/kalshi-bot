"""Download settled Kalshi daily-high-temperature events, their hourly price
candles, and the forecasts that were available the day before (Open-Meteo
previous-runs archive), for offline backtesting. Public endpoints only.

    python research/fetch_weather.py --days 75
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

from concurrent.futures import ThreadPoolExecutor

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from kalshi_bot.stations import STATIONS  # noqa: E402

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
PREV = "https://previous-runs-api.open-meteo.com/v1/forecast"
MODELS = ["gfs_seamless", "ecmwf_ifs025", "icon_seamless", "gem_seamless"]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "weather.json")


def ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def get(s, url, params, tries=5):
    for a in range(tries):
        r = s.get(url, params=params, timeout=40)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 * (a + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"failed {url}")


def forecasts(s, st: dict, days: int) -> dict:
    """date -> {model: {lead: forecast daily max F}} from hourly previous-run data."""
    hourly = ["temperature_2m"] + [f"temperature_2m_previous_day{k}" for k in (1, 2)]
    d = get(s, PREV, {
        "latitude": st["lat"], "longitude": st["lon"], "hourly": ",".join(hourly),
        "models": ",".join(MODELS), "temperature_unit": "fahrenheit",
        "timezone": st["tz"], "past_days": min(days + 3, 92), "forecast_days": 1,
    })
    h = d["hourly"]
    out: dict = {}
    for model in MODELS:
        for lead, var in ((0, "temperature_2m"), (1, "temperature_2m_previous_day1"),
                          (2, "temperature_2m_previous_day2")):
            series = h.get(f"{var}_{model}")
            if not series:
                continue
            for t, v in zip(h["time"], series):
                if v is None:
                    continue
                day = t[:10]
                cur = out.setdefault(day, {}).setdefault(model, {})
                cur[str(lead)] = max(cur.get(str(lead), -999.0), v)
    return out


def main(days: int) -> None:
    s = requests.Session()
    result = json.load(open(OUT)) if os.path.exists(OUT) else {}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    for series, st in STATIONS.items():
        if series in result:
            continue
        events, cursor = [], None
        while len(events) < days:
            p = {"series_ticker": series, "status": "settled", "with_nested_markets": "true", "limit": 100}
            if cursor:
                p["cursor"] = cursor
            d = get(s, f"{KALSHI}/events", p)
            events.extend(d.get("events", []))
            cursor = d.get("cursor")
            if not cursor or not d.get("events"):
                break
        events = events[:days]
        def load_market(m):
            o, c = ts(m["open_time"]), ts(m["close_time"])
            try:
                cs = get(requests, f"{KALSHI}/series/{series}/markets/{m['ticker']}/candlesticks",
                         {"start_ts": o, "end_ts": c, "period_interval": 60}).get("candlesticks", [])
            except Exception:
                cs = []
            candles = [[k["end_period_ts"], float(k["yes_bid"]["close_dollars"]),
                        float(k["yes_ask"]["close_dollars"])]
                       for k in cs if "close_dollars" in k.get("yes_bid", {}) and "close_dollars" in k.get("yes_ask", {})]
            return {"ticker": m["ticker"], "strike_type": m["strike_type"],
                    "floor": m.get("floor_strike"), "cap": m.get("cap_strike"),
                    "result": m["result"], "expiration_value": m.get("expiration_value"),
                    "open": o, "close": c, "volume": float(m.get("volume_fp") or 0),
                    "candles": candles}

        rows = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for e in events:
                settled = [m for m in e.get("markets", []) if m.get("result") in ("yes", "no")]
                rows.append({"event": e["event_ticker"], "markets": list(pool.map(load_market, settled))})
        fc = forecasts(s, st, days)
        result[series] = {"station": st, "events": rows, "forecasts": fc}
        print(f"{series}: {len(rows)} events, {len(fc)} forecast days", flush=True)
        json.dump(result, open(OUT, "w"))  # save after every city so a rerun resumes
    print("wrote", OUT)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=75)
    main(ap.parse_args().days)
