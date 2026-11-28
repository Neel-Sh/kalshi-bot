"""Typed view over Kalshi market JSON.

Kalshi now returns prices as fixed-point dollar strings (``yes_bid_dollars``)
and sizes as fixed-point contract strings (``yes_bid_size_fp``). The old
integer-cent fields are gone, so everything here works in float dollars.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_ts(v) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


@dataclass
class Market:
    ticker: str
    event_ticker: str
    series: str
    title: str
    status: str
    result: str
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    last: float
    volume: float
    open_interest: float
    open_time: datetime | None
    close_time: datetime | None
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    price_ranges: list[tuple[float, float, float]]
    raw: dict

    @classmethod
    def from_json(cls, m: dict) -> "Market":
        ticker = m.get("ticker", "")
        event = m.get("event_ticker", "") or ticker.rsplit("-", 1)[0]
        ranges = []
        for r in m.get("price_ranges") or []:
            ranges.append((_f(r.get("start")), _f(r.get("end")), _f(r.get("step"), 0.01)))
        fs, cs = m.get("floor_strike"), m.get("cap_strike")
        return cls(
            ticker=ticker,
            event_ticker=event,
            series=event.split("-", 1)[0],
            title=m.get("title", ""),
            status=m.get("status", ""),
            result=m.get("result", "") or "",
            yes_bid=_f(m.get("yes_bid_dollars")),
            yes_ask=_f(m.get("yes_ask_dollars"), 1.0),
            yes_bid_size=_f(m.get("yes_bid_size_fp")),
            yes_ask_size=_f(m.get("yes_ask_size_fp")),
            last=_f(m.get("last_price_dollars")),
            volume=_f(m.get("volume_fp")),
            open_interest=_f(m.get("open_interest_fp")),
            open_time=parse_ts(m.get("open_time")),
            close_time=parse_ts(m.get("close_time")),
            strike_type=m.get("strike_type", "") or "",
            floor_strike=None if fs is None else _f(fs),
            cap_strike=None if cs is None else _f(cs),
            price_ranges=ranges or [(0.0, 1.0, 0.01)],
            raw=m,
        )

    # -- book helpers (buying NO at x == selling YES at 1-x) ------------------
    def bid(self, side: str) -> float:
        return self.yes_bid if side == "yes" else round(1.0 - self.yes_ask, 4)

    def ask(self, side: str) -> float:
        return self.yes_ask if side == "yes" else round(1.0 - self.yes_bid, 4)

    def ask_size(self, side: str) -> float:
        return self.yes_ask_size if side == "yes" else self.yes_bid_size

    @property
    def spread(self) -> float:
        return round(self.yes_ask - self.yes_bid, 4)

    @property
    def mid(self) -> float:
        return (self.yes_bid + self.yes_ask) / 2.0

    @property
    def two_sided(self) -> bool:
        return 0.0 < self.yes_bid < self.yes_ask < 1.0

    def seconds_left(self, now: datetime | None = None) -> float:
        if not self.close_time:
            return float("inf")
        now = now or datetime.now(timezone.utc)
        return (self.close_time - now).total_seconds()

    def tick(self, price: float) -> float:
        for start, end, step in self.price_ranges:
            if start <= price <= end:
                return step
        return 0.01

    def round_price(self, price: float, down: bool = True) -> float:
        """Snap a price onto this market's tick grid (never crossing 0 or 1)."""
        step = self.tick(price)
        n = price / step
        n = int(n + 1e-9) if down else int(-(-n // 1) if abs(n - round(n)) > 1e-9 else round(n))
        p = round(n * step, 4)
        return min(max(p, step), round(1.0 - step, 4))
