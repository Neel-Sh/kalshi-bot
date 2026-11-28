"""The trading loop: scan -> size -> place -> manage -> settle -> record."""
from __future__ import annotations

import collections
import logging
import threading
import time

from .broker import LiveBroker, PaperBroker
from .client import BASE_URLS, KalshiClient
from .config import Config
from .risk import RiskManager, day_key
from .store import Store
from .universe import PRIOR_EDGE
from .strategies import CryptoStrategy, SeriesInfo, Signal, UniverseStrategy, WeatherStrategy, resolve_predictions

log = logging.getLogger("kalshi")


class LogBuffer(logging.Handler):
    def __init__(self, n: int = 400):
        super().__init__()
        self.lines = collections.deque(maxlen=n)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.lines.append(self.format(record))


class Engine:
    def __init__(self, cfg: Config | None = None, account: dict | None = None):
        self.cfg = cfg or Config()
        self.account = account
        self.live = self.cfg.mode == "live"
        if self.live and not account:
            raise ValueError("TRADING_MODE=live needs an API key in .env")
        base = BASE_URLS.get(self.cfg.env, BASE_URLS["prod"])
        if self.live:
            self.client = KalshiClient(base, account["api_key"], account["private_key_path"])
        else:
            # Paper mode reads public data from production: demo books are not realistic.
            self.client = KalshiClient(BASE_URLS["prod"])
        self.store = Store(self.cfg.db_path)
        self.broker = (LiveBroker if self.live else PaperBroker)(self.cfg, self.client, self.store)
        self.mode = self.broker.mode
        self.risk = RiskManager(self.cfg)
        info = SeriesInfo(self.client)
        self.strategies = []
        if self.cfg.weather_enabled:
            self.strategies.append(WeatherStrategy(self.cfg, self.client, self.store, info))
            self.strategies.append(UniverseStrategy(self.cfg, self.client, self.store, info))
        if self.cfg.crypto_enabled:
            self.strategies.append(CryptoStrategy(self.cfg, self.client, self.store, info))
        self.allocation: dict[str, dict] = {}
        self.logbuf = LogBuffer()
        logging.getLogger("kalshi").addHandler(self.logbuf)
        self.running = False
        self.paused = False
        self._stop = threading.Event()
        self.last_cycle = 0.0
        self.cycles = 0
        self.signals: list[dict] = []
        self._slow_ts = 0.0
        self._slow_signals: list[Signal] = []
        self._view_slow: list[dict] = []
        self.status_line = "idle"

    # -- one cycle ----------------------------------------------------------------
    def cycle(self, trade: bool = True) -> None:
        t0 = time.time()
        for o in self.broker.sync():
            log.info("FILLED %s %s x%g @ %.3f  (%s)", o["side"].upper(), o["ticker"], o["count"], o["price"], o["strategy"])
        for p, pnl in self.broker.settle():
            log.info("SETTLED %s %s -> %s  pnl %+.2f", p["side"].upper(), p["ticker"],
                     "WIN" if pnl > 0 else "LOSS", pnl)

        try:
            self._mark_fills()
        except Exception as e:
            log.warning("fill marking failed: %s", e)

        # Slow tier (weather) re-scans every few minutes; the fast tier (crypto) every cycle.
        slow_due = time.time() - self._slow_ts > 300
        fast: list[Signal] = []
        for st in self.strategies:
            try:
                if isinstance(st, WeatherStrategy):
                    if slow_due:
                        self._slow_signals = st.scan()
                else:
                    fast.extend(st.scan())
            except Exception as e:
                log.warning("%s scan failed: %s", st.name, e)
        # Interleave so the fast tier cannot starve the slow one, or vice versa.
        slow = list(self._slow_signals) if slow_due else []
        signals: list[Signal] = []
        while slow or fast:
            if slow:
                signals.append(slow.pop(0))
            if fast:
                signals.append(fast.pop(0))
        if slow_due:
            self._slow_ts = time.time()
            try:
                resolve_predictions(self.client, self.store)
            except Exception as e:
                log.warning("resolve predictions: %s", e)

        equity = self.broker.equity()
        peak = max(float(self.store.get(f"peak_{self.mode}", 0) or 0), equity)
        self.store.set(f"peak_{self.mode}", peak)
        ds = self.store.get(f"daystart_{self.mode}") or {}
        if ds.get("day") != day_key():
            ds = {"day": day_key(), "equity": equity}
            self.store.set(f"daystart_{self.mode}", ds)
        ok = self.risk.check_account(equity, peak, ds["equity"])

        self._manage_resting(signals, slow_due)
        placed = 0
        if trade and ok and not self.paused:
            placed = self._enter(signals, equity)
        elif not ok:
            log.warning("entries halted: %s", self.risk.halt_reason)

        if slow_due or placed:
            self.store.log_equity(self.mode, self.broker.cash(), self.broker.equity())
        if slow_due:
            self._view_slow = [self._sig_view(g) for g in self._slow_signals]
        self.signals = [self._sig_view(g) for g in signals if g.strategy != "weather"][:60] + self._view_slow
        self.cycles += 1
        self.last_cycle = time.time()
        self.status_line = (f"cycle {self.cycles}: {len(signals)} signals, {placed} orders, "
                            f"equity ${equity:.2f} ({time.time() - t0:.1f}s)")
        if slow_due or placed:
            log.info(self.status_line)

    def _manage_resting(self, signals: list[Signal], full_scan: bool) -> None:
        """Pull resting orders whose reason to exist is gone or whose price moved.

        Slow-tier orders are only re-checked when the slow strategies re-scanned;
        fast-tier (crypto) orders are re-checked every cycle.
        """
        want = {s.key: s for s in signals}
        for o in self.store.open_orders(self.mode):
            if o["strategy"] == "weather" and not full_scan:
                continue
            s = want.get(f"{o['ticker']}:{o['side']}")
            if s is None:
                self.broker.cancel(o, "edge gone")
            elif abs(s.price - o["price"]) > 1e-9:
                self.broker.cancel(o, "repriced")

    # -- fill quality ---------------------------------------------------------------
    def _mark_fills(self) -> None:
        """Record where the price went after each fill.

        A resting order's worst enemy is being filled just before the price moves
        against it. Marks at +5 minutes, +1 hour and the last quote before close
        show that within days, long before settled P&L is statistically readable.
        """
        now = time.time()
        for f in self.store.fills_to_mark(self.mode):
            try:
                m = self.client.market(f["ticker"])
            except Exception:
                continue
            upd = {}
            if m.result in ("yes", "no"):
                upd["result"] = m.result
            elif m.two_sided and m.status == "active":
                mid = (m.bid(f["side"]) + m.ask(f["side"])) / 2.0
                upd["last_mark"] = mid
                if f["mark_5m"] is None and now - f["ts"] >= 300:
                    upd["mark_5m"] = mid
                if f["mark_1h"] is None and now - f["ts"] >= 3600:
                    upd["mark_1h"] = mid
            if upd:
                self.store.update_fill(f["id"], **upd)

    def fill_quality(self) -> list[dict]:
        """Per tier: how often orders fill, and what happens to the price afterwards."""
        tiers = {"low": "Low risk", "high": "High risk", "fast": "Fast crypto"}

        def tier_of(strategy, price):
            return "fast" if strategy == "crypto15m" else ("low" if price >= self.cfg.low_risk_min_price else "high")

        agg = {k: {"tier": v, "orders": 0, "orders_filled": 0, "fills": 0, "m5": [], "m1h": [], "clv": [], "pnl": []}
               for k, v in tiers.items()}
        for o in self.store.order_outcomes(self.mode):
            a = agg[tier_of(o["strategy"], o["price"])]
            a["orders"] += 1
            a["orders_filled"] += 1 if (o["filled"] or 0) > 0 else 0
        for f in self.store.all_fills(self.mode):
            a = agg[tier_of(f["strategy"], f["price"])]
            a["fills"] += 1
            if f["mark_5m"] is not None:
                a["m5"].append(f["mark_5m"] - f["price"])
            if f["mark_1h"] is not None:
                a["m1h"].append(f["mark_1h"] - f["price"])
            if f["last_mark"] is not None:
                a["clv"].append(f["last_mark"] - f["price"])
            if f["result"] in ("yes", "no"):
                a["pnl"].append((1.0 if f["result"] == f["side"] else 0.0) - f["price"])

        def avg(xs):
            return round(sum(xs) / len(xs), 4) if xs else None

        out = []
        for a in agg.values():
            n = len(a["pnl"])
            se = None
            if n >= 2:
                mu = sum(a["pnl"]) / n
                se = round((sum((x - mu) ** 2 for x in a["pnl"]) / (n - 1)) ** 0.5 / n ** 0.5, 4)
            out.append({"tier": a["tier"], "orders": a["orders"], "fills": a["fills"],
                        "fill_rate": round(a["orders_filled"] / a["orders"], 3) if a["orders"] else None,
                        "markout_5m": avg(a["m5"]), "markout_1h": avg(a["m1h"]), "closing_value": avg(a["clv"]),
                        "settled": n, "pnl_per_contract": avg(a["pnl"]), "pnl_std_err": se})
        return out

    # -- allocation -------------------------------------------------------------------
    def allocate(self, equity: float) -> dict[str, dict]:
        """Split the risk budget across categories by measured results.

        Each category starts from a prior edge per contract (what the backtests
        suggest) worth `alloc_prior_contracts` contracts of evidence. Settled
        paper/live results then pull that estimate toward reality. A category's
        share is proportional to its estimated edge; one whose estimate is
        negative, or whose upper bound falls below zero, gets nothing until
        the evidence changes. This is risk budgeting, not prediction: with few
        results the prior dominates and shares stay near the starting split.
        """
        cfg = self.cfg
        results = self.store.category_results(self.mode)
        cats = list(dict.fromkeys(list(PRIOR_EDGE) + list(results)))
        n0, sigma = cfg.alloc_prior_contracts, 0.35
        est = {}
        for c in cats:
            r = results.get(c, {"n": 0.0, "pnl": 0.0, "bets": 0, "wins": 0})
            prior = PRIOR_EDGE.get(c, 0.0)
            mean = (n0 * prior + r["pnl"]) / (n0 + r["n"])
            se = sigma / (n0 + r["n"]) ** 0.5
            off = mean <= 0 or (r["n"] >= 40 and mean + se < 0)
            est[c] = {"category": c, "prior_edge": prior, "edge": round(mean, 4), "std_err": round(se, 4),
                      "contracts": r["n"], "bets": r["bets"], "wins": r["wins"], "pnl": round(r["pnl"], 2),
                      "active": not off, "raw": 0.0 if off else mean}
        total = sum(e["raw"] for e in est.values()) or 1.0
        budget = cfg.max_total_exposure * equity
        for e in est.values():
            share = min(e.pop("raw") / total, cfg.alloc_max_share)
            e["exploring"] = False
            if not e["active"] and self.mode == "paper":
                # Paper money is free: keep a sliver trading so the estimate can still move.
                e["active"], e["exploring"], share = True, True, 0.06
            e["share"] = round(share, 3)
            e["budget"] = round(share * budget, 2)
        return est

    def _tier(self, price: float, strategy: str) -> str:
        return "high" if strategy == "crypto15m" or price < self.cfg.low_risk_min_price else "low"

    def _enter(self, signals: list[Signal], equity: float) -> int:
        cfg = self.cfg
        positions = self.store.open_positions(self.mode)
        orders = self.store.open_orders(self.mode)
        by_event: dict[str, float] = collections.defaultdict(float)
        by_tier = {"low": 0.0, "high": 0.0}
        by_cat: dict[str, float] = collections.defaultdict(float)
        for p in positions:
            by_event[p["event"]] += p["cost"]
            by_tier[self._tier(p["cost"] / max(p["count"], 1e-9), p["strategy"])] += p["cost"]
            by_cat[p.get("category") or p["strategy"]] += p["cost"]
        for o in orders:
            v = (o["count"] - o["filled"]) * o["price"]
            by_event[o["event"]] += v
            by_tier[self._tier(o["price"], o["strategy"])] += v
            by_cat[o.get("category") or o["strategy"]] += v
        self.allocation = self.allocate(equity)
        for c, a in self.allocation.items():
            a["at_risk"] = round(by_cat.get(c, 0.0), 2)
        budget = {"high": cfg.high_risk_share * cfg.max_total_exposure * equity,
                  "low": (1.0 - cfg.high_risk_share) * cfg.max_total_exposure * equity}
        held = {(p["ticker"], p["side"]) for p in positions} | {(o["ticker"], o["side"]) for o in orders}
        placed = 0
        for s in signals:
            m = s.market
            # Never hold both sides of one market: that locks in a loss of the spread.
            if (m.ticker, "yes") in held or (m.ticker, "no") in held:
                continue
            cat = s.category or s.strategy
            alloc = self.allocation.get(cat)
            if not alloc or not alloc["active"]:
                continue
            room = min(budget[s.tier] - by_tier[s.tier], alloc["budget"] - by_cat[cat])
            if room < s.price:
                continue
            # Size on the measured edge for this category, not a blanket assumption.
            s.prob = min(s.price + max(min(alloc["edge"], 0.05), 0.01), 0.995)
            s.edge = s.prob - s.price
            cash = self.broker.cash_for(m) if hasattr(self.broker, "cash_for") else self.broker.cash()
            new_event = m.event_ticker not in by_event
            z = self.risk.size(s, equity, min(cash, room / 0.98), by_event.get(m.event_ticker, 0.0),
                               sum(by_event.values()), len(by_event), new_event)
            if not z:
                continue
            oid = self.broker.place(z)
            if oid:
                placed += 1
                by_event[m.event_ticker] += z.cost
                by_tier[s.tier] += z.cost
                by_cat[cat] += z.cost
                held.add((m.ticker, s.side))
                log.info("%s %s %s x%d @ %.3f [%s, %s risk]  %s", "REST" if s.maker else "TAKE",
                         s.side.upper(), m.ticker, z.count, s.price, cat, s.tier, s.note)
        return placed

    @staticmethod
    def _sig_view(s: Signal) -> dict:
        return {"strategy": s.strategy, "ticker": s.market.ticker, "title": s.market.title, "side": s.side,
                "price": s.price, "prob": round(s.prob, 3), "model_prob": round(s.model_prob, 3),
                "edge": round(s.edge, 3), "maker": s.maker, "note": s.note, "tier": s.tier,
                "category": s.category or s.strategy}

    # -- loop control -------------------------------------------------------------
    def run(self) -> None:
        self.running = True
        self._stop.clear()
        log.info("engine started: mode=%s env=%s maker_only=%s", self.mode, self.cfg.env, self.cfg.maker_only)
        while not self._stop.is_set():
            try:
                self.cycle()
            except Exception:
                log.exception("cycle failed")
            self._stop.wait(self.cfg.loop_seconds)
        self.running = False
        log.info("engine stopped")

    def stop(self, cancel_orders: bool = True) -> None:
        self._stop.set()
        if cancel_orders:
            for o in self.store.open_orders(self.mode):
                self.broker.cancel(o, "shutdown")

    # -- dashboard ----------------------------------------------------------------
    def state(self) -> dict:
        mode = self.mode
        closed = self.store.q("SELECT * FROM positions WHERE mode=? AND status='settled' ORDER BY closed DESC LIMIT 200", (mode,))
        wins = sum(1 for p in closed if (p["pnl"] or 0) > 0)
        pnl = sum(p["pnl"] or 0 for p in closed)
        try:
            cash, equity = self.broker.cash(), self.broker.equity()
        except Exception:
            cash = equity = 0.0
        return {
            "mode": mode, "env": self.cfg.env, "running": self.running, "paused": self.paused,
            "account": (self.account or {}).get("name"), "status": self.status_line,
            "halt": self.risk.halt_reason, "cash": round(cash, 2), "equity": round(equity, 2),
            "peak": self.store.get(f"peak_{mode}", 0), "last_cycle": self.last_cycle,
            "realized_pnl": round(pnl, 2), "trades": len(closed), "wins": wins,
            "positions": self.store.open_positions(mode), "orders": self.store.open_orders(mode),
            "closed": closed[:50], "signals": self.signals,
            "recent_orders": self.store.q("SELECT * FROM orders WHERE mode=? ORDER BY ts DESC LIMIT 40", (mode,)),
            "calibration": self.store.calibration(), "fill_quality": self.fill_quality(),
            "allocation": sorted(self.allocation.values(), key=lambda a: -a["share"]),
            "views": {s.name: s.view for s in self.strategies},
            "equity_curve": self.store.equity_curve(mode, 500),
            "config": self.cfg.public(), "logs": list(self.logbuf.lines)[-150:],
        }
