"""Signal generation.

A strategy turns live market + external data into Signals: "buy SIDE of
MARKET at PRICE, I think it is worth PROB". It never sizes or sends orders;
risk.py and broker.py do that.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import feeds
from .client import KalshiClient
from .config import Config
from .fees import fee_per_contract
from .market import Market
from .models import bracket_prob, crypto_prob_above, mean_sd, phi
from .stations import STATIONS
from .universe import FAMILIES
from .store import Store

log = logging.getLogger("kalshi.strategy")


@dataclass
class Signal:
    strategy: str
    market: Market
    side: str            # "yes" | "no"
    price: float         # limit price for that side, dollars
    prob: float          # blended probability that `side` wins
    model_prob: float    # raw model probability that `side` wins
    edge: float          # prob - price - fee per contract
    maker: bool
    fee_type: str = "quadratic"
    fee_mult: float = 1.0
    note: str = ""
    rank: int = 0        # 0 = this event's first choice
    ttl: int = 0         # seconds a resting order may live (0 = config default)
    tier: str = "low"    # "low" | "high" risk
    category: str = ""   # allocation bucket: weather, financials, crypto, crypto15m, ...

    @property
    def key(self) -> str:
        return f"{self.market.ticker}:{self.side}"


class SeriesInfo:
    """Caches fee structure per series (it rarely changes)."""

    def __init__(self, client: KalshiClient):
        self.client, self._c = client, {}

    def fees(self, series: str) -> tuple[str, float]:
        if series not in self._c:
            try:
                s = self.client.series(series)
                self._c[series] = (s.get("fee_type") or "quadratic", float(s.get("fee_multiplier") or 1.0))
            except Exception:
                return ("quadratic_with_maker_fees", 1.0)  # assume the worst until we know
        return self._c[series]


def best_entry(cfg: Config, m: Market, p_yes_model: float, strategy: str,
               fee_type: str, fee_mult: float, count_hint: int = 3) -> Signal | None:
    """Pick the better side of one market, or None if nothing clears the bar."""
    if not m.two_sided or m.spread > cfg.max_spread:
        return None
    p_yes = cfg.model_weight * p_yes_model + (1.0 - cfg.model_weight) * m.mid
    best = None
    for side in ("yes", "no"):
        p = p_yes if side == "yes" else 1.0 - p_yes
        raw = p_yes_model if side == "yes" else 1.0 - p_yes_model
        bid, ask = m.bid(side), m.ask(side)
        if cfg.maker_only:
            tick = m.tick(bid)
            # Improve the bid by one tick when there is room, otherwise join it.
            price = round(bid + tick, 4) if ask - bid > tick + 1e-9 else bid
            maker = True
        else:
            price, maker = ask, False
        if not (cfg.min_price <= price <= cfg.max_price):
            continue
        fee = fee_per_contract(count_hint, price, maker, fee_type, fee_mult)
        edge = p - price - fee
        # Both the blend and the raw model must agree there is value.
        if edge >= cfg.min_edge and raw - price - fee >= cfg.min_edge and (best is None or edge > best.edge):
            best = Signal(strategy, m, side, price, p, raw, edge, maker, fee_type, fee_mult)
    return best


def favorite_entry(cfg: Config, m: Market, strategy: str, fee_type: str, fee_mult: float,
                   lo: float | None = None, hi: float | None = None) -> Signal | None:
    """Rest a bid on whichever side the market already favours.

    No forecast involved. The edge is structural and small: on Kalshi, contracts
    above 50c have won slightly more often than their price, longshots much less
    often, and resting orders pay no fee here. `fav_edge` is the assumed size of
    that edge; the bid simply joins the best bid and waits for a longshot buyer.
    """
    lo = cfg.fav_min_price if lo is None else lo
    hi = cfg.fav_max_price if hi is None else hi
    if not m.two_sided or m.spread > cfg.max_spread:
        return None
    if fee_type != "quadratic":
        return None  # series with maker fees eat the whole edge
    for side in ("yes", "no"):
        bid = m.bid(side)
        if lo <= bid <= hi:
            prob = min(bid + cfg.fav_edge, 0.995)
            tier = "low" if bid >= cfg.low_risk_min_price else "high"
            return Signal(strategy, m, side, bid, prob, prob, prob - bid, True, fee_type, fee_mult, tier=tier)
    return None


def spread_out(signals: list[Signal]) -> list[Signal]:
    """Order signals so every event gets its first pick before any gets a second,
    alternating low- and high-risk picks."""
    seen, uniq = set(), []
    for s in sorted(signals, key=lambda s: (s.rank, -s.price)):
        if s.key not in seen:
            seen.add(s.key)
            uniq.append(s)
    low = [s for s in uniq if s.tier == "low"]
    high = [s for s in uniq if s.tier == "high"]
    out = []
    while low or high:
        if low:
            out.append(low.pop(0))
        if high:
            out.append(high.pop(0))
    return out


# -- weather ---------------------------------------------------------------------

class WeatherStrategy:
    """Daily-high temperature brackets.

    Trades the favourite side as a maker (see `favorite_entry`). A forecast
    model (multi-model consensus + its own recent error distribution) is
    computed for display and scored against the market, but is not trusted
    with money until it proves itself on the calibration panel.
    """

    name = "weather"

    def __init__(self, cfg: Config, client: KalshiClient, store: Store, info: SeriesInfo):
        self.cfg, self.client, self.store, self.info = cfg, client, store, info
        self._actuals: dict[str, tuple[float, dict]] = {}
        self.view: list[dict] = []

    def _settled_highs(self, series: str) -> dict:
        """Official highs straight from Kalshi's settled events: {date: degF}."""
        hit = self._actuals.get(series)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
        out = {}
        try:
            for e in self.client.events(series, status="settled", limit=60):
                day = _event_date(e["event_ticker"])
                for mk in e.get("markets", []):
                    try:
                        out[day] = float(mk.get("expiration_value"))
                        break
                    except (TypeError, ValueError):
                        continue
        except Exception as ex:
            log.warning("settled highs %s: %s", series, ex)
            return hit[1] if hit else {}
        self._actuals[series] = (time.time(), out)
        return out

    def _error_model(self, series: str, st: dict) -> tuple[float, float, int] | None:
        past_fc = feeds.forecast_error_stats(st)
        actual = self._settled_highs(series)
        if not past_fc or not actual:
            return None
        errs = [actual[d] - past_fc[d] for d in actual if d in past_fc]
        if len(errs) < 15:
            return None
        bias, sd = mean_sd(errs)
        return bias, sd, len(errs)

    def scan(self) -> list[Signal]:
        signals, view = [], []
        series_list = self.cfg.weather_series or list(STATIONS)
        for series in series_list:
            st = STATIONS.get(series)
            if not st:
                continue
            try:
                signals.extend(self._scan_series(series, st, view))
            except Exception as e:
                log.warning("weather %s failed: %s", series, e)
        self.view = view
        for g in signals:
            g.category = "weather"
        return spread_out(signals)

    def _scan_series(self, series: str, st: dict, view: list) -> list[Signal]:
        fc = feeds.consensus_forecast(st)
        em = self._error_model(series, st)
        if not fc or not em:
            return []
        bias, sd_hist, n_hist = em
        fee_type, fee_mult = self.info.fees(series)
        now = datetime.now(timezone.utc)
        local_now = now.astimezone(ZoneInfo(st["tz"]))
        obs = feeds.observed_highs(st) or {}
        out = []
        done = set()
        for e in self.client.events(series, status="open", limit=4):
            if e["event_ticker"] in done:
                continue
            done.add(e["event_ticker"])
            day = _event_date(e["event_ticker"])
            f = fc.get(day)
            if not f:
                continue
            markets = [Market.from_json(m) for m in e.get("markets", [])]
            if not markets:
                continue
            hours_left = min(m.seconds_left(now) for m in markets) / 3600.0
            if hours_left < self.cfg.weather_min_hours_left:
                continue
            mu = f["mean"] + bias
            # Wider when the models disagree with each other; never below the floor.
            sd = max(self.cfg.weather_sigma_floor, math.sqrt(sd_hist ** 2 + (f["spread"] / 2.5) ** 2))
            seen_max = obs.get(day) if day == local_now.strftime("%Y-%m-%d") else None
            picks: list[Signal] = []
            for m in markets:
                p = bracket_prob(mu, sd, m.strike_type, m.floor_strike, m.cap_strike)
                if p is None:
                    continue
                if seen_max is not None:
                    p = _condition_on_min(p, mu, sd, m, seen_max)
                p = min(max(p, 0.005), 0.995)
                if m.two_sided:
                    # Shadow-score the forecast model against the market. It does not
                    # drive trades: in backtests the market beat it comfortably.
                    self.store.log_prediction("weather_model", m.ticker, m.event_ticker,
                                              m.close_time.timestamp(), p, m.mid, min_gap=3600)
                s = favorite_entry(self.cfg, m, self.name, fee_type, fee_mult)
                if s:
                    s.model_prob = p if s.side == "yes" else 1.0 - p
                    s.note = f"{st['city']} {day}: favourite side, forecast {mu:.1f}±{sd:.1f}F"
                    picks.append(s)
            picks.sort(key=lambda s: -s.price)
            for i, s in enumerate(picks):
                s.rank = i
            view.append({"city": st["city"], "date": day, "forecast": round(mu, 1), "sigma": round(sd, 2),
                         "model_spread": round(f["spread"], 1), "observed_max": seen_max,
                         "hours_left": round(hours_left, 1),
                         "pick": None if not picks else {"ticker": picks[0].market.ticker, "side": picks[0].side,
                                                         "price": picks[0].price, "n": len(picks)}})
            out.extend(picks)
        return out


