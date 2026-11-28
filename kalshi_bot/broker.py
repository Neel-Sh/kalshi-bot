"""Order execution: a paper broker that simulates fills against live public
data, and a live broker that talks to Kalshi. Both write the same rows to the
store, so the dashboard and analytics do not care which one ran.
"""
from __future__ import annotations

import logging
import time
import uuid

from .client import KalshiClient, KalshiError
from .config import Config
from .fees import order_fee
from .market import Market, parse_ts
from .risk import Sized
from .store import Store

log = logging.getLogger("kalshi.broker")


def _order_row(mode: str, oid: str, z: Sized, status: str, expires: float | None) -> dict:
    s = z.signal
    return {"id": oid, "ts": time.time(), "mode": mode, "strategy": s.strategy, "ticker": s.market.ticker,
            "event": s.market.event_ticker, "title": s.market.title, "side": s.side, "price": s.price,
            "count": z.count, "filled": 0, "fee": 0.0, "status": status, "model_prob": s.prob,
            "market_mid": s.market.mid if s.side == "yes" else 1 - s.market.mid, "edge": s.edge,
            "expires": expires, "note": s.note, "category": s.category or s.strategy}


class BaseBroker:
    mode = "base"

    def __init__(self, cfg: Config, client: KalshiClient, store: Store):
        self.cfg, self.client, self.store = cfg, client, store

    # shared bookkeeping -------------------------------------------------------
    def resting_value(self) -> float:
        return sum((o["count"] - o["filled"]) * o["price"] for o in self.store.open_orders(self.mode))

    def settle(self) -> list[tuple[dict, float]]:
        """Close out positions whose market has a result. Returns [(position, pnl)]."""
        done = []
        for p in self.store.open_positions(self.mode):
            if p["close_ts"] and time.time() < p["close_ts"]:
                try:  # still trading: just refresh the mark
                    m = self.client.market(p["ticker"])
                    if m.two_sided:
                        self.store.x("UPDATE positions SET last_mid=? WHERE ticker=? AND side=? AND mode=?",
                                     (m.bid(p["side"]), p["ticker"], p["side"], self.mode))
                except Exception:
                    pass
                continue
            try:
                m = self.client.market(p["ticker"])
            except Exception:
                continue
            if m.result in ("yes", "no"):
                pnl = self.store.settle_position(self.mode, p["ticker"], p["side"], m.result)
                self._on_settle(p, m.result)
                done.append((p, pnl))
        return done

    def _on_settle(self, p: dict, result: str) -> None:
        pass

    def positions_value(self) -> float:
        return sum(p["count"] * (p["last_mid"] or 0.0) for p in self.store.open_positions(self.mode))


class PaperBroker(BaseBroker):
    """Simulated account. Maker fills are deliberately pessimistic: a resting
    bid only fills when a public trade prints *through* its price, or the
    opposite quote comes down to it."""

    mode = "paper"

    def __init__(self, cfg, client, store):
        super().__init__(cfg, client, store)
        if self.store.get("paper_cash") is None:
            self.store.set("paper_cash", cfg.paper_bankroll)

    def _cash(self) -> float:
        return float(self.store.get("paper_cash", self.cfg.paper_bankroll))

    def _add_cash(self, d: float) -> None:
        self.store.set("paper_cash", round(self._cash() + d, 6))

    def cash(self) -> float:
        return self._cash() - self.resting_value()

    def equity(self) -> float:
        return self._cash() + self.positions_value()

    def place(self, z: Sized) -> str | None:
        s, oid = z.signal, "paper-" + uuid.uuid4().hex[:12]
        close_ts = s.market.close_time.timestamp()
        if s.maker:
            row = _order_row(self.mode, oid, z, "resting", time.time() + (s.ttl or self.cfg.order_ttl_seconds))
            self.store.add_order(row)
            return oid
        count = min(z.count, int(s.market.ask_size(s.side)))
        if count < 1:
            return None
        fee = order_fee(count, s.price, False, s.fee_type, s.fee_mult)
        row = _order_row(self.mode, oid, z, "executed", None)
        row.update(count=count, filled=count, fee=fee)
        self.store.add_order(row)
        self.store.add_fill(self.mode, row, count, s.price, fee, close_ts)
        self._add_cash(-(count * s.price + fee))
        return oid

    def cancel(self, o: dict, why: str) -> None:
        self.store.update_order(o["id"], status="canceled", note=(o.get("note") or "") + f" | {why}")

    def sync(self) -> list[dict]:
        """Check resting orders for simulated fills / expiry. Returns filled orders."""
        filled = []
        for o in self.store.open_orders(self.mode):
            try:
                m = self.client.market(o["ticker"])
            except Exception:
                continue
            if m.status != "active" or time.time() > (o["expires"] or 0):
                self.cancel(o, "expired")
                continue
            hit = m.ask(o["side"]) <= o["price"] + 1e-9
            if not hit:
                try:
                    for t in self.client.trades(o["ticker"], min_ts=int(o["ts"])):
                        created = parse_ts(t.get("created_time"))
                        if created and created.timestamp() <= o["ts"]:
                            continue
                        px = float(t["yes_price_dollars"] if o["side"] == "yes" else t["no_price_dollars"])
                        if px < o["price"] - 1e-9:
                            hit = True
                            break
                except Exception:
                    pass
            if hit:
                fee = order_fee(o["count"], o["price"], True)
                self.store.update_order(o["id"], status="executed", filled=o["count"], fee=fee)
                self.store.add_fill(self.mode, o, o["count"], o["price"], fee, m.close_time.timestamp())
                self._add_cash(-(o["count"] * o["price"] + fee))
                filled.append(o)
        return filled

    def _on_settle(self, p: dict, result: str) -> None:
        if result == p["side"]:
            self._add_cash(p["count"])


