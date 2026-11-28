"""Kalshi fee model.

Taker fee per order = ceil_to_cent(0.07 * multiplier * contracts * P * (1 - P)).
Resting (maker) orders are free on "quadratic" series and pay a quarter of the
taker rate on "quadratic_with_maker_fees" series. The series object exposes
``fee_type`` and ``fee_multiplier``; the engine passes those in.

Rounding is per order, so a 1-contract taker order at 95c pays a full 1c
(~3x the nominal fee). Sizing code must use ``order_fee`` -- not the smooth
per-contract formula -- or tiny orders look far better than they are.
"""
from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175


def fee_rate(maker: bool, fee_type: str = "quadratic", multiplier: float = 1.0) -> float:
    if fee_type == "flat":
        return 0.0
    if maker:
        return MAKER_RATE * multiplier if fee_type == "quadratic_with_maker_fees" else 0.0
    return TAKER_RATE * multiplier


def order_fee(count: float, price: float, maker: bool = False,
              fee_type: str = "quadratic", multiplier: float = 1.0) -> float:
    """Total fee in dollars for one order, rounded up to the cent."""
    rate = fee_rate(maker, fee_type, multiplier)
    if rate <= 0 or count <= 0:
        return 0.0
    raw = rate * count * price * (1.0 - price)
    return math.ceil(raw * 100.0 - 1e-9) / 100.0


def fee_per_contract(count: float, price: float, maker: bool = False,
                     fee_type: str = "quadratic", multiplier: float = 1.0) -> float:
    if count <= 0:
        return 0.0
    return order_fee(count, price, maker, fee_type, multiplier) / count