def _event_date(event_ticker: str) -> str:
    return datetime.strptime(event_ticker.rsplit("-", 1)[1], "%y%b%d").strftime("%Y-%m-%d")


def _condition_on_min(p: float, mu: float, sd: float, m: Market, seen_max: float) -> float:
    """Re-weight a bracket given the high is already at least `seen_max`."""
    lo = math.floor(seen_max + 0.5)  # whole-degree reading already on the board
    tail = 1.0 - phi((lo - 0.5 - mu) / sd)
    if tail <= 1e-6:
        tail = 1e-6
    if m.strike_type == "less":
        hi = m.cap_strike - 1
        num = max(0.0, phi((hi + 0.5 - mu) / sd) - phi((lo - 0.5 - mu) / sd)) if hi >= lo else 0.0
    elif m.strike_type == "greater":
        a = max(m.floor_strike + 1, lo)
        num = 1.0 - phi((a - 0.5 - mu) / sd)
    elif m.strike_type == "between":
        a, b = max(m.floor_strike, lo), m.cap_strike
        num = max(0.0, phi((b + 0.5 - mu) / sd) - phi((a - 0.5 - mu) / sd)) if b >= a else 0.0
    else:
        return p
    return min(1.0, num / tail)


# -- crypto ------------------------------------------------------------------------