class LiveBroker(BaseBroker):
    """Real orders. Cash and settlement payouts come from Kalshi; the store
    only mirrors them for analytics."""

    mode = "live"

    def __init__(self, cfg, client, store):
        super().__init__(cfg, client, store)
        self._bal = {"total": 0.0, "by_shard": {}, "portfolio_value": 0.0}
        self._bal_ts = 0.0

    def _balance(self) -> dict:
        if time.time() - self._bal_ts > 5:
            self._bal = self.client.balance()
            self._bal_ts = time.time()
        return self._bal

    def cash(self) -> float:
        return self._balance()["total"]

    def cash_for(self, market: Market) -> float:
        b = self._balance()
        shard = int(market.raw.get("exchange_index", 0) or 0)
        return b["by_shard"].get(shard, b["total"]) if b["by_shard"] else b["total"]

    def equity(self) -> float:
        b = self._balance()
        return b["total"] + self.resting_value() + self.positions_value()

    def place(self, z: Sized) -> str | None:
        s = z.signal
        try:
            r = self.client.place_order(s.market, s.side, z.count, s.price, post_only=s.maker,
                                        expires_in=(s.ttl or self.cfg.order_ttl_seconds) if s.maker else None)
        except KalshiError as e:
            if "post only cross" in e.body:
                log.info("post-only order would cross on %s; skipped", s.market.ticker)
            elif "insufficient" in e.body:
                log.warning("insufficient balance for %s (exchange shard %s). Move funds to that shard on "
                            "kalshi.com if this keeps happening.", s.market.ticker, s.market.raw.get("exchange_index"))
            else:
                log.error("order rejected %s: %s", s.market.ticker, e)
            return None
        o = r.get("order", r)
        oid = o.get("order_id")
        if not oid:
            return None
        filled = float(o.get("fill_count") or o.get("fill_count_fp") or 0)
        remaining = float(o.get("remaining_count") or o.get("remaining_count_fp") or 0)
        row = _order_row(self.mode, oid, z, "resting" if remaining > 0 else ("executed" if filled else "canceled"),
                         time.time() + (s.ttl or self.cfg.order_ttl_seconds) if s.maker else None)
        self.store.add_order(row)
        self._bal_ts = 0
        if filled > 0:
            self._record_fill(row, filled, s.market.close_time.timestamp())
        return oid

    def _record_fill(self, row: dict, new_total: float, close_ts: float) -> None:
        """Pull authoritative fill and fee numbers for an order from Kalshi."""
        try:
            o = self.client.order(row["id"])
            fees = float(o.get("taker_fees_dollars") or 0) + float(o.get("maker_fees_dollars") or 0)
            cost = float(o.get("taker_fill_cost_dollars") or 0) + float(o.get("maker_fill_cost_dollars") or 0)
            total = float(o.get("fill_count_fp") or new_total)
        except Exception:
            fees, cost, total = 0.0, 0.0, new_total
        delta = total - (row.get("filled") or 0)
        if delta <= 0:
            return
        prev_cost = (row.get("filled") or 0) * row["price"]
        px = (cost - prev_cost) / delta if cost > prev_cost else row["price"]
        if not (0 < px < 1):
            px = row["price"]
        self.store.add_fill(self.mode, row, delta, px, max(fees - (row.get("fee") or 0), 0.0), close_ts)
        self.store.update_order(row["id"], filled=total, fee=fees)

    def cancel(self, o: dict, why: str) -> None:
        try:
            self.client.cancel_order(o["id"], o["ticker"])
        except KalshiError as e:
            if e.status != 404:
                log.warning("cancel %s failed: %s", o["id"], e)
                return
        self.store.update_order(o["id"], status="canceled", note=(o.get("note") or "") + f" | {why}")
        self._bal_ts = 0

    def sync(self) -> list[dict]:
        filled = []
        for o in self.store.open_orders(self.mode):
            try:
                live = self.client.order(o["id"])
            except Exception:
                continue
            total = float(live.get("fill_count_fp") or 0)
            if total > (o["filled"] or 0):
                pos = self.store.q("SELECT close_ts FROM positions WHERE ticker=? LIMIT 1", (o["ticker"],))
                try:
                    close_ts = pos[0]["close_ts"] if pos else self.client.market(o["ticker"]).close_time.timestamp()
                except Exception:
                    close_ts = time.time() + 86400
                self._record_fill(o, total, close_ts)
                filled.append(o)
            status = live.get("status")
            if status in ("executed", "canceled"):
                self.store.update_order(o["id"], status=status)
            elif time.time() > (o["expires"] or 0) + 30:
                self.cancel(o, "expired")
        return filled
