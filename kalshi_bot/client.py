"""Kalshi Trade API v2 client (November 2026 shape).

What changed since the old bot:
  * prices are fixed-point dollar strings, counts are fixed-point strings
  * orders go to POST /portfolio/events/orders with a single-book side:
        bid = buy YES,  ask = sell YES (== buy NO at 1 - price)
    the old /portfolio/orders write endpoints return 410 Gone
  * balances live per exchange shard (weather = 0, crypto = 2)
"""
from __future__ import annotations

import base64
import logging
import time
import uuid

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .market import Market

log = logging.getLogger("kalshi.client")

BASE_URLS = {
    "prod": "https://api.elections.kalshi.com/trade-api/v2",
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
}
API_PREFIX = "/trade-api/v2"


class KalshiError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body = status, body


class KalshiClient:
    """Signed client. With no credentials it still serves public market data."""

    def __init__(self, base_url: str, api_key: str | None = None, private_key_path: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.private_key = None
        if api_key and private_key_path:
            with open(private_key_path, "rb") as f:
                self.private_key = serialization.load_pem_private_key(f.read(), password=None)

    @property
    def authenticated(self) -> bool:
        return self.private_key is not None

    def _headers(self, method: str, path: str) -> dict:
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        if not self.private_key:
            return h
        ts = str(int(time.time() * 1000))
        msg = f"{ts}{method.upper()}{API_PREFIX}{path}".encode()  # path excludes the query string
        sig = self.private_key.sign(
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        h.update({"KALSHI-ACCESS-KEY": self.api_key, "KALSHI-ACCESS-TIMESTAMP": ts,
                  "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()})
        return h

    def _request(self, method: str, path: str, params: dict | None = None,
                 body: dict | None = None, retries: int = 3):
        url = self.base_url + path
        for attempt in range(retries + 1):
            try:
                r = self.session.request(method, url, headers=self._headers(method, path),
                                         params=params, json=body, timeout=20)
            except requests.RequestException:
                if attempt == retries or method != "GET":
                    raise
                time.sleep(0.5 * (attempt + 1))
                continue
            # Only reads are retried: re-sending an order could double it.
            if (r.status_code == 429 or r.status_code >= 500) and method == "GET" and attempt < retries:
                time.sleep(0.6 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise KalshiError(r.status_code, r.text)
            return r.json() if r.text else {}
        raise KalshiError(599, "unreachable")

    # -- public market data ---------------------------------------------------
    def events(self, series_ticker: str, status: str = "open", limit: int = 20) -> list[dict]:
        d = self._request("GET", "/events", {"series_ticker": series_ticker, "status": status,
                                              "with_nested_markets": "true", "limit": limit})
        return d.get("events", [])

    def markets(self, series_ticker: str, status: str = "open", limit: int = 200) -> list[Market]:
        d = self._request("GET", "/markets", {"series_ticker": series_ticker, "status": status, "limit": limit})
        return [Market.from_json(m) for m in d.get("markets", [])]

    def market(self, ticker: str) -> Market:
        return Market.from_json(self._request("GET", f"/markets/{ticker}")["market"])

    def series(self, ticker: str) -> dict:
        return self._request("GET", f"/series/{ticker}").get("series", {})

    def trades(self, ticker: str, min_ts: int | None = None, limit: int = 200) -> list[dict]:
        p = {"ticker": ticker, "limit": limit}
        if min_ts:
            p["min_ts"] = int(min_ts)
        return self._request("GET", "/markets/trades", p).get("trades", [])

    # -- portfolio --------------------------------------------------------------
    def balance(self) -> dict:
        """{'total': $, 'by_shard': {index: $}} of available cash."""
        d = self._request("GET", "/portfolio/balance")
        by = {}
        for b in d.get("balance_breakdown") or []:
            try:
                by[int(b.get("exchange_index", 0))] = float(b.get("balance_dollars") or (b.get("balance", 0) / 100))
            except (TypeError, ValueError):
                pass
        total = float(d.get("balance_dollars") or d.get("balance", 0) / 100)
        return {"total": total, "by_shard": by, "portfolio_value": d.get("portfolio_value", 0) / 100}

    def positions(self) -> list[dict]:
        d = self._request("GET", "/portfolio/positions", {"count_filter": "position", "limit": 200})
        return d.get("market_positions", [])

    def order(self, order_id: str) -> dict:
        return self._request("GET", f"/portfolio/orders/{order_id}").get("order", {})

    def resting_orders(self) -> list[dict]:
        return self._request("GET", "/portfolio/orders", {"status": "resting", "limit": 200}).get("orders", [])

    # -- trading ----------------------------------------------------------------
    def place_order(self, market: Market, side: str, count: int, price: float, *,
                    post_only: bool, expires_in: int | None = None, client_order_id: str | None = None) -> dict:
        """Buy `count` contracts of `side` ('yes'|'no') at `price` dollars for that side.

        post_only=True rests as a maker (rejected if it would cross);
        post_only=False sends an immediate-or-cancel taker order.
        """
        yes_price = price if side == "yes" else 1.0 - price
        body = {
            "ticker": market.ticker,
            "side": "bid" if side == "yes" else "ask",
            "count": f"{int(count)}",
            "price": f"{yes_price:.4f}",
            "time_in_force": "good_till_canceled" if post_only else "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": client_order_id or str(uuid.uuid4()),
            "exchange_index": int(market.raw.get("exchange_index", 0) or 0),
        }
        if post_only:
            body["post_only"] = True
            body["cancel_order_on_pause"] = True
            if expires_in:
                body["expiration_time"] = int(time.time()) + int(expires_in)
        return self._request("POST", "/portfolio/events/orders", body=body, retries=0)

    def cancel_order(self, order_id: str, ticker: str) -> dict:
        return self._request("DELETE", f"/portfolio/events/orders/{order_id}",
                             params={"market_ticker": ticker}, retries=0)