class CryptoStrategy:
    """Fast tier: 15-minute up/down markets, a new one every 15 minutes per coin.

    A volatility model (digital option on a 60s-average settle) is always scored
    against the market. Trading uses the same favourite-side resting bid as the
    slow tier. Be clear-eyed: on 1,000 settled BTC markets this tier lost money
    under realistic fills (research/backtest_crypto_maker.py), because resting
    bids here fill mostly when the price is moving against them. It trades in
    paper mode so you can watch it; real money needs CRYPTO_MODE=live.
    """

    name = "crypto15m"

    def __init__(self, cfg: Config, client: KalshiClient, store: Store, info: SeriesInfo):
        self.cfg, self.client, self.store, self.info = cfg, client, store, info
        self.view: list[dict] = []

    def scan(self) -> list[Signal]:
        signals, view = [], []
        for sym in self.cfg.crypto_symbols:
            series = f"KX{sym}15M"
            try:
                snap = feeds.crypto_snapshot(sym)
                for m in self.client.markets(series, status="open", limit=3):
                    left = m.seconds_left()
                    if m.floor_strike is None or not (120 <= left <= 780) or not m.two_sided:
                        continue
                    p = None
                    if snap:
                        p = crypto_prob_above(snap["spot"], m.floor_strike, snap["sigma_sec"], left)
                        p = min(max(p, 0.01), 0.99)
                        self.store.log_prediction("crypto_model", m.ticker, m.event_ticker,
                                                  m.close_time.timestamp(), p, m.mid, min_gap=120)
                    row = {"symbol": sym, "ticker": m.ticker, "spot": snap["spot"] if snap else None,
                           "strike": m.floor_strike, "seconds_left": int(left),
                           "model": None if p is None else round(p, 3), "bid": m.yes_bid, "ask": m.yes_ask,
                           "pick": None}
                    if self.cfg.crypto_trades and m.spread <= 0.03:
                        fee_type, fee_mult = self.info.fees(series)
                        s = favorite_entry(self.cfg, m, self.name, fee_type, fee_mult,
                                           self.cfg.crypto_min_price, self.cfg.crypto_max_price)
                        if s:
                            s.tier, s.ttl, s.category = "high", self.cfg.crypto_order_ttl, "crypto15m"
                            if p is not None:
                                s.model_prob = p if s.side == "yes" else 1.0 - p
                            s.note = f"{sym} 15m favourite, {int(left)}s left"
                            signals.append(s)
                            row["pick"] = {"side": s.side, "price": s.price}
                    view.append(row)
            except Exception as e:
                log.warning("crypto %s failed: %s", sym, e)
        self.view = view
        return signals


