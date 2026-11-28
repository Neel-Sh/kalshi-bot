"""Probability models. Pure functions -- shared by the live engine and the
backtests in research/ so what is tested is what trades."""
from __future__ import annotations

import math


def phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


# -- crypto: digital option on a 60-second average ---------------------------

def realized_vol_per_sec(closes: list[float], bar_seconds: float = 60.0) -> float | None:
    """Zero-mean realised volatility (per sqrt-second) from evenly spaced closes."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 10:
        return None
    return math.sqrt(sum(r * r for r in rets) / len(rets) / bar_seconds)


def crypto_prob_above(spot: float, strike: float, sigma_sec: float, seconds_left: float) -> float:
    """P(mean of the final 60s of the index >= strike).

    The settlement value is an average, which has less variance than a point
    price: for a Brownian path the last-60s mean has variance sigma^2*(tau-40).
    """
    if seconds_left > 60:
        tau_eff = seconds_left - 40.0
    else:
        tau_eff = max(seconds_left, 1.0) / 3.0
    sd = sigma_sec * math.sqrt(tau_eff)
    if sd <= 0 or spot <= 0 or strike <= 0:
        return 1.0 if spot >= strike else 0.0
    return phi(math.log(spot / strike) / sd)


# -- weather: daily high vs integer-degree brackets --------------------------

def bracket_prob(mu: float, sd: float, strike_type: str,
                 floor: float | None, cap: float | None) -> float | None:
    """P(market resolves YES) when the reported high ~ round(Normal(mu, sd)).

    Kalshi brackets are on whole degrees: "between 57 58" is {57, 58},
    "less 57" is <= 56, "greater 64" is >= 65.
    """
    sd = max(sd, 0.3)
    if strike_type == "between" and floor is not None and cap is not None:
        return phi((cap + 0.5 - mu) / sd) - phi((floor - 0.5 - mu) / sd)
    if strike_type == "less" and cap is not None:
        return phi((cap - 0.5 - mu) / sd)
    if strike_type == "greater" and floor is not None:
        return 1.0 - phi((floor + 0.5 - mu) / sd)
    return None


def mean_sd(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n == 0:
        return 0.0, 0.0
    m = sum(xs) / n
    if n < 2:
        return m, 0.0
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


# -- sizing -------------------------------------------------------------------

def kelly_fraction(p: float, price: float, fee: float = 0.0) -> float:
    """Full-Kelly fraction of bankroll for a binary bought at `price` (+fee)."""
    cost = price + fee
    if cost <= 0 or cost >= 1 or p <= cost:
        return 0.0
    return (p - cost) / (1.0 - cost)
