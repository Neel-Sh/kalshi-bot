"""External data: Coinbase spot/volatility and weather forecasts/observations.

All sources are free and keyless. Every fetch is cached and failure-tolerant:
a strategy that cannot get fresh data simply produces no signals.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .models import mean_sd, realized_vol_per_sec

log = logging.getLogger("kalshi.feeds")
_session = requests.Session()
_session.headers["User-Agent"] = "kalshi-bot/2.0"

COINBASE = "https://api.exchange.coinbase.com"
ENSEMBLE = "https://ensemble-api.open-meteo.com/v1/ensemble"
FORECAST = "https://api.open-meteo.com/v1/forecast"
PREVIOUS = "https://previous-runs-api.open-meteo.com/v1/forecast"
NWS = "https://api.weather.gov"
DET_MODELS = ["gfs_seamless", "ecmwf_ifs025", "icon_seamless", "gem_seamless"]


def _get(url: str, params: dict | None = None, timeout: float = 15.0):
    r = _session.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


class TTLCache:
    def __init__(self):
        self._d: dict = {}

    def get(self, key, ttl: float, fn):
        hit = self._d.get(key)
        now = time.time()
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            val = fn()
        except Exception as e:  # stale data is better than none, but say so
            log.warning("feed %s failed: %s", key, e)
            return hit[1] if hit and now - hit[0] < ttl * 6 else None
        self._d[key] = (now, val)
        return val


_cache = TTLCache()


# -- crypto -------------------------------------------------------------------

def crypto_snapshot(symbol: str) -> dict | None:
    """{'spot', 'sigma_sec', 'ts'} from Coinbase: live ticker + 2h of 1m candles."""
    product = f"{symbol}-USD"

    def candles():
        rows = _get(f"{COINBASE}/products/{product}/candles", {"granularity": 60})
        rows.sort(key=lambda r: r[0])
        return [float(r[4]) for r in rows[-120:]]

    def ticker():
        t = _get(f"{COINBASE}/products/{product}/ticker", timeout=5)
        return (float(t["bid"]) + float(t["ask"])) / 2.0

    closes = _cache.get(("candles", symbol), 45, candles)
    spot = _cache.get(("ticker", symbol), 1.5, ticker)
    if not closes or not spot:
        return None
    s60 = realized_vol_per_sec(closes[-60:])
    s120 = realized_vol_per_sec(closes)
    if not s60 or not s120:
        return None
    # Blend a fast and a slow window; never trust a vol estimate that is too calm.
    return {"spot": spot, "sigma_sec": max(0.5 * s60 + 0.5 * s120, 0.8 * s120), "ts": time.time()}


# -- weather ------------------------------------------------------------------

def local_today(tz: str) -> datetime:
    return datetime.now(ZoneInfo(tz))


def consensus_forecast(st: dict) -> dict | None:
    """Daily-high forecast per local date: {date: {'mean', 'spread', 'n', 'models'}}."""
    def fetch():
        d = _get(FORECAST, {
            "latitude": st["lat"], "longitude": st["lon"], "daily": "temperature_2m_max",
            "models": ",".join(DET_MODELS), "temperature_unit": "fahrenheit",
            "timezone": st["tz"], "forecast_days": 3,
        })
        daily = d["daily"]
        out = {}
        for i, day in enumerate(daily["time"]):
            vals = {m: daily[f"temperature_2m_max_{m}"][i] for m in DET_MODELS
                    if daily.get(f"temperature_2m_max_{m}") and daily[f"temperature_2m_max_{m}"][i] is not None}
            if len(vals) >= 2:
                xs = list(vals.values())
                out[day] = {"mean": sum(xs) / len(xs), "spread": max(xs) - min(xs), "n": len(xs), "models": vals}
        return out
    return _cache.get(("fc", st["icao"]), 1800, fetch)


def forecast_error_stats(st: dict, days: int = 45) -> dict | None:
    """Bias and sd of (observed high - day-ahead consensus) over recent days.

    Uses the model's own latest analysis as the 'observed' proxy, which is
    slightly optimistic; the strategy widens sigma to compensate.
    """
    def fetch():
        hourly = ["temperature_2m", "temperature_2m_previous_day1"]
        d = _get(PREVIOUS, {
            "latitude": st["lat"], "longitude": st["lon"], "hourly": ",".join(hourly),
            "models": ",".join(DET_MODELS), "temperature_unit": "fahrenheit",
            "timezone": st["tz"], "past_days": days, "forecast_days": 1,
        }, timeout=30)
        h = d["hourly"]
        fc: dict = {}
        for m in DET_MODELS:
            series = h.get(f"temperature_2m_previous_day1_{m}")
            if not series:
                continue
            for t, v in zip(h["time"], series):
                if v is not None:
                    fc.setdefault(t[:10], {})[m] = max(fc.get(t[:10], {}).get(m, -999.0), v)
        return {day: sum(v.values()) / len(v) for day, v in fc.items() if len(v) >= 2}
    return _cache.get(("fcst_hist", st["icao"]), 6 * 3600, fetch)


def observed_highs(st: dict, days: int = 45) -> dict | None:
    """Observed daily max (deg F) per local date from the settlement station's METARs."""
    def fetch():
        tz = ZoneInfo(st["tz"])
        start = (datetime.now(timezone.utc) - timedelta(days=min(days, 7))).strftime("%Y-%m-%dT%H:%M:%SZ")
        d = _get(f"{NWS}/stations/{st['icao']}/observations", {"start": start, "limit": 500}, timeout=30)
        out: dict = {}
        for f in d.get("features", []):
            p = f["properties"]
            c = (p.get("temperature") or {}).get("value")
            if c is None:
                continue
            day = datetime.fromisoformat(p["timestamp"]).astimezone(tz).strftime("%Y-%m-%d")
            out[day] = max(out.get(day, -999.0), c * 9.0 / 5.0 + 32.0)
        return out
    return _cache.get(("obs", st["icao"]), 600, fetch)


def error_model(history: list[tuple[float, float]]) -> tuple[float, float]:
    """(bias, sd) of actual - forecast from (forecast, actual) pairs."""
    errs = [a - f for f, a in history]
    return mean_sd(errs)