class UniverseStrategy:
    """Favourite-side bids across every enabled market family in universe.py.

    Families are re-scanned on their own clock (hourly markets every minute,
    daily ones every five) and the latest signals for the rest are reused, so
    the engine can call this every cycle cheaply.
    """

    name = "universe"

    def __init__(self, cfg: Config, client: KalshiClient, store: Store, info: SeriesInfo):
        self.cfg, self.client, self.store, self.info = cfg, client, store, info
        self._cache: dict[str, tuple[float, list[Signal]]] = {}
        self.view: list[dict] = []
        self.families = [f for f in FAMILIES
                         if f["category"] in cfg.universe_categories and f["series"] not in STATIONS]

    def scan(self) -> list[Signal]:
        now = time.time()
        due = [f for f in self.families
               if now - self._cache.get(f["series"], (0, []))[0] > (60 if f["min_minutes_left"] < 60 else 300)]
        for f in due[:8]:                      # bounded work per cycle
            try:
                self._cache[f["series"]] = (now, self._scan_family(f))
            except Exception as e:
                log.warning("family %s failed: %s", f["series"], e)
                self._cache[f["series"]] = (now, [])
        out: list[Signal] = []
        for f in self.families:
            out.extend(g for g in self._cache.get(f["series"], (0, []))[1]
                       if g.market.seconds_left() > f["min_minutes_left"] * 60)
        self.view = [{"series": f["series"], "label": f["label"], "category": f["category"],
                      "signals": len(self._cache.get(f["series"], (0, []))[1])} for f in self.families]
        return spread_out(out)

    def _scan_family(self, f: dict) -> list[Signal]:
        fee_type, fee_mult = self.info.fees(f["series"])
        now, out, done = datetime.now(timezone.utc), [], set()
        for e in self.client.events(f["series"], status="open", limit=12):
            if e["event_ticker"] in done:
                continue
            done.add(e["event_ticker"])
            markets = [Market.from_json(m) for m in e.get("markets", [])]
            live = [m for m in markets if m.status == "active"
                    and f["min_minutes_left"] * 60 < m.seconds_left(now) < f["max_days"] * 86400]
            picks = [g for g in (favorite_entry(self.cfg, m, self.name, fee_type, fee_mult) for m in live) if g]
            # Prefer the liquid middle of the book over the far tails of a 40-strike ladder.
            picks.sort(key=lambda g: -g.market.volume)
            for i, g in enumerate(picks[: self.cfg.picks_per_event]):
                g.rank, g.category = i, f["category"]
                g.note = f"{f['label']}: favourite side"
                if f["min_minutes_left"] < 60:
                    g.ttl = 300
                out.append(g)
        return out


def resolve_predictions(client: KalshiClient, store: Store) -> None:
    """Fill in outcomes for logged predictions so calibration can be scored."""
    for t in store.unresolved_prediction_tickers():
        try:
            m = client.market(t)
        except Exception:
            continue
        if m.result in ("yes", "no"):
            store.resolve_predictions(t, 1.0 if m.result == "yes" else 0.0)
        elif m.close_time and datetime.now(timezone.utc) - m.close_time > timedelta(days=3):
            store.x("DELETE FROM predictions WHERE ticker=? AND outcome IS NULL", (t,))
