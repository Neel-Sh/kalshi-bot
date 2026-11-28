"""Position sizing and account-level brakes.

Sizing is fractional Kelly on the *blended* probability, then clipped by
per-event and total-exposure caps. With a small bankroll the caps usually
bind before Kelly does; that is intentional -- estimation error on a few
dozen trades is far larger than the edge being estimated.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .config import Config
from .fees import fee_per_contract, order_fee
from .models import kelly_fraction
from .strategies import Signal


@dataclass
class Sized:
    signal: Signal
    count: int
    cost: float
    fee: float
    reason: str = ""


class RiskManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.halt_reason: str | None = None

    def check_account(self, equity: float, peak: float, day_start: float) -> bool:
        """False (and a reason) when new entries must stop."""
        self.halt_reason = None
        if peak > 0 and equity < peak * (1.0 - self.cfg.max_drawdown):
            self.halt_reason = f"drawdown stop: equity ${equity:.2f} is {1 - equity / peak:.0%} below peak ${peak:.2f}"
        elif day_start > 0 and equity < day_start * (1.0 - self.cfg.daily_loss_limit):
            self.halt_reason = f"daily loss limit: ${equity:.2f} vs ${day_start:.2f} at start of day"
        elif equity < 2.0:
            self.halt_reason = "bankroll below $2"
        return self.halt_reason is None

    def size(self, s: Signal, equity: float, cash: float,
             event_exposure: float, total_exposure: float, open_events: int, new_event: bool) -> Sized | None:
        cfg = self.cfg
        if new_event and open_events >= cfg.max_open_events:
            return None
        fee1 = fee_per_contract(3, s.price, s.maker, s.fee_type, s.fee_mult)
        k = kelly_fraction(s.prob, s.price, fee1) * cfg.kelly_fraction
        if k <= 0:
            return None
        per_contract = s.price + fee1
        budget = min(
            k * equity,
            cfg.max_event_fraction * equity - event_exposure,
            cfg.max_total_exposure * equity - total_exposure,
            cash * 0.98,
        )
        count = int(math.floor(budget / per_contract + 1e-9))
        if count < 1:
            # Kelly asks for less than one contract. Allow a single contract only
            # if it stays inside the hard caps -- otherwise a $25 account never trades.
            room = min(cfg.max_event_fraction * equity - event_exposure,
                       cfg.max_total_exposure * equity - total_exposure, cash * 0.98)
            if per_contract <= room and k * equity >= 0.4 * per_contract:
                count = 1
            else:
                return None
        fee = order_fee(count, s.price, s.maker, s.fee_type, s.fee_mult)
        # Re-check the edge with the real (rounded-up) fee for this exact size.
        if s.prob - s.price - fee / count < max(0.5 * s.edge, 0.005):
            return None
        return Sized(s, count, count * s.price, fee)


def day_key() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())
