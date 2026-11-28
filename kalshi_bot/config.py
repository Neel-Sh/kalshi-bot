"""All tunables in one place. Every value can be overridden from .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    return int(_f(name, default))


def _b(name: str, default: bool) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str, default: str) -> list[str]:
    return [x.strip().upper() for x in os.getenv(name, default).split(",") if x.strip()]


@dataclass
class Config:
    env: str = field(default_factory=lambda: os.getenv("KALSHI_ENV", "demo").lower())
    # paper = simulate fills against live public data, never send an order.
    mode: str = field(default_factory=lambda: os.getenv("TRADING_MODE", "paper").lower())
    paper_bankroll: float = field(default_factory=lambda: _f("PAPER_BANKROLL", 25.0))
    db_path: str = field(default_factory=lambda: os.getenv(
        "KALSHI_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kalshi_bot_v2.db")))
    loop_seconds: int = field(default_factory=lambda: _i("LOOP_SECONDS", 15))

    # -- strategies -----------------------------------------------------------
    weather_enabled: bool = field(default_factory=lambda: _b("WEATHER_ENABLED", True))
    weather_series: list[str] = field(default_factory=lambda: _list("WEATHER_SERIES", ""))  # empty = all known
    # Market families beyond temperature highs (see kalshi_bot/universe.py).
    universe_categories: list[str] = field(default_factory=lambda: [
        c.lower() for c in _list("UNIVERSE_CATEGORIES", "weather,financials,economics,commodities,crypto")])
    picks_per_event: int = field(default_factory=lambda: _i("PICKS_PER_EVENT", 2))
    # Allocation: each category's share of the risk budget follows its measured results.
    alloc_prior_contracts: float = field(default_factory=lambda: _f("ALLOC_PRIOR_CONTRACTS", 60.0))
    alloc_max_share: float = field(default_factory=lambda: _f("ALLOC_MAX_SHARE", 0.45))
    crypto_enabled: bool = field(default_factory=lambda: _b("CRYPTO_ENABLED", True))
    crypto_symbols: list[str] = field(default_factory=lambda: _list("CRYPTO_SYMBOLS", "BTC,ETH,SOL,XRP"))
    # Fast tier (15-minute crypto). shadow = score only; paper = trade in paper mode
    # only; live = trade with real money too. Backtests say this tier loses, so real
    # money needs the explicit "live" opt-in.
    crypto_mode: str = field(default_factory=lambda: os.getenv("CRYPTO_MODE", "paper").lower())
    crypto_min_price: float = field(default_factory=lambda: _f("CRYPTO_MIN_PRICE", 0.60))
    crypto_max_price: float = field(default_factory=lambda: _f("CRYPTO_MAX_PRICE", 0.90))
    crypto_order_ttl: int = field(default_factory=lambda: _i("CRYPTO_ORDER_TTL", 90))

    # -- entry rules ----------------------------------------------------------
    # Favourite-side maker (the live strategy).
    fav_min_price: float = field(default_factory=lambda: _f("FAV_MIN_PRICE", 0.50))
    fav_max_price: float = field(default_factory=lambda: _f("FAV_MAX_PRICE", 0.95))
    fav_edge: float = field(default_factory=lambda: _f("FAV_EDGE", 0.02))            # assumed edge per contract
    # Risk tiers: a favourite below this price is "high risk" (bigger payoff, loses more often).
    low_risk_min_price: float = field(default_factory=lambda: _f("LOW_RISK_MIN_PRICE", 0.80))
    high_risk_share: float = field(default_factory=lambda: _f("HIGH_RISK_SHARE", 0.40))  # of the exposure budget
    # Model-driven entries (unused by default; kept for experiments).
    min_edge: float = field(default_factory=lambda: _f("MIN_EDGE", 0.06))            # model prob - all-in cost
    min_price: float = field(default_factory=lambda: _f("MIN_PRICE", 0.15))          # no longshots
    max_price: float = field(default_factory=lambda: _f("MAX_PRICE", 0.92))
    max_spread: float = field(default_factory=lambda: _f("MAX_SPREAD", 0.10))
    model_weight: float = field(default_factory=lambda: _f("MODEL_WEIGHT", 0.5))      # shrink model toward market
    weather_min_hours_left: float = field(default_factory=lambda: _f("WEATHER_MIN_HOURS_LEFT", 13.0))
    weather_sigma_floor: float = field(default_factory=lambda: _f("WEATHER_SIGMA_FLOOR", 1.6))
    maker_only: bool = field(default_factory=lambda: _b("MAKER_ONLY", True))
    order_ttl_seconds: int = field(default_factory=lambda: _i("ORDER_TTL_SECONDS", 7200))

    # -- risk -------------------------------------------------------------------
    kelly_fraction: float = field(default_factory=lambda: _f("KELLY_FRACTION", 0.25))
    max_event_fraction: float = field(default_factory=lambda: _f("MAX_EVENT_FRACTION", 0.08))
    max_total_exposure: float = field(default_factory=lambda: _f("MAX_TOTAL_EXPOSURE", 0.60))
    max_open_events: int = field(default_factory=lambda: _i("MAX_OPEN_EVENTS", 30))
    daily_loss_limit: float = field(default_factory=lambda: _f("DAILY_LOSS_LIMIT", 0.15))
    max_drawdown: float = field(default_factory=lambda: _f("MAX_DRAWDOWN", 0.40))     # hard stop from peak

    @property
    def crypto_trades(self) -> bool:
        return self.crypto_mode == "live" or (self.crypto_mode == "paper" and self.mode == "paper")

    def public(self) -> dict:
        d = dict(self.__dict__)
        d.pop("db_path", None)
        d["crypto_trades"] = self.crypto_trades
        return d


def load_accounts() -> list[dict]:
    accounts = []
    for i in range(1, 10):
        key = os.getenv(f"KALSHI_ACCOUNT_{i}_API_KEY")
        if not key:
            break
        accounts.append({
            "name": os.getenv(f"KALSHI_ACCOUNT_{i}_NAME", f"Account {i}"),
            "api_key": key,
            "private_key_path": os.getenv(f"KALSHI_ACCOUNT_{i}_PRIVATE_KEY_PATH", f"./kalshi_private_key_{i}.pem"),
        })
    if not accounts and os.getenv("KALSHI_API_KEY"):
        accounts.append({"name": "Default", "api_key": os.getenv("KALSHI_API_KEY"),
                         "private_key_path": os.getenv("KALSHI_PRIVATE_KEY_PATH", "./kalshi_private_key.pem")})
    return accounts
