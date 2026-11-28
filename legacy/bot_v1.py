import os
import re
import sys
import time
import json
import base64
import math
import logging
import sqlite3
import threading
from datetime import datetime, timezone, timedelta

import requests
from dotenv import load_dotenv
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

try:
    import websocket as _ws_module
    HAS_WEBSOCKET = True
except ImportError:
    HAS_WEBSOCKET = False

load_dotenv()

logging.basicConfig(
    level=logging.DEBUG if os.getenv("BOT_DEBUG", "").strip().lower() in {"1", "true", "yes"} else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("kalshi-bot")

BASE_URLS = {
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
    "prod": "https://api.elections.kalshi.com/trade-api/v2",
}

# ── Configuration ────────────────────────────────────────────────────────────

STRATEGY_MODE = os.getenv("STRATEGY_MODE", "reset").strip().lower()  # reset | calibrated
if STRATEGY_MODE not in {"reset", "calibrated"}:
    log.warning(f"Invalid STRATEGY_MODE='{STRATEGY_MODE}', defaulting to 'reset'.")
    STRATEGY_MODE = "reset"
BET_FRACTION = float(os.getenv("BET_FRACTION", "0.03"))    # fixed fraction in reset mode (conservative)
BET_FRACTION_MAX = float(os.getenv("BET_FRACTION_MAX", "0.05"))  # cap Kelly in calibrated mode
MAX_CLOSE_MINUTES = int(os.getenv("MAX_CLOSE_MINUTES", "65"))  # capture hourly crypto markets
MAX_BETS_PER_CYCLE = int(os.getenv("MAX_BETS_PER_CYCLE", "1"))
LOOP_INTERVAL_SECONDS = 10  # scan more frequently
PAUSED_LOOP_INTERVAL_SECONDS = int(os.getenv("PAUSED_LOOP_INTERVAL_SECONDS", "20"))
MAX_TRADES_PER_EVENT = int(os.getenv("MAX_TRADES_PER_EVENT", "1"))
MARKET_PAGE_LIMIT = int(os.getenv("MARKET_PAGE_LIMIT", "500"))
MAX_MARKETS_SCAN = int(os.getenv("MAX_MARKETS_SCAN", "25000"))

MIN_SCORE = int(os.getenv("MIN_SCORE", "60"))             # only high-conviction trades
MIN_CRYPTO_SCORE = int(os.getenv("MIN_CRYPTO_SCORE", "90"))  # only [90+] bucket is profitable per calibration data
MAX_CRYPTO_SCORE = int(os.getenv("MAX_CRYPTO_SCORE", "105"))  # data shows scores 105+ lose money — reject them
MIN_ODDS = float(os.getenv("MIN_ODDS", "0.30"))           # allow more mid-probability candidates
MIN_CRYPTO_ODDS = float(os.getenv("MIN_CRYPTO_ODDS", "0.50"))  # 50¢+ minimum — too uncertain below this near expiry
MAX_ODDS = float(os.getenv("MAX_ODDS", "0.995"))          # avoid over-rejecting due to one expensive side
MAX_SPREAD_CENTS = int(os.getenv("MAX_SPREAD_CENTS", "3"))  # tighter spread = better liquidity, less slippage
MIN_NBA_PERIOD_TO_BET = 3     # Q3+ only (second half or later)
MIN_NCAAB_PERIOD_TO_BET = 2   # H2+ only (second half or later)
SIMPLE_MIN_VOLUME = int(os.getenv("SIMPLE_MIN_VOLUME", "300"))
SIMPLE_MIN_PRICE = float(os.getenv("SIMPLE_MIN_PRICE", "0.55"))  # allow 55¢+ for better risk:reward
SIMPLE_MAX_PRICE = float(os.getenv("SIMPLE_MAX_PRICE", "0.78"))  # cap at 78¢ — need <78% WR to profit, our WR is ~80%
SIMPLE_MAX_SPREAD_CENTS = int(os.getenv("SIMPLE_MAX_SPREAD_CENTS", "3"))  # tightened to match MAX_SPREAD_CENTS
RESET_MIN_MINUTES_LEFT = float(os.getenv("RESET_MIN_MINUTES_LEFT", "2"))
RESET_MIN_NET_EDGE_CENTS = float(os.getenv("RESET_MIN_NET_EDGE_CENTS", "1.0"))

# Fee-aware execution defaults
POST_ONLY_ORDERS = os.getenv("POST_ONLY_ORDERS", "1").strip().lower() not in {"0", "false", "no", "off"}
TAKER_FEE_RATE = float(os.getenv("TAKER_FEE_RATE", "0.07"))
MAKER_FEE_RATE = float(os.getenv("MAKER_FEE_RATE", "0.0175"))
MIN_NET_EDGE_CENTS = float(os.getenv("MIN_NET_EDGE_CENTS", "1.0"))    # must clear fees with margin
MIN_SPORTS_NET_EDGE_CENTS = float(os.getenv("MIN_SPORTS_NET_EDGE_CENTS", "1.0"))
EDGE_SAFETY_BUFFER_CENTS = float(os.getenv("EDGE_SAFETY_BUFFER_CENTS", "0.10"))
MAX_MODEL_EDGE_CENTS = float(os.getenv("MAX_MODEL_EDGE_CENTS", "4.0"))  # slightly more room

# Crypto-specific: minimum price buffer above/below strike to even consider a bet
MIN_CRYPTO_BUFFER_PCT = float(os.getenv("MIN_CRYPTO_BUFFER_PCT", "0.04"))  # 4% buffer — balanced: enough safety, still finds 55-78¢ contracts
MAX_CRYPTO_MINUTES_LEFT_15M = float(os.getenv("MAX_CRYPTO_MINUTES_LEFT_15M", "5"))   # last 5 min for 15-min markets
MAX_CRYPTO_MINUTES_LEFT_60M = float(os.getenv("MAX_CRYPTO_MINUTES_LEFT_60M", "15"))  # last 15 min for hourly markets
MAX_CONCURRENT_CRYPTO = int(os.getenv("MAX_CONCURRENT_CRYPTO", "2"))  # max open crypto bets at once
MAX_CONCURRENT_PER_SYMBOL = int(os.getenv("MAX_CONCURRENT_PER_SYMBOL", "1"))  # max 1 bet per crypto symbol
CRYPTO_PRICE_MAX_AGE_SECONDS = int(os.getenv("CRYPTO_PRICE_MAX_AGE_SECONDS", "45"))  # skip cycle if stale

# Stop-loss: sell position if market moves against us by this many cents
STOP_LOSS_ENABLED = os.getenv("STOP_LOSS_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
STOP_LOSS_CENTS = int(os.getenv("STOP_LOSS_CENTS", "5"))  # exit if ask drops 5c+ below entry
# For short-lived binary crypto markets, stop-loss often crystallizes noise losses.
STOP_LOSS_CRYPTO_ENABLED = os.getenv("STOP_LOSS_CRYPTO_ENABLED", "0").strip().lower() not in {"0", "false", "no", "off"}

# Early exit: sell winning positions before expiry to lock in profit and avoid reversal
EARLY_EXIT_ENABLED = os.getenv("EARLY_EXIT_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
EARLY_EXIT_MIN_PROFIT_CENTS = int(os.getenv("EARLY_EXIT_MIN_PROFIT_CENTS", "3"))  # min profit to trigger early exit
EARLY_EXIT_MAX_MINUTES_LEFT = float(os.getenv("EARLY_EXIT_MAX_MINUTES_LEFT", "3"))  # only exit when ≤3 min left
EARLY_EXIT_BID_FLOOR_CENTS = int(os.getenv("EARLY_EXIT_BID_FLOOR_CENTS", "82"))  # exit if bid ≥ 82¢ (lower to match new price range)

# Calibration + risk controls
SCORE_BUCKET_SIZE = int(os.getenv("SCORE_BUCKET_SIZE", "10"))
CALIBRATION_MIN_SAMPLES = int(os.getenv("CALIBRATION_MIN_SAMPLES", "8"))
CALIBRATION_BLEND_SAMPLES = int(os.getenv("CALIBRATION_BLEND_SAMPLES", "40"))
KELLY_NO_DATA_FACTOR = float(os.getenv("KELLY_NO_DATA_FACTOR", "0.35"))
KELLY_MIN_FACTOR = float(os.getenv("KELLY_MIN_FACTOR", "0.30"))
DRAWDOWN_SOFT_PCT = float(os.getenv("DRAWDOWN_SOFT_PCT", "0.10"))
DRAWDOWN_HARD_PCT = float(os.getenv("DRAWDOWN_HARD_PCT", "0.30"))
DRAWDOWN_MIN_FACTOR = float(os.getenv("DRAWDOWN_MIN_FACTOR", "0.50"))
CRYPTO_REGIME_MIN_SAMPLES = int(os.getenv("CRYPTO_REGIME_MIN_SAMPLES", "6"))
CRYPTO_REGIME_MIN_AVG_PNL_CENTS = float(os.getenv("CRYPTO_REGIME_MIN_AVG_PNL_CENTS", "0.0"))
CRYPTO_REGIME_SOFT_SYMBOLS = {
    symbol.strip().upper()
    for symbol in os.getenv("CRYPTO_REGIME_SOFT_SYMBOLS", "").split(",")
    if symbol.strip()
}
CRYPTO_REGIME_SOFT_MIN_SCORE = int(os.getenv("CRYPTO_REGIME_SOFT_MIN_SCORE", "90"))
CRYPTO_REGIME_SOFT_EDGE_BONUS_CENTS = float(
    os.getenv("CRYPTO_REGIME_SOFT_EDGE_BONUS_CENTS", "0.4")
)

# Data source pacing
CRYPTO_PRICE_CACHE_TTL_SECONDS = int(os.getenv("CRYPTO_PRICE_CACHE_TTL_SECONDS", "30"))
CRYPTO_PRICE_RETRY_BACKOFF_SECONDS = int(os.getenv("CRYPTO_PRICE_RETRY_BACKOFF_SECONDS", "180"))
ORDER_REFRESH_404_GRACE_SECONDS = int(os.getenv("ORDER_REFRESH_404_GRACE_SECONDS", "45"))

SPORTS_POSITIVE_KEYWORDS = (
    " win", "wins", " beat", "defeat", "cover", "spread", "moneyline",
    "total", "over ", "under ", "score", "points", "lead", "margin",
)
SPORTS_NEGATIVE_KEYWORDS = (
    "announcer", "commentator", "mention", "say during", "broadcast",
    "interview", "pregame", "halftime", "first basket", "first touchdown",
    "player", "rebounds", "assists", "3-pointer", "three-pointer",
)

ESPN_ENDPOINTS = {
    "NBA":   "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "NCAAB": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
    # "NFL":  "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
    # "NHL":  "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
}

CRYPTO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
    "XRP": "ripple", "DOGE": "dogecoin", "ADA": "cardano",
    "AVAX": "avalanche-2", "LINK": "chainlink", "DOT": "polkadot",
    "MATIC": "matic-network",
}

CRYPTO_SYMBOL_TICKER_RE = re.compile(r"^KX([A-Z]{2,5}?)(?:15M|D|E)?(?:-|$)")
CRYPTO_STRIKE_TICKER_RE = re.compile(r"^KX([A-Z]{2,5}?)(?:D|E)?-[^-]+-[TB]([\d.]+)$")

_crypto_cache_prices: dict[str, float] = {}
_crypto_cache_fetched_at = 0.0
_crypto_backoff_until = 0.0

# Coinbase WebSocket: Kalshi symbol -> Coinbase product ID
COINBASE_PRODUCTS = {
    "BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD",
    "XRP": "XRP-USD", "DOGE": "DOGE-USD", "ADA": "ADA-USD",
    "AVAX": "AVAX-USD", "LINK": "LINK-USD", "DOT": "DOT-USD",
    "MATIC": "MATIC-USD",
}
_COINBASE_TO_KALSHI = {v: k for k, v in COINBASE_PRODUCTS.items()}


class CoinbaseWSFeed:
    """Real-time crypto prices via Coinbase WebSocket. Falls back to CoinGecko if unavailable."""

    def __init__(self):
        self._prices: dict[str, float] = {}
        self._lock = threading.Lock()
        self._last_update: float = 0.0
        self._connected = False
        self._ws = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def start(self):
        if not HAS_WEBSOCKET:
            log.warning("websocket-client not installed — Coinbase WS disabled, using CoinGecko only.")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="coinbase-ws")
        self._thread.start()
        log.info("Coinbase WebSocket feed starting...")

    def stop(self):
        self._stop_event.set()
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    @property
    def connected(self) -> bool:
        return self._connected

    def get_prices(self) -> dict[str, float]:
        with self._lock:
            return dict(self._prices)

    @property
    def last_update_age(self) -> float:
        return time.time() - self._last_update if self._last_update > 0 else float("inf")

    def _run(self):
        while not self._stop_event.is_set():
            try:
                self._connect()
            except Exception as e:
                log.warning(f"Coinbase WS error: {e}. Reconnecting in 5s...")
                self._connected = False
            if not self._stop_event.is_set():
                self._stop_event.wait(5)

    def _connect(self):
        url = "wss://ws-feed.exchange.coinbase.com"
        ws = _ws_module.WebSocket()
        ws.settimeout(30)
        ws.connect(url)
        self._ws = ws

        # Subscribe to ticker channel for all products
        subscribe_msg = json.dumps({
            "type": "subscribe",
            "channels": [{"name": "ticker", "product_ids": list(COINBASE_PRODUCTS.values())}],
        })
        ws.send(subscribe_msg)
        self._connected = True
        log.info(f"Coinbase WebSocket connected ({len(COINBASE_PRODUCTS)} symbols)")

        while not self._stop_event.is_set():
            try:
                raw = ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
                if msg.get("type") != "ticker":
                    continue
                product_id = msg.get("product_id")
                kalshi_sym = _COINBASE_TO_KALSHI.get(product_id)
                if kalshi_sym and "price" in msg:
                    price = float(msg["price"])
                    with self._lock:
                        self._prices[kalshi_sym] = price
                        self._last_update = time.time()
            except _ws_module.WebSocketTimeoutException:
                try:
                    ws.ping()
                except Exception:
                    break
            except _ws_module.WebSocketConnectionClosedException:
                break
            except Exception as e:
                log.debug(f"Coinbase WS recv error: {e}")
                break

        self._connected = False
        try:
            ws.close()
        except Exception:
            pass


# Global Coinbase feed instance — starts automatically on import
_binance_feed = CoinbaseWSFeed()
_binance_feed.start()


# ── Crypto Volatility Tracker ───────────────────────────────────────────────
# Records price snapshots each cycle to compute rolling volatility per symbol.
# Volatility = annualized std dev of log-returns, but we use a short window
# (last ~10 snapshots ≈ last ~5 min at 30s cache TTL) for real-time reactivity.

CRYPTO_VOL_WINDOW = int(os.getenv("CRYPTO_VOL_WINDOW", "10"))         # snapshots to keep
CRYPTO_VOL_HIGH_THRESHOLD = float(os.getenv("CRYPTO_VOL_HIGH_THRESHOLD", "0.003"))  # per-interval log-return std
CRYPTO_VOL_EXTREME_THRESHOLD = float(os.getenv("CRYPTO_VOL_EXTREME_THRESHOLD", "0.006"))
CRYPTO_MOMENTUM_REJECT_THRESHOLD = float(os.getenv("CRYPTO_MOMENTUM_REJECT_THRESHOLD", "-0.03"))  # AGGRESSIVE: only reject extreme adverse momentum


class CryptoVolatilityTracker:
    """Tracks rolling price history per symbol and computes real-time volatility metrics."""

    def __init__(self, window: int = CRYPTO_VOL_WINDOW):
        self.window = window
        self._history: dict[str, list[tuple[float, float]]] = {}  # symbol -> [(timestamp, price), ...]
        self._lock = threading.Lock()

    def record(self, prices: dict[str, float]):
        """Record a price snapshot for all symbols."""
        ts = time.time()
        with self._lock:
            for symbol, price in prices.items():
                if price <= 0:
                    continue
                hist = self._history.setdefault(symbol, [])
                hist.append((ts, price))
                if len(hist) > self.window:
                    self._history[symbol] = hist[-self.window:]

    def get_volatility(self, symbol: str) -> float:
        """Compute rolling std dev of log-returns for a symbol.

        Returns 0.0 if insufficient data (need at least 3 snapshots).
        """
        with self._lock:
            hist = self._history.get(symbol, [])
        if len(hist) < 3:
            return 0.0
        log_returns = []
        for i in range(1, len(hist)):
            prev_price = hist[i - 1][1]
            curr_price = hist[i][1]
            if prev_price > 0:
                log_returns.append(math.log(curr_price / prev_price))
        if len(log_returns) < 2:
            return 0.0
        mean_r = sum(log_returns) / len(log_returns)
        variance = sum((r - mean_r) ** 2 for r in log_returns) / (len(log_returns) - 1)
        return math.sqrt(variance)

    def get_momentum(self, symbol: str) -> float:
        """Compute recent price momentum as average log-return over the window.

        Positive = price trending up, negative = trending down.
        """
        with self._lock:
            hist = self._history.get(symbol, [])
        if len(hist) < 2:
            return 0.0
        # Use last 3-5 snapshots for short-term momentum
        recent = hist[-min(5, len(hist)):]
        if recent[0][1] <= 0:
            return 0.0
        return math.log(recent[-1][1] / recent[0][1])

    def get_dynamic_buffer(self, symbol: str, base_buffer: float, minutes_left: float) -> float:
        """Compute volatility-adjusted minimum buffer.

        Higher volatility or more time remaining = need bigger buffer.
        """
        vol = self.get_volatility(symbol)
        if vol <= 0:
            return base_buffer

        # Scale buffer by volatility relative to baseline
        # At normal vol, use base buffer. At high vol, scale up.
        vol_multiplier = 1.0
        if vol >= CRYPTO_VOL_EXTREME_THRESHOLD:
            vol_multiplier = 2.0    # extreme vol: double the buffer requirement
        elif vol >= CRYPTO_VOL_HIGH_THRESHOLD:
            # Linear interpolation between 1.0 and 2.0
            ratio = (vol - CRYPTO_VOL_HIGH_THRESHOLD) / max(0.0001, CRYPTO_VOL_EXTREME_THRESHOLD - CRYPTO_VOL_HIGH_THRESHOLD)
            vol_multiplier = 1.0 + ratio

        # More time remaining = more exposure to volatility (gentle scaling)
        time_multiplier = 1.0 + max(0.0, (minutes_left - 1.0)) * 0.05

        return base_buffer * vol_multiplier * time_multiplier

    def get_kelly_vol_scale(self, symbol: str) -> float:
        """AGGRESSIVE: minimal vol scaling — high vol = opportunity, not risk."""
        vol = self.get_volatility(symbol)
        if vol <= 0 or vol < CRYPTO_VOL_HIGH_THRESHOLD * 0.5:
            return 1.0
        if vol >= CRYPTO_VOL_EXTREME_THRESHOLD:
            return 0.7  # only slight reduction even at extreme vol
        ratio = (vol - CRYPTO_VOL_HIGH_THRESHOLD * 0.5) / max(0.0001, CRYPTO_VOL_EXTREME_THRESHOLD - CRYPTO_VOL_HIGH_THRESHOLD * 0.5)
        return max(0.7, 1.0 - ratio * 0.3)

    def get_stats(self, symbol: str) -> dict:
        """Return a summary dict for logging/diagnostics."""
        vol = self.get_volatility(symbol)
        mom = self.get_momentum(symbol)
        with self._lock:
            n_snapshots = len(self._history.get(symbol, []))
        return {
            "volatility": round(vol, 6),
            "momentum": round(mom, 6),
            "snapshots": n_snapshots,
            "vol_level": "extreme" if vol >= CRYPTO_VOL_EXTREME_THRESHOLD
                         else "high" if vol >= CRYPTO_VOL_HIGH_THRESHOLD
                         else "normal",
        }


crypto_vol_tracker = CryptoVolatilityTracker()


# ── Adaptive Learner ─────────────────────────────────────────────────────────

LEARNER_MIN_SAMPLES = int(os.getenv("LEARNER_MIN_SAMPLES", "5"))  # min trades before using learned adjustments

class AdaptiveLearner:
    """
    Learns from resolved trades to adjust scoring and sizing over time.

    Tracks win rates across multiple feature dimensions:
      - minutes_left bucket (0-2, 2-4, 4-8, 8-15, 15+)
      - spread bucket (0-1, 1-2, 2-3, 3-5)
      - price bucket (50-60, 60-70, 70-80, 80-90, 90+)
      - crypto symbol (BTC, ETH, SOL, etc.)
      - hour of day (0-23)
      - net_edge_cents bucket

    Each bin accumulates (wins, losses, total_pnl).
    With enough data, the learner produces score adjustments (+/- points)
    that get applied in score_opportunity().
    """

    def __init__(self):
        self._lock = threading.Lock()
        # bins[dimension][bin_key] = {"wins": int, "losses": int, "pnl": float}
        self.bins: dict[str, dict[str, dict]] = {
            "minutes": {},
            "spread": {},
            "price": {},
            "symbol": {},
            "hour": {},
            "edge": {},
        }
        # Derived score adjustments per dimension:bin_key
        self._adjustments: dict[str, float] = {}
        self._learned_min_score: float | None = None

    # ── Bin key helpers ──

    @staticmethod
    def _minutes_bin(minutes_left: float) -> str:
        if minutes_left <= 2: return "0-2"
        if minutes_left <= 4: return "2-4"
        if minutes_left <= 8: return "4-8"
        if minutes_left <= 15: return "8-15"
        return "15+"

    @staticmethod
    def _spread_bin(spread_cents: float) -> str:
        if spread_cents <= 1: return "0-1"
        if spread_cents <= 2: return "1-2"
        if spread_cents <= 3: return "2-3"
        return "3-5"

    @staticmethod
    def _price_bin(price_cents: int) -> str:
        if price_cents < 60: return "50-60"
        if price_cents < 70: return "60-70"
        if price_cents < 80: return "70-80"
        if price_cents < 90: return "80-90"
        return "90+"

    @staticmethod
    def _edge_bin(net_edge_cents: float) -> str:
        if net_edge_cents < 1.0: return "0-1"
        if net_edge_cents < 2.0: return "1-2"
        if net_edge_cents < 3.0: return "2-3"
        return "3+"

    # ── Record outcome ──

    def record(self, trade: dict, outcome: str, pnl: float):
        """Called when a trade resolves. Updates all feature bins."""
        won = outcome == "win"
        ticker = trade.get("ticker", "")
        symbol = parse_crypto_symbol(ticker) or "other"
        minutes_left = float(trade.get("minutes_left") or 5)
        spread_cents = float(trade.get("spread_cents") or 2)
        price_cents = int(trade.get("price_cents") or 70)
        net_edge = float(trade.get("net_edge_cents") or 1.0)

        # Get current hour (UTC)
        try:
            hour = int(datetime.now(timezone.utc).strftime("%H"))
        except Exception:
            hour = 12

        updates = {
            "minutes": self._minutes_bin(minutes_left),
            "spread": self._spread_bin(spread_cents),
            "price": self._price_bin(price_cents),
            "symbol": symbol.upper(),
            "hour": str(hour),
            "edge": self._edge_bin(net_edge),
        }

        with self._lock:
            for dim, key in updates.items():
                if key not in self.bins[dim]:
                    self.bins[dim][key] = {"wins": 0, "losses": 0, "pnl": 0.0}
                b = self.bins[dim][key]
                if won:
                    b["wins"] += 1
                else:
                    b["losses"] += 1
                b["pnl"] += pnl

        self._recompute_adjustments()

    # ── Compute adjustments ──

    def _recompute_adjustments(self):
        """Recompute score adjustments from accumulated bin data."""
        adjustments = {}
        with self._lock:
            for dim, bins in self.bins.items():
                for key, b in bins.items():
                    total = b["wins"] + b["losses"]
                    if total < LEARNER_MIN_SAMPLES:
                        continue
                    win_rate = b["wins"] / total
                    avg_pnl = b["pnl"] / total

                    # Score adjustment: scale from -10 to +10 based on win rate
                    # Neutral at 50% win rate, bonus above, penalty below
                    adjustment = (win_rate - 0.50) * 20.0  # maps 0-1 → -10..+10

                    # Also factor in average PnL direction
                    if avg_pnl < 0:
                        adjustment = min(adjustment, -2.0)  # losing money = at least -2
                    elif avg_pnl > 0.10:
                        adjustment = max(adjustment, 2.0)  # making money = at least +2

                    adjustments[f"{dim}:{key}"] = round(adjustment, 1)

        # Compute learned minimum score from overall losing bins
        total_trades = 0
        total_losses_pnl = 0.0
        with self._lock:
            for dim, bins in self.bins.items():
                if dim != "price":  # use price dimension as proxy
                    continue
                for key, b in bins.items():
                    total_trades += b["wins"] + b["losses"]
                    if b["pnl"] < 0:
                        total_losses_pnl += abs(b["pnl"])

        with self._lock:
            self._adjustments = adjustments
            # If we're losing overall after enough samples, raise the bar
            if total_trades >= LEARNER_MIN_SAMPLES * 2:
                # Use the minutes dimension total for overall assessment
                min_dim = self.bins.get("minutes", {})
                total_pnl = sum(b["pnl"] for b in min_dim.values())
                total_n = sum(b["wins"] + b["losses"] for b in min_dim.values())
                if total_n >= LEARNER_MIN_SAMPLES and total_pnl < 0:
                    # We're net negative — raise min score by up to 10
                    loss_severity = min(1.0, abs(total_pnl) / max(1.0, total_n * 0.05))
                    self._learned_min_score = MIN_SCORE + loss_severity * 10.0

    # ── Query interface ──

    def get_score_adjustment(self, opp: dict) -> float:
        """Return a score adjustment (-10 to +10 per dimension) for an opportunity."""
        ticker = opp.get("ticker", "")
        symbol = parse_crypto_symbol(ticker) or "other"
        minutes_left = float(opp.get("minutes_left") or 5)
        spread_cents = float(opp.get("spread_cents") or 2)
        price_cents = int(opp.get("price_cents") or 70)
        net_edge = float(opp.get("net_edge_cents") or 1.0)
        hour = int(datetime.now(timezone.utc).strftime("%H"))

        keys = {
            "minutes": self._minutes_bin(minutes_left),
            "spread": self._spread_bin(spread_cents),
            "price": self._price_bin(price_cents),
            "symbol": symbol.upper(),
            "hour": str(hour),
            "edge": self._edge_bin(net_edge),
        }

        total_adj = 0.0
        with self._lock:
            for dim, key in keys.items():
                adj = self._adjustments.get(f"{dim}:{key}", 0.0)
                total_adj += adj

        # Cap total adjustment to avoid extreme swings
        return max(-20.0, min(20.0, total_adj))

    def get_learned_min_score(self) -> float:
        """Return learned min score, or default MIN_SCORE if not enough data."""
        with self._lock:
            return self._learned_min_score if self._learned_min_score is not None else float(MIN_SCORE)

    def get_kelly_multiplier(self, opp: dict) -> float:
        """Return a learned Kelly multiplier (0.5 to 1.5) based on feature performance."""
        ticker = opp.get("ticker", "")
        symbol = parse_crypto_symbol(ticker) or "other"
        minutes_left = float(opp.get("minutes_left") or 5)

        with self._lock:
            # Check symbol performance
            sym_bin = self.bins.get("symbol", {}).get(symbol.upper(), {})
            sym_total = sym_bin.get("wins", 0) + sym_bin.get("losses", 0)

            # Check timing performance
            min_key = self._minutes_bin(minutes_left)
            min_bin = self.bins.get("minutes", {}).get(min_key, {})
            min_total = min_bin.get("wins", 0) + min_bin.get("losses", 0)

        multiplier = 1.0

        # Adjust based on symbol track record
        if sym_total >= LEARNER_MIN_SAMPLES:
            sym_wr = sym_bin["wins"] / sym_total
            sym_pnl = sym_bin["pnl"] / sym_total
            if sym_wr > 0.60 and sym_pnl > 0:
                multiplier *= 1.0 + min(0.25, (sym_wr - 0.60) * 2.5)  # up to 1.25x
            elif sym_wr < 0.40 or sym_pnl < -0.05:
                multiplier *= max(0.5, 1.0 - (0.50 - sym_wr) * 2.0)  # down to 0.5x

        # Adjust based on timing track record
        if min_total >= LEARNER_MIN_SAMPLES:
            min_wr = min_bin["wins"] / min_total
            if min_wr > 0.60:
                multiplier *= 1.0 + min(0.15, (min_wr - 0.60) * 1.5)
            elif min_wr < 0.40:
                multiplier *= max(0.6, 1.0 - (0.50 - min_wr) * 1.5)

        return max(0.5, min(1.5, multiplier))

    # ── Persistence ──

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "bins": {dim: dict(bins) for dim, bins in self.bins.items()},
                "adjustments": dict(self._adjustments),
                "learned_min_score": self._learned_min_score,
            }

    def load_from_dict(self, data: dict):
        with self._lock:
            if "bins" in data:
                for dim in self.bins:
                    self.bins[dim] = data["bins"].get(dim, {})
            self._adjustments = data.get("adjustments", {})
            self._learned_min_score = data.get("learned_min_score")

    def get_stats_summary(self) -> dict:
        """Return a summary for the dashboard."""
        with self._lock:
            total_samples = sum(
                b["wins"] + b["losses"]
                for bins in self.bins.values() for b in bins.values()
            ) // max(1, len(self.bins))  # average across dims to avoid double-counting
            active_adjustments = {k: v for k, v in self._adjustments.items() if abs(v) >= 1.0}
            return {
                "total_learned_trades": total_samples,
                "active_adjustments": active_adjustments,
                "learned_min_score": self._learned_min_score,
                "bins_summary": {
                    dim: {
                        k: {"wr": round(b["wins"] / max(1, b["wins"] + b["losses"]) * 100, 1),
                            "n": b["wins"] + b["losses"],
                            "pnl": round(b["pnl"], 2)}
                        for k, b in bins.items()
                        if b["wins"] + b["losses"] >= 3
                    }
                    for dim, bins in self.bins.items()
                },
            }

    def reset(self):
        with self._lock:
            for dim in self.bins:
                self.bins[dim] = {}
            self._adjustments = {}
            self._learned_min_score = None


adaptive_learner = AdaptiveLearner()


# ── Log Capture ──────────────────────────────────────────────────────────────

class LogCapture(logging.Handler):
    """Captures log lines into a list for the dashboard."""
    def __init__(self, max_lines=200):
        super().__init__()
        self.lines: list[dict] = []
        self.max_lines = max_lines
        self._lock = threading.Lock()

    def emit(self, record):
        entry = {
            "time": self.format(record),
            "level": record.levelname,
            "message": record.getMessage(),
            "timestamp": record.created,
        }
        with self._lock:
            self.lines.append(entry)
            if len(self.lines) > self.max_lines:
                self.lines = self.lines[-self.max_lines:]

    def get_lines(self) -> list[dict]:
        with self._lock:
            return list(self.lines)

    def clear(self):
        with self._lock:
            self.lines.clear()


# ── History Tracker ─────────────────────────────────────────────────────

class HistoryTracker:
    """In-memory time-series data store for dashboard analytics."""

    def __init__(self, max_snapshots=2000):
        self.max_snapshots = max_snapshots
        self._lock = threading.Lock()
        self.balance_history: list[dict] = []
        self.trade_outcomes: list[dict] = []
        self.cycle_stats: list[dict] = []
        self.cycle_count = 0
        self.analytics: dict = self._empty_analytics()

    def _empty_analytics(self) -> dict:
        return {
            "total_profit_dollars": 0.0,
            "total_loss_dollars": 0.0,
            "net_pnl_dollars": 0.0,
            "largest_win_dollars": 0.0,
            "largest_loss_dollars": 0.0,
            "avg_win_dollars": 0.0,
            "avg_loss_dollars": 0.0,
            "profit_factor": 0.0,
            "roi_pct": 0.0,
            "max_drawdown_cents": 0,
            "max_drawdown_pct": 0.0,
            "total_wins": 0,
            "total_losses": 0,
            "win_rate_pct": 0.0,
            "expectancy_dollars": 0.0,
            "avg_trade_size_dollars": 0.0,
            "total_fees_estimated": 0.0,
            "total_fees_reported": 0.0,
            "total_capital_deployed": 0.0,
            "bucket_calibration": [],
        }

    def record_cycle_snapshot(self, balance_cents: int, pnl_cents: int,
                               starting_balance_cents: int,
                               opportunities_count: int, trades_placed: int,
                               total_est_fees: float, total_rep_fees: float):
        now = datetime.now(timezone.utc)
        with self._lock:
            self.cycle_count += 1
            self.balance_history.append({
                "ts": now.isoformat(),
                "epoch": now.timestamp(),
                "balance_cents": balance_cents,
                "pnl_cents": pnl_cents,
            })
            if len(self.balance_history) > self.max_snapshots:
                self.balance_history = self.balance_history[-self.max_snapshots:]
            self.cycle_stats.append({
                "ts": now.isoformat(),
                "opportunities_found": opportunities_count,
                "trades_placed": trades_placed,
                "cycle_number": self.cycle_count,
            })
            if len(self.cycle_stats) > self.max_snapshots:
                self.cycle_stats = self.cycle_stats[-self.max_snapshots:]
            self._recompute_analytics(starting_balance_cents, total_est_fees, total_rep_fees)

    def record_trade_outcome(self, order_id: str, ticker: str, side: str,
                              count: int, price_cents: int, cost_dollars: float,
                              outcome: str, pnl_dollars: float,
                              fee_dollars: float, score: int, title: str = ""):
        now = datetime.now(timezone.utc)
        with self._lock:
            for existing in self.trade_outcomes:
                if existing["order_id"] == order_id:
                    existing["outcome"] = outcome
                    existing["pnl_dollars"] = pnl_dollars
                    existing["fee_dollars"] = fee_dollars
                    existing["ts"] = now.isoformat()
                    if title:
                        existing["title"] = title
                    return
            self.trade_outcomes.append({
                "ts": now.isoformat(),
                "order_id": order_id,
                "ticker": ticker,
                "title": title,
                "side": side,
                "count": count,
                "price_cents": price_cents,
                "cost_dollars": cost_dollars,
                "outcome": outcome,
                "pnl_dollars": pnl_dollars,
                "fee_dollars": fee_dollars,
                "score": score,
            })

    def _recompute_analytics(self, starting_balance_cents: int,
                              total_est_fees: float, total_rep_fees: float):
        a = self._empty_analytics()
        a["total_fees_estimated"] = total_est_fees
        a["total_fees_reported"] = total_rep_fees

        wins = [t for t in self.trade_outcomes if t["outcome"] == "win"]
        losses = [t for t in self.trade_outcomes if t["outcome"] == "loss"]
        all_resolved = wins + losses

        a["total_wins"] = len(wins)
        a["total_losses"] = len(losses)

        if wins:
            win_pnls = [t["pnl_dollars"] for t in wins]
            a["total_profit_dollars"] = sum(win_pnls)
            a["largest_win_dollars"] = max(win_pnls)
            a["avg_win_dollars"] = a["total_profit_dollars"] / len(wins)

        if losses:
            loss_pnls = [abs(t["pnl_dollars"]) for t in losses]
            a["total_loss_dollars"] = sum(loss_pnls)
            a["largest_loss_dollars"] = max(loss_pnls)
            a["avg_loss_dollars"] = a["total_loss_dollars"] / len(losses)

        a["net_pnl_dollars"] = a["total_profit_dollars"] - a["total_loss_dollars"]

        if a["total_loss_dollars"] > 0:
            a["profit_factor"] = round(a["total_profit_dollars"] / a["total_loss_dollars"], 2)

        total_resolved = a["total_wins"] + a["total_losses"]
        if total_resolved > 0:
            a["win_rate_pct"] = round((a["total_wins"] / total_resolved) * 100, 1)
            a["expectancy_dollars"] = round(a["net_pnl_dollars"] / total_resolved, 4)

        if starting_balance_cents > 0:
            a["roi_pct"] = round((a["net_pnl_dollars"] / (starting_balance_cents / 100)) * 100, 2)

        if all_resolved:
            a["total_capital_deployed"] = sum(t["cost_dollars"] for t in all_resolved)
            a["avg_trade_size_dollars"] = round(a["total_capital_deployed"] / len(all_resolved), 2)

        if self.balance_history:
            peak = self.balance_history[0]["balance_cents"]
            max_dd = 0
            for snap in self.balance_history:
                if snap["balance_cents"] > peak:
                    peak = snap["balance_cents"]
                dd = peak - snap["balance_cents"]
                if dd > max_dd:
                    max_dd = dd
            a["max_drawdown_cents"] = max_dd
            if peak > 0:
                a["max_drawdown_pct"] = round((max_dd / peak) * 100, 2)

        _lookup, bucket_table = build_calibration_lookup(self.trade_outcomes)
        a["bucket_calibration"] = bucket_table[:30]

        self.analytics = a

    def get_history_payload(self) -> dict:
        with self._lock:
            return {
                "balance_history": list(self.balance_history),
                "trade_outcomes": list(self.trade_outcomes),
                "cycle_stats": list(self.cycle_stats),
            }

    def get_analytics_payload(self) -> dict:
        with self._lock:
            return dict(self.analytics)


# ── Persistent Database ──────────────────────────────────────────────────────

DB_PATH = os.getenv("KALSHI_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kalshi_bot.db"))


class Database:
    """SQLite persistence layer — survives restarts."""

    def __init__(self, path: str = DB_PATH):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._create_tables()
        log.info(f"Database opened: {path}")

    def _create_tables(self):
        with self._lock:
            c = self.conn
            c.execute("""CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS trades (
                order_id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                ticker TEXT NOT NULL,
                title TEXT,
                side TEXT NOT NULL,
                count INTEGER NOT NULL,
                price_cents INTEGER NOT NULL,
                quoted_price_cents INTEGER,
                cost_dollars REAL NOT NULL,
                potential_profit_dollars REAL,
                estimated_fee REAL,
                reported_fee REAL,
                potential_profit_net REAL,
                fee_mode TEXT,
                score INTEGER,
                net_edge_cents REAL,
                status TEXT,
                outcome TEXT,
                pnl_dollars REAL,
                outcome_recorded INTEGER DEFAULT 0
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS balance_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                epoch REAL NOT NULL,
                balance_cents INTEGER NOT NULL,
                pnl_cents INTEGER NOT NULL
            )""")
            c.commit()

    # ── bot_state key/value store ──

    def get_state(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self.conn.execute("SELECT value FROM bot_state WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: str):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
                (key, value),
            )
            self.conn.commit()

    def get_state_int(self, key: str, default: int = 0) -> int:
        v = self.get_state(key, "")
        try:
            return int(v)
        except (ValueError, TypeError):
            return default

    def get_state_float(self, key: str, default: float = 0.0) -> float:
        v = self.get_state(key, "")
        try:
            return float(v)
        except (ValueError, TypeError):
            return default

    # ── trades ──

    def save_trade(self, trade: dict):
        order_id = trade.get("order_id")
        if not order_id:
            return
        with self._lock:
            self.conn.execute("""
                INSERT OR REPLACE INTO trades
                (order_id, ts, ticker, title, side, count, price_cents,
                 quoted_price_cents, cost_dollars, potential_profit_dollars,
                 estimated_fee, reported_fee, potential_profit_net, fee_mode,
                 score, net_edge_cents, status, outcome, pnl_dollars, outcome_recorded)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                order_id,
                trade.get("time", datetime.now(timezone.utc).isoformat()),
                trade.get("ticker", ""),
                trade.get("title", ""),
                trade.get("side", ""),
                trade.get("count", 0),
                trade.get("price_cents", 0),
                trade.get("quoted_price_cents", 0),
                trade.get("cost", 0.0),
                trade.get("potential_profit", 0.0),
                trade.get("estimated_fee", 0.0),
                trade.get("reported_fee", 0.0),
                trade.get("potential_profit_net", 0.0),
                trade.get("fee_mode", ""),
                trade.get("score", 0),
                trade.get("net_edge_cents", 0.0),
                trade.get("status", "unknown"),
                trade.get("outcome"),
                trade.get("pnl_dollars"),
                1 if trade.get("_outcome_recorded") else 0,
            ))
            self.conn.commit()

    def update_trade_status(self, order_id: str, status: str, reported_fee: float,
                            potential_profit_net: float, outcome: str | None = None,
                            pnl_dollars: float | None = None, outcome_recorded: bool = False):
        with self._lock:
            self.conn.execute("""
                UPDATE trades SET status=?, reported_fee=?, potential_profit_net=?,
                outcome=?, pnl_dollars=?, outcome_recorded=?
                WHERE order_id=?
            """, (status, reported_fee, potential_profit_net,
                  outcome, pnl_dollars, 1 if outcome_recorded else 0, order_id))
            self.conn.commit()

    def load_trades(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM trades ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        trades = []
        for r in rows:
            t = dict(r)
            t["cost"] = t.pop("cost_dollars", 0.0)
            t["potential_profit"] = t.pop("potential_profit_dollars", 0.0)
            t["_outcome_recorded"] = bool(t.pop("outcome_recorded", 0))
            trades.append(t)
        return trades

    def load_already_bet(self, max_age_hours: int = 2) -> set[str]:
        """Load tickers we've already bet on. Only include recent trades
        to avoid old expired markets blocking new opportunities."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT ticker FROM trades WHERE status NOT IN "
                "('cancelled','canceled','expired','rejected','not_found') "
                "AND ts > datetime('now', ?)",
                (f"-{max_age_hours} hours",),
            ).fetchall()
        return {r["ticker"] for r in rows}

    # ── balance history ──

    def save_balance_snapshot(self, ts: str, epoch: float, balance_cents: int, pnl_cents: int):
        with self._lock:
            self.conn.execute(
                "INSERT INTO balance_history (ts, epoch, balance_cents, pnl_cents) VALUES (?,?,?,?)",
                (ts, epoch, balance_cents, pnl_cents),
            )
            # Keep last 2000 rows
            self.conn.execute("""
                DELETE FROM balance_history WHERE id NOT IN (
                    SELECT id FROM balance_history ORDER BY id DESC LIMIT 2000
                )
            """)
            self.conn.commit()

    def load_balance_history(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts, epoch, balance_cents, pnl_cents FROM balance_history ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ── trade outcomes for analytics ──

    def load_trade_outcomes(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT order_id, ts, ticker, title, side, count, price_cents, "
                "cost_dollars, outcome, pnl_dollars, reported_fee as fee_dollars, score "
                "FROM trades WHERE outcome IS NOT NULL"
            ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d["cost_dollars"] = d.pop("cost_dollars", 0.0)
            results.append(d)
        return results

    def reset_all(self):
        """Wipe all persisted state: trades, balance history, bot_state counters."""
        with self._lock:
            self.conn.execute("DELETE FROM trades")
            self.conn.execute("DELETE FROM balance_history")
            self.conn.execute("DELETE FROM bot_state")
            self.conn.commit()
        log.info("Database fully reset — all trades, history, and state cleared.")


# ── API Client ───────────────────────────────────────────────────────────────

class KalshiClient:
    def __init__(self, api_key: str, private_key_path: str, base_url: str):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        with open(private_key_path, "rb") as f:
            self.private_key = serialization.load_pem_private_key(f.read(), password=None)

    def _sign(self, method: str, path: str) -> tuple[str, str]:
        timestamp = str(int(time.time() * 1000))
        message = f"{timestamp}{method.upper()}{path}".encode()
        signature = self.private_key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
            hashes.SHA256(),
        )
        return timestamp, base64.b64encode(signature).decode()

    def _request(self, method: str, path: str, params=None, json_body=None):
        url = f"{self.base_url}{path}"
        full_path = "/trade-api/v2" + path
        timestamp, signature = self._sign(method.upper(), full_path)
        headers = {
            "KALSHI-ACCESS-KEY": self.api_key,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": signature,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        resp = self.session.request(method, url, headers=headers, params=params, json=json_body, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_balance(self) -> int:
        return self._request("GET", "/portfolio/balance")["balance"]

    def get_markets(self, cursor=None, limit=MARKET_PAGE_LIMIT, max_close_ts=None) -> dict:
        params = {"status": "open", "limit": limit}
        if cursor: params["cursor"] = cursor
        if max_close_ts: params["max_close_ts"] = max_close_ts
        return self._request("GET", "/markets", params=params)

    def get_markets_closing_soon(self) -> list[dict]:
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(minutes=MAX_CLOSE_MINUTES)
        max_close_ts = int(cutoff.timestamp())
        log.info(f"  Fetching markets closing before {cutoff.strftime('%H:%M:%S UTC')}...")
        markets, cursor, page = [], None, 0
        seen_cursors = set()
        while True:
            page += 1
            data = self.get_markets(cursor=cursor, limit=MARKET_PAGE_LIMIT, max_close_ts=max_close_ts)
            batch = data.get("markets", [])
            markets.extend(batch)
            cursor = data.get("cursor")
            if len(markets) >= MAX_MARKETS_SCAN:
                markets = markets[:MAX_MARKETS_SCAN]
                log.warning(f"  Reached MAX_MARKETS_SCAN={MAX_MARKETS_SCAN}; truncating scan universe.")
                break
            if not cursor or not batch:
                break
            if cursor in seen_cursors:
                log.warning("  Duplicate cursor detected from markets API; stopping pagination early.")
                break
            seen_cursors.add(cursor)
            log.info(f"  Fetching page {page + 1}... ({len(markets)} so far)")
        log.info(
            f"  Found {len(markets)} markets closing within {MAX_CLOSE_MINUTES}min "
            f"(page_limit={MARKET_PAGE_LIMIT}, pages={page})"
        )
        return markets

    def place_order(self, ticker: str, side: str, count: int, price_cents: int, post_only: bool = False) -> dict:
        body = {"ticker": ticker, "side": side, "action": "buy", "count": count,
                "type": "limit", "time_in_force": "good_till_canceled"}
        if side == "yes": body["yes_price"] = price_cents
        else: body["no_price"] = price_cents
        if post_only:
            body["post_only"] = True
        return self._request("POST", "/portfolio/orders", json_body=body)

    def place_sell_order(self, ticker: str, side: str, count: int, price_cents: int) -> dict:
        """Place a sell (exit) order for an existing position."""
        body = {"ticker": ticker, "side": side, "action": "sell", "count": count,
                "type": "limit", "time_in_force": "good_till_canceled"}
        if side == "yes":
            body["yes_price"] = price_cents
        else:
            body["no_price"] = price_cents
        return self._request("POST", "/portfolio/orders", json_body=body)

    def get_market(self, ticker: str) -> dict:
        """Fetch current market data for a single ticker."""
        return self._request("GET", f"/markets/{ticker}")

    def get_events(
        self,
        cursor: str | None = None,
        limit: int = 200,
        status: str | None = None,
        series_ticker: str | None = None,
        with_nested_markets: bool = False,
        min_close_ts: int | None = None,
    ) -> dict:
        params = {"limit": max(1, min(200, limit))}
        if cursor:
            params["cursor"] = cursor
        if status:
            params["status"] = status
        if series_ticker:
            params["series_ticker"] = series_ticker
        if with_nested_markets:
            params["with_nested_markets"] = "true"
        if min_close_ts is not None:
            params["min_close_ts"] = int(min_close_ts)
        return self._request("GET", "/events", params=params)

    def get_recent_settled_events(self, series_ticker: str, limit: int = 20) -> list[dict]:
        """Fetch recent settled events for a series. Useful for 15m crypto result history."""
        data = self.get_events(
            limit=limit,
            status="settled",
            series_ticker=series_ticker,
            with_nested_markets=True,
        )
        return data.get("events", [])

    def get_positions(self) -> list[dict]:
        """Fetch all current portfolio positions."""
        data = self._request("GET", "/portfolio/positions", params={"limit": 200})
        return data.get("market_positions", [])

    def get_order(self, order_id: str) -> dict:
        return self._request("GET", f"/portfolio/orders/{order_id}")


# ── Crypto Price Fetching ────────────────────────────────────────────────────

def _fetch_coingecko_prices() -> dict[str, float] | None:
    """Fetch prices from CoinGecko REST API. Returns None on failure."""
    global _crypto_backoff_until
    now_ts = time.time()
    if now_ts < _crypto_backoff_until:
        return None
    ids = ",".join(CRYPTO_IDS.values())
    url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        prices = {sym: data[cg]["usd"] for sym, cg in CRYPTO_IDS.items() if cg in data and "usd" in data[cg]}
        _crypto_backoff_until = 0.0
        return prices
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 429:
            _crypto_backoff_until = now_ts + max(10, CRYPTO_PRICE_RETRY_BACKOFF_SECONDS)
        log.warning(f"  CoinGecko fetch failed: {e}")
        return None
    except Exception as e:
        log.warning(f"  CoinGecko fetch failed: {e}")
        return None


def get_crypto_prices() -> dict[str, float]:
    """Get crypto prices. Primary: Binance WebSocket (real-time). Fallback: CoinGecko REST."""
    global _crypto_cache_prices, _crypto_cache_fetched_at
    now_ts = time.time()
    cache_age = now_ts - _crypto_cache_fetched_at

    # Try Binance WebSocket first (sub-second freshness)
    if _binance_feed.connected and _binance_feed.last_update_age < 10:
        ws_prices = _binance_feed.get_prices()
        if ws_prices:
            # Merge with any cached prices for symbols Binance doesn't cover
            merged = dict(_crypto_cache_prices) if _crypto_cache_prices else {}
            merged.update(ws_prices)
            _crypto_cache_prices = dict(merged)
            _crypto_cache_fetched_at = now_ts
            crypto_vol_tracker.record(merged)
            source = f"Coinbase WS ({_binance_feed.last_update_age:.1f}s ago)"
            log.info(f"  Crypto prices ({source}): {', '.join(f'{s}=${p:,.2f}' for s, p in merged.items())}")
            return merged

    # Cache still fresh enough
    if _crypto_cache_prices and cache_age <= max(1, CRYPTO_PRICE_CACHE_TTL_SECONDS):
        log.info(f"  Crypto prices (cached {int(cache_age)}s): {', '.join(f'{s}=${p:,.2f}' for s, p in _crypto_cache_prices.items())}")
        return dict(_crypto_cache_prices)

    # Fall back to CoinGecko REST
    cg_prices = _fetch_coingecko_prices()
    if cg_prices:
        _crypto_cache_prices = dict(cg_prices)
        _crypto_cache_fetched_at = now_ts
        crypto_vol_tracker.record(cg_prices)
        log.info(f"  Crypto prices (CoinGecko): {', '.join(f'{s}=${p:,.2f}' for s, p in cg_prices.items())}")
        return cg_prices

    # Last resort: return stale cache
    if _crypto_cache_prices:
        log.warning(f"  Crypto prices (stale {int(cache_age)}s): using cached values")
        return dict(_crypto_cache_prices)
    return {}


def crypto_prices_are_fresh() -> bool:
    """Return True if cached crypto prices are fresh enough to trade on."""
    if not _crypto_cache_prices:
        return False
    age = time.time() - _crypto_cache_fetched_at
    return age <= CRYPTO_PRICE_MAX_AGE_SECONDS


# ── Sports Score Fetching ────────────────────────────────────────────────────

def _parse_clock_to_seconds(clock_str: str) -> float:
    """Convert '3:42' -> 222.0 seconds."""
    try:
        parts = clock_str.strip().split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except (ValueError, IndexError):
        return 0.0


def _estimate_total_seconds_remaining(sport: str, period: int, clock_secs: float) -> float:
    """Estimate total game-time seconds remaining.

    NBA:   4 quarters x 12 min = 2880 sec
    NCAAB: 2 halves   x 20 min = 2400 sec
    """
    if sport == "NBA":
        period_duration = 12 * 60
        regulation_periods = 4
    else:
        period_duration = 20 * 60
        regulation_periods = 2

    if period == 0:
        return period_duration * regulation_periods
    if period <= regulation_periods:
        remaining_periods = regulation_periods - period
        return (remaining_periods * period_duration) + clock_secs
    # Overtime
    return clock_secs


def _parse_espn_event(event: dict, sport: str) -> dict | None:
    """Parse one ESPN event into a normalized game info dict."""
    try:
        status = event.get("status", {})
        state = status.get("type", {}).get("state", "pre")

        competitors = event.get("competitions", [{}])[0].get("competitors", [])
        if len(competitors) < 2:
            return None

        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_team = home.get("team", {})
        away_team = away.get("team", {})

        home_score = int(home.get("score", 0) or 0)
        away_score = int(away.get("score", 0) or 0)

        period = int(status.get("period", 0) or 0)
        clock_str = status.get("displayClock", "0:00")
        clock_secs = _parse_clock_to_seconds(clock_str)
        total_secs_remaining = _estimate_total_seconds_remaining(sport, period, clock_secs)

        return {
            "sport": sport,
            "state": state,
            "home_abbr": home_team.get("abbreviation", "").upper(),
            "away_abbr": away_team.get("abbreviation", "").upper(),
            "home_name": home_team.get("shortDisplayName", home_team.get("name", "")).lower(),
            "away_name": away_team.get("shortDisplayName", away_team.get("name", "")).lower(),
            "home_score": home_score,
            "away_score": away_score,
            "lead": home_score - away_score,
            "period": period,
            "clock_secs": clock_secs,
            "total_secs_remaining": total_secs_remaining,
            "display_clock": clock_str,
        }
    except Exception:
        return None


def get_live_sports_scores() -> dict[str, dict]:
    """Fetch live game data from ESPN for all configured sports."""
    all_games = {}
    for sport, url in ESPN_ENDPOINTS.items():
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            for event in data.get("events", []):
                game = _parse_espn_event(event, sport)
                if game:
                    key = f"{sport}:{game['away_abbr']}:{game['home_abbr']}"
                    all_games[key] = game
        except Exception as e:
            log.warning(f"  Failed to fetch {sport} scores: {e}")

    live_count = sum(1 for g in all_games.values() if g["state"] == "in")
    log.info(f"  Sports scores: {len(all_games)} games ({live_count} live)")
    return all_games


def match_kalshi_title_to_game(title: str, sport_games: dict) -> dict | None:
    """Match a Kalshi market title to a live ESPN game by team name substring matching."""
    if not title or not sport_games:
        return None

    title_lower = title.lower()

    for game in sport_games.values():
        home_name = game.get("home_name", "")
        away_name = game.get("away_name", "")
        home_abbr = game.get("home_abbr", "").lower()
        away_abbr = game.get("away_abbr", "").lower()

        home_tokens = {home_name, home_abbr} - {""}
        away_tokens = {away_name, away_abbr} - {""}

        home_found = any(tok in title_lower for tok in home_tokens if len(tok) >= 3)
        away_found = any(tok in title_lower for tok in away_tokens if len(tok) >= 3)

        if home_found and away_found:
            return game

    return None


def normalize_title(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def derive_event_key(ticker: str, event_ticker: str | None = None) -> str:
    if event_ticker:
        return str(event_ticker)
    if not ticker:
        return ""
    head, sep, _tail = ticker.rpartition("-")
    return head if sep else ticker


def is_score_linked_sports_market(title: str) -> bool:
    """Only allow sports markets that are likely tied to scoreboard state."""
    t = normalize_title(title)
    if not t:
        return False
    if any(k in t for k in SPORTS_NEGATIVE_KEYWORDS):
        return False
    if any(k in t for k in SPORTS_POSITIVE_KEYWORDS):
        return True
    return (" vs " in t) or (" @ " in t) or (" at " in t)


def score_bucket_floor(score: int) -> int:
    bucket_size = max(1, SCORE_BUCKET_SIZE)
    s = max(0, int(score))
    return (s // bucket_size) * bucket_size


def classify_market_archetype(ticker: str, title: str) -> str:
    symbol = parse_crypto_symbol(ticker or "")
    strike_symbol, strike = parse_crypto_strike(ticker or "")
    if symbol is not None:
        if strike_symbol is not None and strike is not None:
            return "crypto_strike"
        return "crypto"

    t_upper = (ticker or "").upper()
    sports_hint = any(tag in t_upper for tag in ("NBA", "NCAAB", "NFL", "NHL", "MLB", "SOCCER", "UFC", "GOLF"))
    if sports_hint:
        return "sports_score" if is_score_linked_sports_market(title or "") else "sports_prop"

    return "general"


def build_calibration_lookup(trade_outcomes: list[dict]) -> tuple[dict[str, dict], list[dict]]:
    """Aggregate resolved outcomes into archetype+score buckets using sequential
    log-space Bayesian updating for numerically stable probability estimation.

    Instead of simple averaging, we maintain a log-posterior for each bucket:
        log P(H|D) = log P(H) + Σ log P(D_k|H)
    where each trade outcome is a Bernoulli observation that incrementally
    updates our belief about the true win probability for this bucket.
    """
    buckets: dict[tuple[str, int], dict] = {}
    for t in trade_outcomes:
        outcome = str(t.get("outcome") or "").lower()
        if outcome not in {"win", "loss"}:
            continue
        count = int(t.get("count") or 0)
        if count <= 0:
            continue
        score = int(t.get("score") or 0)
        ticker = t.get("ticker", "")
        title = t.get("title", "")
        archetype = classify_market_archetype(ticker, title)
        bucket = score_bucket_floor(score)
        key = (archetype, bucket)
        row = buckets.setdefault(key, {
            "archetype": archetype,
            "score_bucket": bucket,
            "wins": 0,
            "losses": 0,
            "sum_pnl_dollars": 0.0,
            "sum_pnl_per_contract_cents": 0.0,
            "sum_score": 0.0,
            # Beta distribution posterior parameters (conjugate prior for Bernoulli)
            # Prior: Beta(2, 2) — mildly informative, centered at 0.5
            "alpha": 2.0,
            "beta_param": 2.0,
            # Sequential log-posterior accumulator (for log-space numerical stability)
            "log_likelihood_sum": 0.0,
        })
        is_win = outcome == "win"
        if is_win:
            row["wins"] += 1
        else:
            row["losses"] += 1
        pnl_dollars = float(t.get("pnl_dollars") or 0.0)
        row["sum_pnl_dollars"] += pnl_dollars
        row["sum_pnl_per_contract_cents"] += (pnl_dollars * 100.0) / max(1, count)
        row["sum_score"] += score

        # Sequential Bayesian update: Beta-Bernoulli conjugate update
        # P(win_rate | data) = Beta(alpha + wins, beta + losses)
        if is_win:
            row["alpha"] += 1.0
        else:
            row["beta_param"] += 1.0

        # Log-space likelihood accumulation for numerical stability:
        # log P(D_k | H) where H is our current MAP estimate
        current_map = row["alpha"] / (row["alpha"] + row["beta_param"])
        if is_win:
            row["log_likelihood_sum"] += math.log(max(1e-10, current_map))
        else:
            row["log_likelihood_sum"] += math.log(max(1e-10, 1.0 - current_map))

    lookup: dict[str, dict] = {}
    table: list[dict] = []
    for row in buckets.values():
        resolved = row["wins"] + row["losses"]
        if resolved <= 0:
            continue
        avg_pnl_per_contract_cents = row["sum_pnl_per_contract_cents"] / resolved
        # Bayesian posterior mean: E[p] = alpha / (alpha + beta)
        posterior_mean = row["alpha"] / (row["alpha"] + row["beta_param"])
        # Posterior variance: Var[p] = alpha*beta / ((alpha+beta)^2 * (alpha+beta+1))
        ab_sum = row["alpha"] + row["beta_param"]
        posterior_variance = (row["alpha"] * row["beta_param"]) / (ab_sum * ab_sum * (ab_sum + 1.0))
        win_rate = row["wins"] / resolved
        avg_score = row["sum_score"] / resolved
        bucket_key = f"{row['archetype']}:{row['score_bucket']}"
        item = {
            "bucket_key": bucket_key,
            "archetype": row["archetype"],
            "score_bucket": row["score_bucket"],
            "resolved_trades": resolved,
            "wins": row["wins"],
            "losses": row["losses"],
            "win_rate_pct": round(win_rate * 100.0, 1),
            "avg_score": round(avg_score, 1),
            "avg_pnl_per_contract_cents": round(avg_pnl_per_contract_cents, 3),
            "total_pnl_dollars": round(row["sum_pnl_dollars"], 2),
            "avg_trade_pnl_dollars": round(row["sum_pnl_dollars"] / resolved, 4),
            # New Bayesian fields
            "posterior_mean": round(posterior_mean, 4),
            "posterior_variance": round(posterior_variance, 6),
            "posterior_std": round(math.sqrt(posterior_variance), 4),
            "alpha": round(row["alpha"], 1),
            "beta_param": round(row["beta_param"], 1),
            "log_likelihood_sum": round(row["log_likelihood_sum"], 4),
        }
        table.append(item)
        lookup[bucket_key] = item

    table.sort(key=lambda x: (x["resolved_trades"], x["avg_pnl_per_contract_cents"]), reverse=True)
    return lookup, table


def build_crypto_regime_lookup(trade_outcomes: list[dict]) -> dict[str, dict]:
    """Aggregate resolved crypto outcomes by symbol+side so losing regimes can be vetoed."""
    buckets: dict[str, dict] = {}
    for t in trade_outcomes:
        outcome = str(t.get("outcome") or "").lower()
        if outcome not in {"win", "loss"}:
            continue
        ticker = t.get("ticker", "")
        symbol = parse_crypto_symbol(ticker)
        if not symbol:
            continue
        side = str(t.get("side") or "").lower()
        if side not in {"yes", "no"}:
            continue
        count = int(t.get("count") or 0)
        if count <= 0:
            continue
        key = f"{symbol.upper()}:{side}"
        row = buckets.setdefault(key, {
            "symbol": symbol.upper(),
            "side": side,
            "resolved_trades": 0,
            "wins": 0,
            "losses": 0,
            "sum_pnl_dollars": 0.0,
            "sum_pnl_per_contract_cents": 0.0,
        })
        row["resolved_trades"] += 1
        if outcome == "win":
            row["wins"] += 1
        else:
            row["losses"] += 1
        pnl_dollars = float(t.get("pnl_dollars") or 0.0)
        row["sum_pnl_dollars"] += pnl_dollars
        row["sum_pnl_per_contract_cents"] += (pnl_dollars * 100.0) / max(1, count)

    lookup: dict[str, dict] = {}
    for key, row in buckets.items():
        resolved = row["resolved_trades"]
        avg_pnl_per_contract_cents = row["sum_pnl_per_contract_cents"] / max(1, resolved)
        win_rate = row["wins"] / max(1, resolved)
        lookup[key] = {
            "symbol": row["symbol"],
            "side": row["side"],
            "resolved_trades": resolved,
            "wins": row["wins"],
            "losses": row["losses"],
            "win_rate_pct": round(win_rate * 100.0, 1),
            "avg_pnl_per_contract_cents": round(avg_pnl_per_contract_cents, 3),
            "total_pnl_dollars": round(row["sum_pnl_dollars"], 2),
        }
    return lookup


def compute_sports_bonus(game: dict, side: str, market_title: str) -> tuple[int, str | None]:
    """Compute a sports live-state bonus (0-20 points) analogous to crypto_bonus.

    Uses lead safety index: lead_points / sqrt(minutes_remaining).
    Only fires for in-progress games.
    """
    if not game or game.get("state") != "in":
        return 0, None

    title_lower = (market_title or "").lower()
    home_name = game.get("home_name", "")
    away_name = game.get("away_name", "")
    home_abbr = game.get("home_abbr", "").lower()
    away_abbr = game.get("away_abbr", "").lower()

    # Find which team is mentioned first in title to determine bet direction
    home_pos = min(
        (title_lower.find(tok) for tok in [home_name, home_abbr]
         if tok and len(tok) >= 3 and tok in title_lower),
        default=9999,
    )
    away_pos = min(
        (title_lower.find(tok) for tok in [away_name, away_abbr]
         if tok and len(tok) >= 3 and tok in title_lower),
        default=9999,
    )
    home_mentioned_first = home_pos < away_pos

    # Determine if the team we're betting on is leading
    lead = game.get("lead", 0)  # positive = home leading
    if side == "yes":
        our_lead = lead if home_mentioned_first else -lead
    else:
        our_lead = -lead if home_mentioned_first else lead

    total_secs = game.get("total_secs_remaining", 0)
    sport = game.get("sport", "NBA")
    period_label = f"Q{game['period']}" if sport == "NBA" else f"H{game['period']}"

    if our_lead <= 0:
        info = (f"{sport} {game['away_abbr']}@{game['home_abbr']} "
                f"{game['away_score']}-{game['home_score']} "
                f"{period_label} {game['display_clock']} [trailing]")
        return 0, info

    # Lead safety index: lead / sqrt(minutes_remaining)
    minutes_remaining = max(0.1, total_secs / 60.0)
    safety_index = our_lead / (minutes_remaining ** 0.5)

    if safety_index >= 7.0:
        bonus = 20
    elif safety_index >= 4.0:
        bonus = 15
    elif safety_index >= 2.5:
        bonus = 10
    elif safety_index >= 1.5:
        bonus = 5
    else:
        bonus = 0

    info = (f"{sport} {game['away_abbr']}@{game['home_abbr']} "
            f"{game['away_score']}-{game['home_score']} "
            f"{period_label} {game['display_clock']} "
            f"(+{our_lead} lead, {minutes_remaining:.1f}min left, safety={safety_index:.2f})")
    return bonus, info


def is_basketball_second_half_or_later(game: dict) -> bool:
    """Hard gate: only allow NBA from Q3+ and NCAAB from H2+."""
    if not game:
        return False
    sport = game.get("sport")
    period = int(game.get("period", 0) or 0)
    if sport == "NBA":
        return period >= MIN_NBA_PERIOD_TO_BET
    if sport == "NCAAB":
        return period >= MIN_NCAAB_PERIOD_TO_BET
    return True


def parse_crypto_strike(ticker: str) -> tuple[str | None, float | None]:
    match = CRYPTO_STRIKE_TICKER_RE.match(ticker or "")
    if not match:
        return None, None
    symbol = match.group(1)
    if len(symbol) >= 2 and symbol[0] == symbol[1]:
        symbol = symbol[1:]
    if symbol not in CRYPTO_IDS:
        return None, None
    try:
        strike = float(match.group(2))
    except ValueError:
        return None, None
    return symbol, strike


def parse_crypto_symbol(ticker: str) -> str | None:
    match = CRYPTO_SYMBOL_TICKER_RE.match(ticker or "")
    if not match:
        return None
    symbol = match.group(1)
    if len(symbol) >= 2 and symbol[0] == symbol[1]:
        symbol = symbol[1:]
    return symbol if symbol in CRYPTO_IDS else None


def is_crypto_15m_ticker(ticker: str) -> bool:
    return "15M" in (ticker or "").upper()


def _parse_market_timestamp(value) -> datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _format_market_time_label(value) -> str:
    dt = _parse_market_timestamp(value)
    if not dt:
        return "-"
    return dt.astimezone().strftime("%b %-d, %-I:%M %p")


def extract_settled_direction(payload: dict) -> str | None:
    """Best-effort mapping of Kalshi settled payloads into up/down for crypto 15m events."""
    candidates = []
    for key in ("result", "settled_result", "outcome"):
        if payload.get(key) is not None:
            candidates.append(str(payload.get(key)).strip().lower())

    markets = payload.get("markets") or payload.get("nested_markets") or payload.get("event_markets") or []
    for market in markets:
        for key in ("result", "settled_result", "outcome"):
            if market.get(key) is not None:
                candidates.append(str(market.get(key)).strip().lower())

    for value in candidates:
        if value in {"yes", "all_yes", "resolved_yes", "settled_yes", "true", "1"}:
            return "up"
        if value in {"no", "all_no", "resolved_no", "settled_no", "false", "0"}:
            return "down"
    return None


def is_crypto_15m_ticker(ticker: str) -> bool:
    return "15M" in (ticker or "").upper()


# ── Helpers ──────────────────────────────────────────────────────────────────

def _parse_price(val) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (ValueError, TypeError):
        return None
    if f <= 0:
        return None
    # Kalshi payloads can mix 0-1 dollar odds and 0-100 cent odds across fields.
    # Normalize any cent-like value so 77 -> 0.77.
    if f > 1.0:
        if f <= 100.0:
            f = f / 100.0
        else:
            return None
    return f

def _cents_to_float(val) -> float | None:
    if val is None: return None
    try: return int(val) / 100.0 if int(val) > 0 else None
    except (ValueError, TypeError): return None


def estimate_fee_dollars(count: int, price_cents: int, fee_rate: float) -> float:
    """Estimate Kalshi fee using the published C * P * (1-P) rate model."""
    if count <= 0 or price_cents <= 0:
        return 0.0
    p = max(0.0, min(1.0, price_cents / 100.0))
    raw_fee = fee_rate * count * p * (1 - p)
    # Kalshi rounds up to the nearest cent.
    return math.ceil(raw_fee * 100) / 100


def estimate_fee_per_contract_cents(price_cents: int, fee_rate: float) -> float:
    if price_cents <= 0:
        return 0.0
    p = max(0.0, min(1.0, price_cents / 100.0))
    return 100.0 * fee_rate * p * (1 - p)


# ── LMSR Pricing Model ──────────────────────────────────────────────────────
# Logarithmic Market Scoring Rule utilities for staleness detection and
# price-impact estimation. See: Hanson (2003), LMSR cost function.
#
#   C(q) = b * ln( Σ e^(qi/b) )         — cost function for n outcomes
#   p_i(q) = e^(qi/b) / Σ e^(qj/b)     — price function (softmax)
#   Cost of trade = C(q_new) - C(q_old) — actual cost including price impact

# Default liquidity parameter estimate for Kalshi binary markets.
# Larger b = deeper book, tighter spreads, harder to move price.
LMSR_DEFAULT_B = float(os.getenv("LMSR_DEFAULT_B", "100000"))
# Staleness score thresholds
LMSR_STALENESS_HIGH_MINUTES = float(os.getenv("LMSR_STALENESS_HIGH_MINUTES", "3.0"))
LMSR_STALENESS_MED_MINUTES = float(os.getenv("LMSR_STALENESS_MED_MINUTES", "1.0"))


def lmsr_cost(q_yes: float, q_no: float, b: float = LMSR_DEFAULT_B) -> float:
    """LMSR cost function for a binary market: C(q) = b * ln(e^(q_yes/b) + e^(q_no/b)).

    Uses log-sum-exp trick for numerical stability.
    """
    x_yes = q_yes / b
    x_no = q_no / b
    x_max = max(x_yes, x_no)
    return b * (x_max + math.log(math.exp(x_yes - x_max) + math.exp(x_no - x_max)))


def lmsr_price(q_yes: float, q_no: float, b: float = LMSR_DEFAULT_B) -> float:
    """LMSR instantaneous yes-price (softmax): p_yes = e^(q_yes/b) / (e^(q_yes/b) + e^(q_no/b))."""
    diff = (q_yes - q_no) / b
    # Sigmoid for numerical stability
    if diff > 500:
        return 1.0
    if diff < -500:
        return 0.0
    return 1.0 / (1.0 + math.exp(-diff))


def lmsr_trade_cost(q_yes: float, q_no: float, delta_yes: float, delta_no: float,
                    b: float = LMSR_DEFAULT_B) -> float:
    """Cost to move the market from (q_yes, q_no) to (q_yes + delta_yes, q_no + delta_no).

    This is the true LMSR cost including price impact: C(q_new) - C(q_old).
    """
    return lmsr_cost(q_yes + delta_yes, q_no + delta_no, b) - lmsr_cost(q_yes, q_no, b)


def estimate_lmsr_b_from_spread(spread_cents: int, price: float) -> float:
    """Back out approximate liquidity parameter b from observed bid-ask spread.

    For binary LMSR, spread ≈ (1/b) * p * (1-p) for small spreads.
    Rearranging: b ≈ p * (1-p) / (spread / 100).
    """
    if spread_cents <= 0 or price <= 0 or price >= 1.0:
        return LMSR_DEFAULT_B
    spread_frac = spread_cents / 100.0
    estimated_b = price * (1.0 - price) / max(0.001, spread_frac)
    # Scale up to contract-count units (Kalshi markets trade 100s-1000s of contracts)
    return max(100.0, estimated_b * 100000)


def lmsr_price_impact_cents(count: int, price: float, spread_cents: int) -> float:
    """Estimate how much our order will move the LMSR price, in cents.

    Uses estimated b from spread to compute: new_price - old_price after buying `count` contracts.
    """
    if count <= 0 or price <= 0 or price >= 1.0:
        return 0.0
    b = estimate_lmsr_b_from_spread(spread_cents or 2, price)
    # Infer current quantities from price: p = sigmoid((q_yes - q_no) / b)
    # => q_yes - q_no = b * ln(p / (1-p))
    if price >= 0.999 or price <= 0.001:
        return 0.0
    q_diff = b * math.log(price / (1.0 - price))
    q_yes = q_diff / 2.0
    q_no = -q_diff / 2.0
    # Price after buying `count` yes contracts
    new_price = lmsr_price(q_yes + count, q_no, b)
    return max(0.0, (new_price - price) * 100.0)


def compute_lmsr_staleness_score(volume: int, minutes_left: float,
                                  spread_cents: int | None) -> int:
    """Score (0-15) indicating how stale/inefficient the LMSR price likely is.

    Staleness signals:
    - Low recent volume relative to time remaining = price hasn't been updated
    - Wide spread = low market maker activity
    - More time passed since last trade = higher chance of mispricing

    Higher score = more likely the current price is stale/inefficient = better opportunity.
    """
    staleness_score = 0

    # Volume-to-time ratio: low volume near expiry means stale LMSR
    if minutes_left > 0:
        vol_per_minute = volume / max(1.0, minutes_left)
        if vol_per_minute < 5:
            staleness_score += 8    # Very low activity — LMSR likely stale
        elif vol_per_minute < 15:
            staleness_score += 5    # Moderate — some staleness
        elif vol_per_minute < 30:
            staleness_score += 2    # Lightly traded
        # High activity markets (>30 vol/min) get 0 — price is fresh

    # Spread-based staleness: wider spread = fewer recent updates to the LMSR
    if spread_cents is not None:
        if spread_cents >= 4:
            staleness_score += 5    # Wide spread — market maker absent
        elif spread_cents >= 3:
            staleness_score += 3
        elif spread_cents >= 2:
            staleness_score += 2

    return min(15, staleness_score)


def score_to_model_prob(ask_price: float, total_score: int, max_score: int = 120) -> float:
    """Convert heuristic score into a conservative probability edge estimate.

    Uses a square-root curve (diminishing returns) instead of linear.
    Higher scores add progressively LESS edge — calibration data shows
    scores above ~95 don't predict better outcomes.
    """
    if ask_price <= 0:
        return 0.0
    score_span = max(1, max_score - MIN_SCORE)
    confidence = max(0.0, min(1.0, (total_score - MIN_SCORE) / score_span))
    # Square root: diminishing returns. At confidence=0.5 → 71% of max edge, not 50%.
    # This prevents high scores from claiming unrealistically large edges.
    edge_prob = (math.sqrt(confidence) * MAX_MODEL_EDGE_CENTS) / 100.0
    # Additional cap: never claim more than 2% edge regardless of score
    edge_prob = min(edge_prob, 0.02)
    return min(0.995, ask_price + edge_prob)


def kelly_fraction(model_prob: float, ask_price: float, fee_rate: float,
                   minutes_left: float = 30.0) -> float:
    """Time-adaptive Kelly fraction for binary event betting.

    Full Kelly = (p * b - q) / b  where b = net payout per dollar risked.
    We scale down from half-Kelly to quarter-Kelly for short-expiry markets
    where probability estimate variance is highest.
    """
    if ask_price <= 0 or ask_price >= 1.0 or model_prob <= ask_price:
        return 0.0
    p = model_prob
    q = 1.0 - p
    # Net payout per $1 risked: win $(1 - price - fee) on a $price bet
    fee_per_contract = fee_rate * ask_price * (1 - ask_price)
    net_win = (1.0 - ask_price) - fee_per_contract
    if net_win <= 0:
        return 0.0
    b = net_win / ask_price
    kelly = (p * b - q) / b
    # AGGRESSIVE: use near-full Kelly — maximize growth rate
    if minutes_left <= 5:
        kelly_scale = 0.70   # 70% Kelly for ultra-short
    elif minutes_left <= 10:
        kelly_scale = 0.80
    elif minutes_left <= 15:
        kelly_scale = 0.90
    else:
        kelly_scale = 1.00   # full Kelly for longer markets
    return max(0.0, kelly * kelly_scale)


def _field_to_dollars(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return 0.0
    if isinstance(value, int):
        return value / 100.0
    if isinstance(value, float):
        # Float fields are typically dollar-denominated from JSON payloads.
        return value
    return 0.0


def extract_order_fees_dollars(order: dict) -> float:
    """Read fee fields from Kalshi order payloads (supports cents + dollar variants)."""
    if not order:
        return 0.0
    maker = order.get("maker_fees_dollars")
    taker = order.get("taker_fees_dollars")
    if maker is None:
        maker = order.get("maker_fees")
    if taker is None:
        taker = order.get("taker_fees")
    return _field_to_dollars(maker) + _field_to_dollars(taker)


# ── Smart Scoring ────────────────────────────────────────────────────────────

def score_opportunity(
    m: dict,
    now: datetime,
    crypto_prices: dict,
    sport_games: dict | None = None,
    calibration_lookup: dict[str, dict] | None = None,
    crypto_regime_lookup: dict[str, dict] | None = None,
    drawdown_factor: float = 1.0,
) -> dict | None:
    close_time_str = m.get("close_time") or m.get("expected_expiration_time")
    if not close_time_str: return None
    try:
        if isinstance(close_time_str, (int, float)):
            close_dt = datetime.fromtimestamp(close_time_str, tz=timezone.utc)
        else:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
    except (ValueError, TypeError): return None
    if close_dt <= now: return None

    minutes_left = (close_dt - now).total_seconds() / 60
    yes_ask = _parse_price(m.get("yes_ask_dollars")) or _cents_to_float(m.get("yes_ask"))
    no_ask = _parse_price(m.get("no_ask_dollars")) or _cents_to_float(m.get("no_ask"))
    yes_bid = _parse_price(m.get("yes_bid_dollars")) or _cents_to_float(m.get("yes_bid"))
    no_bid = _parse_price(m.get("no_bid_dollars")) or _cents_to_float(m.get("no_bid"))
    ticker = m.get("ticker", "")
    title = m.get("title", ticker)
    event_key = derive_event_key(ticker, m.get("event_ticker"))
    archetype = classify_market_archetype(ticker, title)
    crypto_symbol = parse_crypto_symbol(ticker)
    symbol, strike = parse_crypto_strike(ticker)
    is_crypto_market = crypto_symbol is not None
    min_odds = MIN_CRYPTO_ODDS if is_crypto_market else MIN_ODDS

    # Crypto-only mode: skip all non-crypto markets to focus our edge.
    if not is_crypto_market:
        return None

    # AGGRESSIVE: allow both 15-minute and hourly crypto markets
    is_15m = is_crypto_15m_ticker(ticker)
    max_minutes = MAX_CRYPTO_MINUTES_LEFT_15M if is_15m else MAX_CRYPTO_MINUTES_LEFT_60M
    if minutes_left > max_minutes:
        return None

    # Pick side: for crypto strike markets, use price-confirmed direction.
    # For everything else, pick from independently qualifying asks.
    side, ask_price, bid_price = None, None, None
    yes_in_range = bool(yes_ask and min_odds <= yes_ask <= MAX_ODDS)
    no_in_range = bool(no_ask and min_odds <= no_ask <= MAX_ODDS)

    if symbol and strike and symbol in crypto_prices:
        # Crypto strike market: side MUST agree with current price vs strike.
        current_price = crypto_prices[symbol]
        if current_price > strike:
            # Price is above strike — only bet "yes" (price stays up)
            if yes_in_range:
                side, ask_price, bid_price = "yes", yes_ask, yes_bid
        else:
            # Price is below strike — only bet "no" (price stays down)
            if no_in_range:
                side, ask_price, bid_price = "no", no_ask, no_bid
    else:
        # Non-crypto: original logic
        if yes_in_range and no_in_range:
            if yes_ask >= no_ask:
                side, ask_price, bid_price = "yes", yes_ask, yes_bid
            else:
                side, ask_price, bid_price = "no", no_ask, no_bid
        elif yes_in_range:
            side, ask_price, bid_price = "yes", yes_ask, yes_bid
        elif no_in_range:
            side, ask_price, bid_price = "no", no_ask, no_bid
    if side is None or ask_price is None: return None

    price_cents = int(round(ask_price * 100))
    bid_price_cents = int(round(bid_price * 100)) if bid_price is not None else None
    spread_cents = None
    if bid_price is not None:
        spread_cents = int(round((ask_price - bid_price) * 100))
        if spread_cents > MAX_SPREAD_CENTS: return None

    # ── Time score (0-30): closer to expiry = more confident in current price ──
    if minutes_left <= 5: time_score = 30
    elif minutes_left <= 8: time_score = 27
    elif minutes_left <= 15: time_score = 22
    elif minutes_left <= 30: time_score = 15
    elif minutes_left <= 45: time_score = 8
    else: time_score = 5

    # ── Price score (0-25): RISK:REWARD focused ──
    # Data shows 69% WR → only profitable below ~68¢. Score heavily rewards cheap contracts.
    # At 60¢: win 40¢, lose 60¢, need 60% WR → strong +EV at our 69% WR
    # At 68¢: win 32¢, lose 68¢, need 68% WR → marginal at our 69% WR
    # At 75¢+: win 25¢, lose 75¢, need 75% WR → NEGATIVE EV
    if 0.50 <= ask_price <= 0.60:
        price_score = 25   # best zone: big payout, WR well above breakeven
    elif 0.40 <= ask_price < 0.50:
        price_score = 20   # huge payout if it hits, more uncertain
    elif 0.60 < ask_price <= 0.68:
        price_score = 22   # still +EV at our WR, smaller payout
    elif 0.68 < ask_price <= 0.75:
        price_score = 8    # marginal/negative EV zone — only if very high conviction
    elif ask_price > 0.75:
        price_score = 0    # loss asymmetry kills profitability
    else:
        price_score = 5    # below 40¢ — too uncertain

    # ── Spread score (0-25): tighter spread = better liquidity ──
    if spread_cents is not None:
        spread_score = int(max(0, min(25, (MAX_SPREAD_CENTS - spread_cents) / max(1, MAX_SPREAD_CENTS - 1) * 25)))
    else:
        spread_score = 0

    # ── Volume score (0-20): favor markets with more activity ──
    volume = m.get("volume", 0) or 0
    volume_24h = m.get("volume_24h", 0) or 0
    total_volume = max(volume, volume_24h)
    if STRATEGY_MODE == "reset":
        # Reset-mode gate: only trade liquid, tight, near-expiry markets.
        if minutes_left < RESET_MIN_MINUTES_LEFT or minutes_left > MAX_CLOSE_MINUTES:
            return None
        if spread_cents is None or spread_cents > SIMPLE_MAX_SPREAD_CENTS:
            return None
        if total_volume < SIMPLE_MIN_VOLUME:
            return None
        if not (SIMPLE_MIN_PRICE <= ask_price <= SIMPLE_MAX_PRICE):
            return None

        if minutes_left <= 5:
            time_score = 35
        elif minutes_left <= 8:
            time_score = 32
        elif minutes_left <= 15:
            time_score = 25
        else:
            time_score = 18

        if 0.50 <= ask_price <= 0.60:
            price_score = 30   # best R:R zone — big payout, WR exceeds breakeven
        elif 0.40 <= ask_price < 0.50:
            price_score = 22   # huge payout, more uncertainty
        elif 0.60 < ask_price <= 0.68:
            price_score = 25   # still +EV, good zone
        elif 0.68 < ask_price <= 0.75:
            price_score = 8    # marginal — needs very high conviction
        else:
            price_score = 3    # outside profitable range

        if spread_cents <= 1:
            spread_score = 20
        elif spread_cents <= 2:
            spread_score = 16
        else:
            spread_score = 10

        if total_volume >= 2000:
            volume_score = 15
        elif total_volume >= 1000:
            volume_score = 12
        elif total_volume >= 500:
            volume_score = 9
        else:
            volume_score = 6
    else:
        if total_volume >= 1000:
            volume_score = 20
        elif total_volume >= 500:
            volume_score = 15
        elif total_volume >= 100:
            volume_score = 10
        elif total_volume >= 20:
            volume_score = 5
        else:
            volume_score = 0

    # ── Crypto bonus (0-25): volatility-aware signal verified against live price ──
    # Uses real-time volatility tracking to dynamically adjust buffer requirements,
    # reject adverse momentum, and scale position sizing.
    crypto_bonus = 0
    crypto_info = None
    crypto_vol_scale = 1.0  # Kelly multiplier from volatility (1.0 = full, 0.3 = minimal)
    if symbol and strike and symbol in crypto_prices:
        current_price = crypto_prices[symbol]
        buffer_pct = ((current_price - strike) / strike if side == "yes"
                      else (strike - current_price) / strike) if strike > 0 else 0

        # Dynamic buffer: scales with volatility, time, AND contract price.
        # Cheap contracts (50¢) need less buffer — risk:reward is balanced.
        # Expensive contracts (68¢) need more buffer — loss asymmetry rising.
        price_buffer_scale = max(0.3, min(1.0, (ask_price - 0.40) / 0.30)) if ask_price > 0.40 else 0.3
        dynamic_min_buffer = crypto_vol_tracker.get_dynamic_buffer(
            symbol, MIN_CRYPTO_BUFFER_PCT * price_buffer_scale, minutes_left
        )

        # Hard reject: if price buffer is below volatility-adjusted minimum
        if buffer_pct < dynamic_min_buffer:
            log.debug(
                f"    REJECT buf: {ticker} {side} | buf={buffer_pct:.3%} < dynbuf={dynamic_min_buffer:.3%} "
                f"| {symbol} ${current_price:,.2f} vs ${strike:,.2f}"
            )
            return None

        # Momentum check: reject if price is trending toward the strike
        momentum = crypto_vol_tracker.get_momentum(symbol)
        # For "yes" bets (price > strike), negative momentum = trending down toward strike
        # For "no" bets (price < strike), positive momentum = trending up toward strike
        adverse_momentum = -momentum if side == "yes" else momentum
        if adverse_momentum > abs(CRYPTO_MOMENTUM_REJECT_THRESHOLD):
            log.debug(
                f"    REJECT mom: {ticker} {side} | adv_mom={adverse_momentum:.4f} > {CRYPTO_MOMENTUM_REJECT_THRESHOLD} "
                f"| {symbol} ${current_price:,.2f} vs ${strike:,.2f}"
            )
            return None  # price moving the wrong way — sit this one out

        # Volatility-scaled Kelly factor for position sizing
        crypto_vol_scale = crypto_vol_tracker.get_kelly_vol_scale(symbol)

        # Score based on buffer relative to dynamic requirement (more headroom = higher score)
        buffer_ratio = buffer_pct / max(0.01, dynamic_min_buffer)
        if buffer_ratio >= 2.5: crypto_bonus = 25     # 2.5x+ required buffer — very safe
        elif buffer_ratio >= 2.0: crypto_bonus = 20    # 2x required buffer
        elif buffer_ratio >= 1.5: crypto_bonus = 15    # 1.5x required buffer
        elif buffer_ratio >= 1.2: crypto_bonus = 10    # 1.2x required buffer
        else: crypto_bonus = 5                          # just above threshold

        # Bonus boost for favorable momentum (price moving away from strike)
        if adverse_momentum < -0.002:
            crypto_bonus = min(25, crypto_bonus + 3)    # price moving our way

        vol_stats = crypto_vol_tracker.get_stats(symbol)
        crypto_info = (
            f"{symbol} ${current_price:,.2f} vs ${strike:,.4f} ({buffer_pct:+.1%}) "
            f"| vol={vol_stats['vol_level']} mom={momentum:+.4f} "
            f"| dynbuf={dynamic_min_buffer:.1%} scale={crypto_vol_scale:.0%}"
        )

    # ── Sports bonus (0-20): extra signal when we have live game data ──
    sports_bonus = 0
    sports_info = None
    matched_game = None
    if sport_games:
        matched_game = match_kalshi_title_to_game(title, sport_games)
        if matched_game:
            if not is_score_linked_sports_market(title):
                return None
            if not is_basketball_second_half_or_later(matched_game):
                return None
            sports_bonus, sports_info = compute_sports_bonus(matched_game, side, title)
            # For live sports, require scoreboard confirmation of our side.
            if sports_bonus <= 0:
                return None

    # ── LMSR staleness score (0-15): detect stale/inefficient prices ──
    lmsr_staleness = compute_lmsr_staleness_score(total_volume, minutes_left, spread_cents)

    total_score = time_score + price_score + spread_score + volume_score + crypto_bonus + sports_bonus + lmsr_staleness
    # Cap effective score at 100 for model probability — data shows scores above 100 are anti-predictive
    # (higher scores correlate with WORSE outcomes per calibration data)
    capped_score = min(total_score, 100)
    is_crypto = is_crypto_market
    is_sports = matched_game is not None
    if is_crypto:
        max_possible_score = 135   # 120 + 15 staleness
    elif is_sports:
        max_possible_score = 135
    else:
        max_possible_score = 115   # 100 + 15 staleness
    heuristic_prob = score_to_model_prob(ask_price, capped_score, max_score=max_possible_score)
    assumed_fee_rate = MAKER_FEE_RATE if POST_ONLY_ORDERS else TAKER_FEE_RATE
    est_fee_per_contract_cents = estimate_fee_per_contract_cents(price_cents, assumed_fee_rate)
    score_bucket = score_bucket_floor(total_score)
    calibration_key = f"{archetype}:{score_bucket}"
    calibration_samples = 0
    calibration_confidence = 0.0
    empirical_prob = None
    posterior_variance = None
    model_prob = heuristic_prob
    bucket_avg_pnl_per_contract_cents = None
    if calibration_lookup:
        bucket = calibration_lookup.get(calibration_key)
        if bucket:
            calibration_samples = int(bucket.get("resolved_trades") or 0)
            bucket_avg_pnl_per_contract_cents = float(bucket.get("avg_pnl_per_contract_cents") or 0.0)
            if (
                is_crypto
                and calibration_samples >= CALIBRATION_MIN_SAMPLES
                and bucket_avg_pnl_per_contract_cents <= CRYPTO_REGIME_MIN_AVG_PNL_CENTS
            ):
                return None
            if calibration_samples >= CALIBRATION_MIN_SAMPLES:
                # Use Bayesian posterior mean instead of simple average
                calibration_confidence = calibration_samples / max(
                    1, calibration_samples + CALIBRATION_BLEND_SAMPLES
                )
                # Posterior mean from Beta-Bernoulli sequential update
                bayesian_win_rate = float(bucket.get("posterior_mean") or 0.0)
                posterior_variance = float(bucket.get("posterior_variance") or 0.0)
                # Convert win rate into implied probability at this price level:
                # empirical_prob = pnl-based estimate blended with Bayesian posterior
                pnl_based_prob = (
                    float(bucket.get("avg_pnl_per_contract_cents") or 0.0)
                    + price_cents
                    + est_fee_per_contract_cents
                ) / 100.0
                # Blend PnL-based estimate with Bayesian win-rate posterior
                # Weight Bayesian more as samples grow (it's more principled)
                bayesian_weight = min(1.0, calibration_samples / (CALIBRATION_BLEND_SAMPLES * 2.0))
                empirical_prob = (1.0 - bayesian_weight) * pnl_based_prob + bayesian_weight * bayesian_win_rate
                empirical_prob = max(0.01, min(0.99, empirical_prob))
                model_prob = (
                    (1.0 - calibration_confidence) * heuristic_prob
                    + calibration_confidence * empirical_prob
                )
    crypto_regime_key = None
    crypto_regime_avg_pnl_per_contract_cents = None
    crypto_regime_soft_guard = False
    if is_crypto and crypto_regime_lookup and crypto_symbol:
        crypto_regime_key = f"{crypto_symbol.upper()}:{side}"
        regime = crypto_regime_lookup.get(crypto_regime_key)
        if regime:
            crypto_regime_avg_pnl_per_contract_cents = float(
                regime.get("avg_pnl_per_contract_cents") or 0.0
            )
            if (
                int(regime.get("resolved_trades") or 0) >= CRYPTO_REGIME_MIN_SAMPLES
                and crypto_regime_avg_pnl_per_contract_cents <= CRYPTO_REGIME_MIN_AVG_PNL_CENTS
            ):
                if crypto_symbol.upper() in CRYPTO_REGIME_SOFT_SYMBOLS:
                    crypto_regime_soft_guard = True
                else:
                    return None
    gross_edge_cents = (model_prob - ask_price) * 100.0
    # Dynamic edge buffer: use posterior variance when available (improvement #4)
    # Higher variance = more uncertainty = larger safety buffer
    if posterior_variance is not None and posterior_variance > 0:
        # Scale buffer by posterior std dev (in cents), with a floor
        dynamic_buffer = max(EDGE_SAFETY_BUFFER_CENTS,
                             math.sqrt(posterior_variance) * 100.0 * 0.5)
        # Cap at 2x the base buffer to avoid over-filtering
        dynamic_buffer = min(dynamic_buffer, EDGE_SAFETY_BUFFER_CENTS * 3.0)
    else:
        dynamic_buffer = EDGE_SAFETY_BUFFER_CENTS
    net_edge_cents = gross_edge_cents - est_fee_per_contract_cents - dynamic_buffer

    min_edge_cents = MIN_NET_EDGE_CENTS
    if STRATEGY_MODE == "reset":
        min_edge_cents = max(min_edge_cents, RESET_MIN_NET_EDGE_CENTS)
    if is_sports:
        min_edge_cents = max(min_edge_cents, MIN_SPORTS_NET_EDGE_CENTS)
    if crypto_regime_soft_guard:
        if total_score < CRYPTO_REGIME_SOFT_MIN_SCORE:
            return None
        min_edge_cents += CRYPTO_REGIME_SOFT_EDGE_BONUS_CENTS
    if net_edge_cents < min_edge_cents:
        if is_crypto_market:
            log.debug(
                f"    REJECT edge: {ticker} {side} {price_cents}c | score={total_score} "
                f"model={model_prob:.4f} gross={gross_edge_cents:.2f}c fee={est_fee_per_contract_cents:.2f}c "
                f"net={net_edge_cents:.2f}c < {min_edge_cents:.2f}c | {crypto_info or ''}"
            )
        return None

    # ── EV gate: reject trades with negative expected value regardless of score ──
    # EV = (model_prob * payout) - ((1 - model_prob) * cost) - fee
    # This catches the "high win rate but negative EV" trap where losses >> wins
    payout_cents = 100.0 - price_cents
    ev_cents = (model_prob * payout_cents) - ((1.0 - model_prob) * price_cents) - est_fee_per_contract_cents
    if ev_cents < 0.0:  # AGGRESSIVE: only reject negative EV trades
        if is_crypto_market:
            log.debug(
                f"    REJECT ev: {ticker} {side} {price_cents}c | score={total_score} "
                f"model={model_prob:.4f} ev={ev_cents:.2f}c < 0.5c | {crypto_info or ''}"
            )
        return None

    if STRATEGY_MODE == "reset":
        # Reset mode uses fixed-size positions.
        kelly_base = 0.0
        confidence_factor = 1.0
        dd_factor = 1.0
        kelly_f = BET_FRACTION
    else:
        # Kelly sizing with confidence + drawdown scaling.
        kelly_base = kelly_fraction(model_prob, ask_price, assumed_fee_rate, minutes_left=minutes_left)
        confidence_factor = calibration_confidence if calibration_samples >= CALIBRATION_MIN_SAMPLES else KELLY_NO_DATA_FACTOR
        confidence_factor = max(KELLY_MIN_FACTOR, min(1.0, confidence_factor))
        dd_factor = max(DRAWDOWN_MIN_FACTOR, min(1.0, drawdown_factor))
        kelly_f = kelly_base * confidence_factor * dd_factor
        # For crypto: scale down sizing in volatile markets
        if is_crypto:
            kelly_f *= crypto_vol_scale

    return {
        "ticker": ticker,
        "event_key": event_key,
        "archetype": archetype,
        "score_bucket": score_bucket,
        "side": side,
        "price_cents": price_cents,
        "bid_price_cents": bid_price_cents,
        "title": title,
        "score": total_score,
        "minutes_left": int(minutes_left),
        "spread_cents": spread_cents,
        "time_score": time_score,
        "price_score": price_score,
        "spread_score": spread_score,
        "volume_score": volume_score,
        "volume": total_volume,
        "crypto_bonus": crypto_bonus,
        "crypto_info": crypto_info,
        "crypto_vol_scale": round(crypto_vol_scale, 2),
        "sports_bonus": sports_bonus,
        "sports_info": sports_info,
        "lmsr_staleness": lmsr_staleness,
        "implied_prob": round(ask_price, 4),
        "heuristic_prob": round(heuristic_prob, 4),
        "empirical_prob": round(empirical_prob, 4) if empirical_prob is not None else None,
        "model_prob": round(model_prob, 4),
        "posterior_variance": round(posterior_variance, 6) if posterior_variance is not None else None,
        "calibration_key": calibration_key,
        "calibration_samples": calibration_samples,
        "calibration_confidence": round(calibration_confidence, 4),
        "bucket_avg_pnl_per_contract_cents": round(bucket_avg_pnl_per_contract_cents, 3)
        if bucket_avg_pnl_per_contract_cents is not None else None,
        "crypto_regime_key": crypto_regime_key,
        "crypto_regime_avg_pnl_per_contract_cents": round(crypto_regime_avg_pnl_per_contract_cents, 3)
        if crypto_regime_avg_pnl_per_contract_cents is not None else None,
        "crypto_regime_soft_guard": crypto_regime_soft_guard,
        "gross_edge_cents": round(gross_edge_cents, 3),
        "estimated_fee_cents": round(est_fee_per_contract_cents, 3),
        "net_edge_cents": round(net_edge_cents, 3),
        "dynamic_buffer_cents": round(dynamic_buffer, 3),
        "kelly_base": round(kelly_base, 4),
        "confidence_factor": round(confidence_factor, 4),
        "drawdown_factor": round(dd_factor, 4),
        "kelly_fraction": round(kelly_f, 4),
        "fee_mode": "maker" if POST_ONLY_ORDERS else "taker",
        "min_edge_required_cents": round(min_edge_cents, 3),
    }


def find_opportunities(
    markets: list[dict],
    crypto_prices: dict,
    sport_games: dict | None = None,
    calibration_lookup: dict[str, dict] | None = None,
    crypto_regime_lookup: dict[str, dict] | None = None,
    drawdown_factor: float = 1.0,
) -> list[dict]:
    now = datetime.now(timezone.utc)
    scored = []
    price_diag = {
        "with_quotes": 0,
        "below_min": 0,
        "in_range": 0,
        "above_max": 0,
    }
    # Diagnostic counters to understand filtering
    reject_reasons = {"no_price": 0, "odds_range": 0, "spread": 0, "crypto_buffer": 0,
                      "sports_phase": 0, "sports_irrelevant": 0,
                      "low_score": 0, "high_score": 0, "low_edge": 0, "other": 0}
    near_misses = []  # markets that almost qualified

    for m in markets:
        yes_ask = _parse_price(m.get("yes_ask_dollars")) or _cents_to_float(m.get("yes_ask"))
        no_ask = _parse_price(m.get("no_ask_dollars")) or _cents_to_float(m.get("no_ask"))
        ticker = m.get("ticker", "")
        symbol = parse_crypto_symbol(ticker)
        min_odds_for_market = MIN_CRYPTO_ODDS if symbol is not None else MIN_ODDS
        best_quote = max(yes_ask or 0.0, no_ask or 0.0)
        if best_quote > 0:
            price_diag["with_quotes"] += 1
            if best_quote < min_odds_for_market:
                price_diag["below_min"] += 1
            elif best_quote > MAX_ODDS:
                price_diag["above_max"] += 1
            else:
                price_diag["in_range"] += 1

        result = score_opportunity(
            m,
            now,
            crypto_prices,
            sport_games=sport_games,
            calibration_lookup=calibration_lookup,
            crypto_regime_lookup=crypto_regime_lookup,
            drawdown_factor=drawdown_factor,
        )
        if result is None:
            # Figure out why it was rejected for diagnostics
            _tally_rejection(m, now, crypto_prices, reject_reasons, sport_games)
            continue
        # Apply adaptive learner adjustment to the score
        learned_adj = adaptive_learner.get_score_adjustment(result)
        if learned_adj != 0.0:
            result["learned_adjustment"] = round(learned_adj, 1)
            result["score_raw"] = result["score"]
            result["score"] = max(0, int(result["score"] + learned_adj))

        effective_min = adaptive_learner.get_learned_min_score()
        # Crypto requires higher minimum score — [80] bucket loses money
        is_crypto_opp = result.get("archetype") == "crypto"
        if is_crypto_opp:
            effective_min = max(effective_min, float(MIN_CRYPTO_SCORE))
            if result["score"] > MAX_CRYPTO_SCORE:
                reject_reasons["high_score"] += 1
                continue
        if result["score"] >= effective_min:
            scored.append(result)
        else:
            reject_reasons["low_score"] += 1
            if result["score"] >= effective_min - 10:
                near_misses.append(result)

    # Sort by net edge (profit potential) rather than raw score
    scored.sort(key=lambda x: x["net_edge_cents"], reverse=True)
    log.info(f"  Scored {len(markets)} markets -> {len(scored)} qualify (score >= {MIN_SCORE})")
    if not scored:
        log.info(
            f"  Quote range diag: quoted={price_diag['with_quotes']} in_range={price_diag['in_range']} "
            f"below_min={price_diag['below_min']} above_max={price_diag['above_max']} "
            f"(min_odds={MIN_ODDS:.2f}, max_odds={MAX_ODDS:.2f}, min_crypto_odds={MIN_CRYPTO_ODDS:.2f})"
        )
        log.info(
            f"  Rejections: odds_range={reject_reasons['odds_range']} spread={reject_reasons['spread']} "
            f"crypto_buf={reject_reasons['crypto_buffer']} sports_phase={reject_reasons['sports_phase']} "
            f"sports_irrelevant={reject_reasons['sports_irrelevant']} "
            f"low_edge={reject_reasons['low_edge']} high_score={reject_reasons['high_score']} "
            f"low_score={reject_reasons['low_score']} no_price={reject_reasons['no_price']}"
        )
        for nm in sorted(near_misses, key=lambda x: x["score"], reverse=True)[:3]:
            log.info(
                f"  ~near miss~ [{nm['score']:3d}] {nm['side'].upper()} @ {nm['price_cents']}c "
                f"| {nm['minutes_left']}min | {nm['title']}"
            )
    for opp in scored[:10]:
        extra = opp.get("crypto_info") or opp.get("sports_info") or ""
        log.info(
            f"  >>> [{opp['score']:3d}] {opp['side'].upper()} @ {opp['price_cents']}c "
            f"| edge={opp['net_edge_cents']:.2f}c | kelly={opp['kelly_fraction']:.1%} "
            f"| vol={opp.get('volume', 0)} | n={opp.get('calibration_samples', 0)} "
            f"| {opp['minutes_left']}min | {opp['title']}"
            + (f"\n       {extra}" if extra else "")
        )
    return scored


def _tally_rejection(m: dict, _now: datetime, crypto_prices: dict, counters: dict,
                     sport_games: dict | None = None):
    """Quick check to categorize why a market was rejected (for diagnostics only)."""
    yes_ask = _parse_price(m.get("yes_ask_dollars")) or _cents_to_float(m.get("yes_ask"))
    no_ask = _parse_price(m.get("no_ask_dollars")) or _cents_to_float(m.get("no_ask"))
    ticker = m.get("ticker", "")
    is_reset = STRATEGY_MODE == "reset"
    symbol, strike = parse_crypto_strike(ticker)
    crypto_symbol = parse_crypto_symbol(ticker)
    min_odds = MIN_CRYPTO_ODDS if crypto_symbol is not None else MIN_ODDS
    if sport_games:
        matched_game = match_kalshi_title_to_game(m.get("title", ""), sport_games)
        if matched_game:
            if not is_score_linked_sports_market(m.get("title", "")):
                counters["sports_irrelevant"] += 1
                return
            if not is_basketball_second_half_or_later(matched_game):
                counters["sports_phase"] += 1
                return
    if not yes_ask and not no_ask:
        counters["no_price"] += 1
        return
    # Check odds range: reject only if neither side is in range.
    yes_in = bool(yes_ask and min_odds <= yes_ask <= MAX_ODDS)
    no_in = bool(no_ask and min_odds <= no_ask <= MAX_ODDS)
    if not yes_in and not no_in:
        counters["odds_range"] += 1
        return
    # Check spread
    yes_bid = _parse_price(m.get("yes_bid_dollars")) or _cents_to_float(m.get("yes_bid"))
    no_bid = _parse_price(m.get("no_bid_dollars")) or _cents_to_float(m.get("no_bid"))
    if yes_ask and yes_bid:
        spread = int(round((yes_ask - yes_bid) * 100))
        if spread > (SIMPLE_MAX_SPREAD_CENTS if is_reset else MAX_SPREAD_CENTS):
            counters["spread"] += 1
            return
    if no_ask and no_bid:
        spread = int(round((no_ask - no_bid) * 100))
        if spread > (SIMPLE_MAX_SPREAD_CENTS if is_reset else MAX_SPREAD_CENTS):
            counters["spread"] += 1
            return
    # Check crypto buffer
    if symbol and strike and symbol in crypto_prices:
        counters["crypto_buffer"] += 1
        return
    # Must be edge filter
    counters["low_edge"] += 1


# ── Bot Engine ───────────────────────────────────────────────────────────────

class BotEngine:
    """Controls the bot lifecycle. Used by both CLI and dashboard."""

    def __init__(self):
        self.client: KalshiClient | None = None
        self.account_name = ""
        self.running = False
        self.paused = False
        self.starting_balance = 0
        self.current_balance = 0
        self.pnl = 0
        self.wins = 0
        self.losses = 0
        self.total_bets = 0
        self.total_estimated_fees = 0.0
        self.total_reported_fees = 0.0
        self.opportunities: list[dict] = []
        self.trades: list[dict] = []
        self.crypto_15m_payload: dict = {"cards": [], "updated_at": None}
        self._crypto_15m_history_cache: dict[str, dict] = {}
        self.already_bet: set[str] = set()
        self.event_trade_counts: dict[str, int] = {}
        self._open_crypto_tickers: set[str] = set()  # track open crypto positions
        self.last_cycle: str | None = None
        self.log_capture = LogCapture()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self.history = HistoryTracker()
        self.db = Database()

        # Attach log capture
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        self.log_capture.setFormatter(formatter)
        log.addHandler(self.log_capture)

    def connect(self, account: dict, base_url: str) -> bool:
        try:
            self.client = KalshiClient(account["api_key"], account["private_key_path"], base_url)
            self.account_name = account["name"]
            live_balance = self.client.get_balance()
            self.current_balance = live_balance
            self.paused = False
            self._pause_event.clear()

            # Restore persisted state or start fresh
            self._load_from_db(live_balance)

            log.info(
                f"Connected to account: {self.account_name} | Balance: ${live_balance / 100:.2f} "
                f"| Restored {len(self.trades)} trades, W:{self.wins} L:{self.losses}"
            )
            return True
        except Exception as e:
            log.error(f"Failed to connect: {e}")
            return False

    def _load_from_db(self, live_balance: int):
        """Load persisted state from the database."""
        db = self.db

        # Restore cumulative counters
        self.starting_balance = db.get_state_int("starting_balance", live_balance)
        self.wins = db.get_state_int("wins", 0)
        self.losses = db.get_state_int("losses", 0)
        self.total_bets = db.get_state_int("total_bets", 0)
        self.total_estimated_fees = db.get_state_float("total_estimated_fees", 0.0)
        self.total_reported_fees = db.get_state_float("total_reported_fees", 0.0)
        self.pnl = live_balance - self.starting_balance

        # Restore trades list and already-bet set
        self.trades = db.load_trades(limit=50)
        self.already_bet = db.load_already_bet()
        self.event_trade_counts = {}
        for ticker in self.already_bet:
            event_key = derive_event_key(ticker)
            if event_key:
                self.event_trade_counts[event_key] = self.event_trade_counts.get(event_key, 0) + 1

        # Restore history tracker data
        self.history.balance_history = db.load_balance_history()
        self.history.trade_outcomes = db.load_trade_outcomes()
        self.history.cycle_count = db.get_state_int("cycle_count", 0)

        # Restore adaptive learner state
        self._load_learner_state()

    def _save_counters_to_db(self):
        """Persist cumulative counters after each cycle."""
        db = self.db
        db.set_state("starting_balance", str(self.starting_balance))
        db.set_state("wins", str(self.wins))
        db.set_state("losses", str(self.losses))
        db.set_state("total_bets", str(self.total_bets))
        db.set_state("total_estimated_fees", str(self.total_estimated_fees))
        db.set_state("total_reported_fees", str(self.total_reported_fees))
        db.set_state("cycle_count", str(self.history.cycle_count))

    def _save_learner_state(self):
        """Persist adaptive learner bins to DB."""
        import json
        try:
            self.db.set_state("adaptive_learner", json.dumps(adaptive_learner.to_dict()))
        except Exception as e:
            log.debug(f"Failed to save learner state: {e}")

    @staticmethod
    def _trade_is_active(trade: dict) -> bool:
        if trade.get("_outcome_recorded") or trade.get("_stop_loss_triggered"):
            return False
        status = str(trade.get("status") or "").lower()
        return status in {"pending", "resting", "open", "filled", "executed"}

    def _fetch_recent_results_for_series(self, symbol: str, series_ticker: str) -> list[dict]:
        cached = self._crypto_15m_history_cache.get(symbol)
        now_ts = time.time()
        if cached and (now_ts - cached.get("fetched_at", 0.0)) <= 120:
            return list(cached.get("results", []))
        if not self.client or not series_ticker:
            return list(cached.get("results", [])) if cached else []

        try:
            events = self.client.get_recent_settled_events(series_ticker, limit=8)
            rows = []
            for event in events:
                direction = extract_settled_direction(event)
                if direction is None:
                    continue
                ts_value = (
                    event.get("close_time")
                    or event.get("expected_expiration_time")
                    or event.get("settled_time")
                    or event.get("expiration_time")
                )
                rows.append({
                    "direction": direction,
                    "label": _format_market_time_label(ts_value),
                    "ticker": event.get("ticker") or event.get("event_ticker") or "",
                })
            self._crypto_15m_history_cache[symbol] = {
                "fetched_at": now_ts,
                "results": rows[:8],
            }
            return rows[:8]
        except Exception as e:
            log.debug(f"  15m history fetch failed for {series_ticker}: {e}")
            return list(cached.get("results", [])) if cached else []

    def _refresh_crypto_15m_payload(self, markets: list[dict]):
        now = datetime.now(timezone.utc)
        selected: dict[str, tuple[datetime, dict]] = {}
        for market in markets:
            ticker = market.get("ticker", "")
            symbol = parse_crypto_symbol(ticker)
            if not symbol or not is_crypto_15m_ticker(ticker):
                continue
            close_dt = _parse_market_timestamp(
                market.get("close_time") or market.get("expected_expiration_time")
            )
            if not close_dt or close_dt <= now:
                continue
            current = selected.get(symbol)
            if current is None or close_dt < current[0]:
                selected[symbol] = (close_dt, market)

        cards = []
        active_trades = [t for t in self.trades if self._trade_is_active(t)]
        active_trades_by_symbol: dict[str, dict] = {}
        for trade in active_trades:
            trade_symbol = parse_crypto_symbol(str(trade.get("ticker") or ""))
            if not trade_symbol:
                continue
            existing = active_trades_by_symbol.get(trade_symbol)
            if existing is None:
                active_trades_by_symbol[trade_symbol] = trade
                continue
            existing_epoch = float(existing.get("created_epoch") or 0.0)
            trade_epoch = float(trade.get("created_epoch") or 0.0)
            if trade_epoch >= existing_epoch:
                active_trades_by_symbol[trade_symbol] = trade
        for symbol in ["BTC", "ETH", "SOL", "XRP"]:
            entry = selected.get(symbol)
            if entry is None:
                cards.append({
                    "symbol": symbol,
                    "title": f"{symbol} Up or Down - 15 minutes",
                    "status": "waiting",
                    "status_label": "No active 15m market",
                    "recent_results": self._fetch_recent_results_for_series(symbol, f"KX{symbol}15M"),
                })
                continue

            close_dt, market = entry
            ticker = market.get("ticker", "")
            yes_price = _parse_price(market.get("yes_ask_dollars")) or _cents_to_float(market.get("yes_ask"))
            no_price = _parse_price(market.get("no_ask_dollars")) or _cents_to_float(market.get("no_ask"))
            yes_cents = int(round(yes_price * 100)) if yes_price is not None else None
            no_cents = int(round(no_price * 100)) if no_price is not None else None
            total_volume = market.get("volume_24h", 0) or market.get("volume", 0) or 0

            opp = next((o for o in self.opportunities if o.get("ticker") == ticker), None)
            trade = next((t for t in active_trades if t.get("ticker") == ticker), None)
            symbol_trade = trade or active_trades_by_symbol.get(symbol)
            if trade:
                status = "buying"
                status_label = (
                    f"{str(trade.get('status') or 'filled').upper()} "
                    f"{str(trade.get('side') or '').upper()} {trade.get('count', 0)} x {trade.get('price_cents', '-') }c"
                )
            elif symbol_trade:
                status = "buying"
                status_label = (
                    f"OPEN {str(symbol_trade.get('side') or '').upper()} "
                    f"{symbol_trade.get('count', 0)} x {symbol_trade.get('price_cents', '-') }c"
                )
            elif opp:
                status = "qualified"
                status_label = (
                    f"Qualified {str(opp.get('side') or '').upper()} "
                    f"@ {opp.get('price_cents', '-') }c | score {opp.get('score', '-')}"
                )
            else:
                status = "watching"
                status_label = "Watching for qualified setup"

            cards.append({
                "symbol": symbol,
                "ticker": ticker,
                "series_ticker": str(market.get("series_ticker") or f"KX{symbol}15M"),
                "title": market.get("title") or f"{symbol} Up or Down - 15 minutes",
                "close_time": close_dt.isoformat(),
                "close_label": close_dt.astimezone().strftime("%-I:%M %p"),
                "minutes_left": max(0, int((close_dt - now).total_seconds() / 60)),
                "up_price_cents": yes_cents,
                "down_price_cents": no_cents,
                "up_return_multiple": round(100.0 / yes_cents, 2) if yes_cents else None,
                "down_return_multiple": round(100.0 / no_cents, 2) if no_cents else None,
                "volume": total_volume,
                "status": status,
                "status_label": status_label,
                "qualified_side": opp.get("side") if opp else None,
                "qualified_score": opp.get("score") if opp else None,
                "qualified_spread_cents": opp.get("spread_cents") if opp else None,
                "trade_status": trade.get("status") if trade else None,
                "recent_results": self._fetch_recent_results_for_series(
                    symbol,
                    str(market.get("series_ticker") or f"KX{symbol}15M"),
                ),
            })

        self.crypto_15m_payload = {
            "cards": cards,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _load_learner_state(self):
        """Restore adaptive learner bins from DB."""
        import json
        raw = self.db.get_state("adaptive_learner", "")
        if raw:
            try:
                data = json.loads(raw)
                adaptive_learner.load_from_dict(data)
                stats = adaptive_learner.get_stats_summary()
                log.info(
                    f"Adaptive learner restored: {stats['total_learned_trades']} trades learned, "
                    f"{len(stats['active_adjustments'])} active adjustments"
                )
            except Exception as e:
                log.warning(f"Failed to restore learner state: {e}")

    def _build_calibration_context(self) -> tuple[dict[str, dict], list[dict], dict[str, dict]]:
        history_payload = self.history.get_history_payload()
        outcomes = history_payload.get("trade_outcomes", [])
        calibration_lookup, calibration_table = build_calibration_lookup(outcomes)
        crypto_regime_lookup = build_crypto_regime_lookup(outcomes)
        return calibration_lookup, calibration_table, crypto_regime_lookup

    def _current_drawdown_factor(self) -> tuple[float, float]:
        history_payload = self.history.get_history_payload()
        balances = [int(x.get("balance_cents") or 0) for x in history_payload.get("balance_history", [])]
        if self.current_balance > 0:
            balances.append(int(self.current_balance))
        peak = max(balances) if balances else int(self.current_balance or 0)
        if peak <= 0:
            return 1.0, 0.0
        drawdown_pct = max(0.0, (peak - int(self.current_balance or 0)) / peak)
        soft = max(0.0, DRAWDOWN_SOFT_PCT)
        hard = max(soft + 1e-6, DRAWDOWN_HARD_PCT)
        min_factor = max(0.05, min(1.0, DRAWDOWN_MIN_FACTOR))
        if drawdown_pct <= soft:
            return 1.0, drawdown_pct
        if drawdown_pct >= hard:
            return min_factor, drawdown_pct
        span = hard - soft
        ratio = (drawdown_pct - soft) / span
        factor = 1.0 - ratio * (1.0 - min_factor)
        return max(min_factor, min(1.0, factor)), drawdown_pct

    def run_one_cycle(self, trading_enabled: bool = True):
        if not self.client:
            return

        log.info("=" * 60)
        if trading_enabled:
            log.info("Starting scan cycle...")
        else:
            log.info("Starting monitor cycle (no new trades)...")
        self.last_cycle = datetime.now(timezone.utc).isoformat()

        crypto_prices = get_crypto_prices()
        sport_games = get_live_sports_scores()
        markets = self.client.get_markets_closing_soon()
        calibration_lookup, calibration_table, crypto_regime_lookup = self._build_calibration_context()
        drawdown_factor, drawdown_pct = self._current_drawdown_factor()
        if calibration_table:
            log.info(
                f"  Calibration: {len(calibration_table)} buckets "
                f"(min_samples={CALIBRATION_MIN_SAMPLES}, blend={CALIBRATION_BLEND_SAMPLES})"
            )
        blocked_regimes = []
        softened_regimes = []
        for item in crypto_regime_lookup.values():
            if item["resolved_trades"] < CRYPTO_REGIME_MIN_SAMPLES:
                continue
            if item["avg_pnl_per_contract_cents"] > CRYPTO_REGIME_MIN_AVG_PNL_CENTS:
                continue
            if item["symbol"] in CRYPTO_REGIME_SOFT_SYMBOLS:
                softened_regimes.append(item)
            else:
                blocked_regimes.append(item)
        if blocked_regimes:
            preview = ", ".join(
                f"{item['symbol']}:{item['side']} {item['avg_pnl_per_contract_cents']:+.1f}c"
                for item in sorted(blocked_regimes, key=lambda x: x["avg_pnl_per_contract_cents"])[:4]
            )
            log.info(
                f"  Crypto regime vetoes: {len(blocked_regimes)} "
                f"(min_samples={CRYPTO_REGIME_MIN_SAMPLES}) | {preview}"
            )
        if softened_regimes:
            preview = ", ".join(
                f"{item['symbol']}:{item['side']} {item['avg_pnl_per_contract_cents']:+.1f}c"
                for item in sorted(softened_regimes, key=lambda x: x["avg_pnl_per_contract_cents"])[:4]
            )
            log.info(
                f"  Crypto soft-guard regimes: {len(softened_regimes)} "
                f"(min_score>={CRYPTO_REGIME_SOFT_MIN_SCORE}, +{CRYPTO_REGIME_SOFT_EDGE_BONUS_CENTS:.1f}c edge) | {preview}"
            )
        log.info(
            f"  Risk factor: drawdown={drawdown_pct * 100:.1f}% -> kelly x{drawdown_factor:.2f}"
        )
        self.opportunities = find_opportunities(
            markets,
            crypto_prices,
            sport_games,
            calibration_lookup=calibration_lookup,
            crypto_regime_lookup=crypto_regime_lookup,
            drawdown_factor=drawdown_factor,
        )

        # Check stop-losses on existing positions before placing new trades
        if STOP_LOSS_ENABLED and trading_enabled:
            self._check_stop_losses()

        # Check early exits — sell winners before expiry to lock in profit
        if trading_enabled:
            self._check_early_exits()

        bets_this_cycle = 0
        # Skip crypto trades if price data is stale
        has_crypto_opps = any(
            parse_crypto_symbol(o.get("ticker", "")) is not None
            for o in self.opportunities
        )
        if has_crypto_opps and not crypto_prices_are_fresh():
            log.warning("  Crypto price data is stale — skipping crypto opportunities this cycle.")
            self.opportunities = [
                o for o in self.opportunities
                if parse_crypto_symbol(o.get("ticker", "")) is None
            ]

        if self._pause_event.is_set():
            log.info("Pause active: skipping trade execution for this cycle.")
        elif trading_enabled and self.opportunities:
            bets_this_cycle = self._execute_trades()
        else:
            if trading_enabled:
                log.info("No qualifying bets this cycle.")
            else:
                log.info("Monitor cycle complete: execution disabled.")

        self._refresh_trade_statuses()
        self._refresh_crypto_15m_payload(markets)

        self.current_balance = self.client.get_balance()
        self.pnl = self.current_balance - self.starting_balance
        sign = "+" if self.pnl >= 0 else ""
        log.info(
            f"  P&L: ${self.current_balance / 100:.2f} ({sign}${self.pnl / 100:.2f}) "
            f"| fees est=${self.total_estimated_fees:.2f} reported=${self.total_reported_fees:.2f} "
            f"| W:{self.wins} L:{self.losses}"
        )

        self.history.record_cycle_snapshot(
            balance_cents=self.current_balance,
            pnl_cents=self.pnl,
            starting_balance_cents=self.starting_balance,
            opportunities_count=len(self.opportunities),
            trades_placed=bets_this_cycle,
            total_est_fees=self.total_estimated_fees,
            total_rep_fees=self.total_reported_fees,
        )

        # Persist to DB
        now = datetime.now(timezone.utc)
        self.db.save_balance_snapshot(
            ts=now.isoformat(), epoch=now.timestamp(),
            balance_cents=self.current_balance, pnl_cents=self.pnl,
        )
        self._save_counters_to_db()

    def _check_stop_losses(self):
        """Check open positions and exit any that have moved against us past the stop-loss threshold."""
        if not self.client:
            return

        # Only check trades that are filled but not yet resolved
        open_trades = [
            t for t in self.trades
            if t.get("order_id")
            and t.get("status", "").lower() in {"filled", "executed", "resting", "open", "pending"}
            and not t.get("_outcome_recorded")
            and not t.get("_stop_loss_triggered")
        ]
        if not open_trades:
            return

        for trade in open_trades[:10]:
            ticker = trade.get("ticker", "")
            entry_price_cents = int(trade.get("price_cents") or 0)
            side = trade.get("side", "")
            count = int(trade.get("count") or 0)
            if not ticker or not side or count <= 0 or entry_price_cents <= 0:
                continue
            if parse_crypto_symbol(ticker) is not None and not STOP_LOSS_CRYPTO_ENABLED:
                continue

            try:
                market_data = self.client.get_market(ticker)
                market = market_data.get("market", market_data)
            except Exception as e:
                log.warning(f"  Stop-loss check failed for {ticker}: {e}")
                continue

            # Get current bid for our side (what we could sell at)
            if side == "yes":
                current_bid = _parse_price(market.get("yes_bid_dollars")) or _cents_to_float(market.get("yes_bid"))
            else:
                current_bid = _parse_price(market.get("no_bid_dollars")) or _cents_to_float(market.get("no_bid"))

            if current_bid is None:
                continue

            current_bid_cents = int(round(current_bid * 100))
            loss_cents = entry_price_cents - current_bid_cents

            if loss_cents >= STOP_LOSS_CENTS:
                log.warning(
                    f"  STOP-LOSS triggered: {ticker} {side.upper()} entry={entry_price_cents}c "
                    f"bid={current_bid_cents}c loss={loss_cents}c (threshold={STOP_LOSS_CENTS}c)"
                )
                try:
                    # Sell at current bid to exit
                    sell_price = max(1, current_bid_cents)
                    result = self.client.place_sell_order(ticker, side, count, sell_price)
                    sell_order = result.get("order", {})
                    log.info(
                        f"  Stop-loss sell placed: {sell_order.get('order_id')} "
                        f"| {count}x{sell_price}c | status={sell_order.get('status')}"
                    )
                    trade["_stop_loss_triggered"] = True
                    # Remove from open crypto tracking
                    self._open_crypto_tickers.discard(ticker)
                except requests.HTTPError as e:
                    details = ""
                    if e.response is not None:
                        try:
                            details = str(e.response.json())
                        except ValueError:
                            details = e.response.text[:200]
                    log.error(f"  Stop-loss sell failed for {ticker}: {details or e}")
                except Exception as e:
                    log.error(f"  Stop-loss sell error for {ticker}: {e}")

    def _check_early_exits(self):
        """Sell winning positions before expiry to lock in profit and avoid late reversals.

        This is the single highest-impact risk management improvement:
        instead of holding to settlement and risking a last-minute reversal
        that turns a winner into a total loss, we sell when:
        - Position is profitable (bid > entry + min_profit)
        - Close to expiry (≤ EARLY_EXIT_MAX_MINUTES_LEFT)
        - Bid is high enough (≥ EARLY_EXIT_BID_FLOOR_CENTS)
        """
        if not self.client or not EARLY_EXIT_ENABLED:
            return

        open_trades = [
            t for t in self.trades
            if t.get("order_id")
            and t.get("status", "").lower() in {"filled", "executed", "resting", "open", "pending"}
            and not t.get("_outcome_recorded")
            and not t.get("_stop_loss_triggered")
            and not t.get("_early_exit_triggered")
        ]
        if not open_trades:
            return

        now = datetime.now(timezone.utc)

        for trade in open_trades[:10]:
            ticker = trade.get("ticker", "")
            entry_price_cents = int(trade.get("price_cents") or 0)
            side = trade.get("side", "")
            count = int(trade.get("count") or 0)
            if not ticker or not side or count <= 0 or entry_price_cents <= 0:
                continue

            # Only apply to crypto markets
            if parse_crypto_symbol(ticker) is None:
                continue

            try:
                market_data = self.client.get_market(ticker)
                market = market_data.get("market", market_data)
            except Exception as e:
                log.debug(f"  Early-exit market fetch failed for {ticker}: {e}")
                continue

            # Check time remaining
            close_time_str = market.get("close_time") or market.get("expected_expiration_time")
            if not close_time_str:
                continue
            try:
                if isinstance(close_time_str, (int, float)):
                    close_dt = datetime.fromtimestamp(close_time_str, tz=timezone.utc)
                else:
                    close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue

            minutes_left = (close_dt - now).total_seconds() / 60
            if minutes_left > EARLY_EXIT_MAX_MINUTES_LEFT or minutes_left <= 0:
                continue

            # Get current bid for our side
            if side == "yes":
                current_bid = _parse_price(market.get("yes_bid_dollars")) or _cents_to_float(market.get("yes_bid"))
            else:
                current_bid = _parse_price(market.get("no_bid_dollars")) or _cents_to_float(market.get("no_bid"))

            if current_bid is None:
                continue

            current_bid_cents = int(round(current_bid * 100))
            profit_cents = current_bid_cents - entry_price_cents

            # Exit conditions: profitable enough (bid floor is relative to entry if set to 0)
            bid_floor_met = (
                EARLY_EXIT_BID_FLOOR_CENTS <= 0  # disabled — use profit threshold only
                or current_bid_cents >= EARLY_EXIT_BID_FLOOR_CENTS
            )

            # Determine exit action: profit lock-in OR defensive cut-loss
            exit_reason = None
            if profit_cents >= EARLY_EXIT_MIN_PROFIT_CENTS and bid_floor_met:
                exit_reason = f"locking in {profit_cents}c profit"
            elif minutes_left <= 1.5 and current_bid_cents > 0 and profit_cents < 0:
                # DEFENSIVE EXIT: <1.5 min left and losing — sell now to recover
                # something rather than risking total loss at settlement.
                # Only if bid > 5¢ (otherwise not worth the fees/slippage)
                if current_bid_cents >= 5:
                    saved_cents = current_bid_cents  # recovering this vs 0 if it settles wrong
                    exit_reason = (
                        f"defensive cut-loss: {profit_cents}c loss, recovering {saved_cents}c "
                        f"vs potential total loss of {entry_price_cents}c"
                    )

            if exit_reason:
                log.info(
                    f"  EARLY-EXIT: {ticker} {side.upper()} entry={entry_price_cents}c "
                    f"bid={current_bid_cents}c profit={profit_cents}c "
                    f"({minutes_left:.1f}min left) — {exit_reason}"
                )
                try:
                    sell_price = current_bid_cents
                    result = self.client.place_sell_order(ticker, side, count, sell_price)
                    sell_order = result.get("order", {})
                    log.info(
                        f"  Early-exit sell placed: {sell_order.get('order_id')} "
                        f"| {count}x{sell_price}c | status={sell_order.get('status')}"
                    )
                    trade["_early_exit_triggered"] = True
                    self._open_crypto_tickers.discard(ticker)
                except requests.HTTPError as e:
                    details = ""
                    if e.response is not None:
                        try:
                            details = str(e.response.json())
                        except ValueError:
                            details = e.response.text[:200]
                    log.error(f"  Early-exit sell failed for {ticker}: {details or e}")
                except Exception as e:
                    log.error(f"  Early-exit sell error for {ticker}: {e}")

    def _count_open_crypto_positions(self) -> int:
        """Count how many crypto trades are genuinely open (placed recently, not yet resolved).

        Only counts trades that:
        - Are crypto markets
        - Have NOT been resolved (outcome recorded, stop-loss, cancelled, etc.)
        - Were placed within the last MAX_CLOSE_MINUTES (so old historical trades don't block)
        """
        count = 0
        cutoff = time.time() - (MAX_CLOSE_MINUTES * 60 + 120)  # market horizon + 2min grace
        for t in self.trades:
            if t.get("_outcome_recorded") or t.get("_stop_loss_triggered"):
                continue
            status = str(t.get("status", "")).lower()
            if status in {"cancelled", "canceled", "expired", "rejected", "not_found",
                          "won", "win", "lost", "loss", "settled"}:
                continue
            # Skip old trades that are clearly no longer live.
            # Trades restored from DB without created_epoch are historical — skip them.
            created_epoch = float(t.get("created_epoch") or 0.0)
            if created_epoch <= 0 or created_epoch < cutoff:
                continue
            ticker = t.get("ticker", "")
            if parse_crypto_symbol(ticker) is not None:
                count += 1
        return count

    def _get_open_crypto_symbols(self) -> dict[str, int]:
        """Return a dict of {symbol: count} for currently open crypto positions."""
        symbols: dict[str, int] = {}
        cutoff = time.time() - (MAX_CLOSE_MINUTES * 60 + 120)
        for t in self.trades:
            if t.get("_outcome_recorded") or t.get("_stop_loss_triggered") or t.get("_early_exit_triggered"):
                continue
            status = str(t.get("status", "")).lower()
            if status in {"cancelled", "canceled", "expired", "rejected", "not_found",
                          "won", "win", "lost", "loss", "settled"}:
                continue
            created_epoch = float(t.get("created_epoch") or 0.0)
            if created_epoch <= 0 or created_epoch < cutoff:
                continue
            ticker = t.get("ticker", "")
            sym = parse_crypto_symbol(ticker)
            if sym:
                symbols[sym] = symbols.get(sym, 0) + 1
        return symbols

    def _execute_trades(self) -> int:
        balance = self.client.get_balance()
        log.info(f"Current balance: ${balance / 100:.2f}")
        if balance <= 0:
            log.warning("Balance is zero — skipping trades.")
            return 0

        bets_this_cycle = 0
        for opp in self.opportunities:
            if self._pause_event.is_set():
                log.info("Pause active: halting trade execution.")
                break

            if bets_this_cycle >= MAX_BETS_PER_CYCLE:
                log.info(f"  Hit max bets per cycle ({MAX_BETS_PER_CYCLE}).")
                break

            ticker = opp["ticker"]
            if ticker in self.already_bet:
                log.debug(f"  Skipping {ticker}: already bet")
                continue

            # Enforce max concurrent crypto positions (global + per-symbol)
            opp_symbol = parse_crypto_symbol(ticker)
            if opp_symbol is not None:
                open_crypto = self._count_open_crypto_positions()
                if open_crypto >= MAX_CONCURRENT_CRYPTO:
                    log.info(
                        f"  Skipping {ticker}: {open_crypto} open crypto positions "
                        f"(max={MAX_CONCURRENT_CRYPTO})"
                    )
                    continue
                # Per-symbol limit: avoid correlated bets on same underlying
                open_symbols = self._get_open_crypto_symbols()
                if open_symbols.get(opp_symbol, 0) >= MAX_CONCURRENT_PER_SYMBOL:
                    log.info(
                        f"  Skipping {ticker}: already {open_symbols[opp_symbol]} open "
                        f"{opp_symbol} position(s) (max={MAX_CONCURRENT_PER_SYMBOL})"
                    )
                    continue
            event_key = opp.get("event_key") or derive_event_key(ticker)
            if event_key and self.event_trade_counts.get(event_key, 0) >= MAX_TRADES_PER_EVENT:
                continue

            quoted_price_cents = opp["price_cents"]
            if quoted_price_cents <= 0:
                continue

            # For post-only orders, avoid crossing the spread by quoting at bid/inside bid.
            order_price_cents = quoted_price_cents
            if POST_ONLY_ORDERS:
                best_bid_cents = opp.get("bid_price_cents")
                if isinstance(best_bid_cents, int) and best_bid_cents > 0:
                    order_price_cents = best_bid_cents
                else:
                    order_price_cents = max(1, quoted_price_cents - 1)

            if STRATEGY_MODE == "reset":
                bet_frac = BET_FRACTION
            else:
                # Kelly-scaled position sizing.
                kelly_f = opp.get("kelly_fraction", 0.0)
                bet_frac = min(BET_FRACTION_MAX, max(BET_FRACTION, kelly_f))
            # Apply learned Kelly multiplier from adaptive learner
            learned_mult = adaptive_learner.get_kelly_multiplier(opp)
            bet_frac *= learned_mult

            # AGGRESSIVE: no asymmetric risk scaling — full size at all price levels

            if bet_frac <= 0:
                continue
            bankroll_slice_cents = int(balance * bet_frac)
            count = bankroll_slice_cents // order_price_cents
            if count < 1:
                if order_price_cents > balance:
                    log.info(
                        f"  Skipping {ticker}: insufficient balance for 1 contract "
                        f"({balance}c available, need {order_price_cents}c)"
                    )
                    continue
                count = 1
                log.info(
                    f"  Minimum-size override: {ticker} computed stake {bankroll_slice_cents}c "
                    f"buys 0 contracts at {order_price_cents}c, placing 1 contract instead."
                )

            # AGGRESSIVE: allow up to 25% of balance on a single trade
            max_loss_cents = int(balance * 0.25)
            if count * order_price_cents > max_loss_cents:
                count = max(1, max_loss_cents // order_price_cents)

            # AGGRESSIVE: skip LMSR price-impact reduction — accept slippage for larger positions

            cost_cents = count * order_price_cents
            potential_profit = count * (100 - order_price_cents)
            fee_rate = MAKER_FEE_RATE if POST_ONLY_ORDERS else TAKER_FEE_RATE
            estimated_fee = estimate_fee_dollars(count, order_price_cents, fee_rate)
            estimated_net_profit = max(0.0, (potential_profit / 100) - estimated_fee)
            log.info(
                f"  BETTING: {opp['side'].upper()} {ticker} | score={opp['score']} "
                f"(adj={opp.get('learned_adjustment', 0):+.0f}) "
                f"| edge={opp['net_edge_cents']:.2f}c | size={bet_frac:.1%} "
                f"(learned_mult={learned_mult:.2f}) "
                f"| event={event_key or '-'} "
                f"| quote {quoted_price_cents}c -> order {order_price_cents}c "
                f"| {count}x{order_price_cents}c = ${cost_cents/100:.2f} -> gross ${potential_profit/100:.2f} "
                f"| est fee ${estimated_fee:.2f} -> net ${estimated_net_profit:.2f}"
            )

            try:
                result = self.client.place_order(
                    ticker,
                    opp["side"],
                    count,
                    order_price_cents,
                    post_only=POST_ONLY_ORDERS,
                )
                order = result.get("order", {})
                reported_fee = extract_order_fees_dollars(order)
                self.total_estimated_fees += estimated_fee
                self.total_reported_fees += reported_fee
                log.info(
                    f"  Order placed: {order.get('order_id')} status={order.get('status')} "
                    f"| fee est ${estimated_fee:.2f}, reported ${reported_fee:.2f}"
                )

                trade = {
                    "time": datetime.now(timezone.utc).strftime("%I:%M %p"),
                    "ticker": ticker,
                    "title": opp["title"],
                    "side": opp["side"],
                    "count": count,
                    "price_cents": order_price_cents,
                    "quoted_price_cents": quoted_price_cents,
                    "cost": cost_cents / 100,
                    "potential_profit": potential_profit / 100,
                    "estimated_fee": estimated_fee,
                    "reported_fee": reported_fee,
                    "potential_profit_net": estimated_net_profit,
                    "fee_mode": "maker" if POST_ONLY_ORDERS else "taker",
                    "score": opp["score"],
                    "archetype": opp.get("archetype"),
                    "score_bucket": opp.get("score_bucket"),
                    "net_edge_cents": opp.get("net_edge_cents"),
                    "minutes_left": opp.get("minutes_left"),
                    "spread_cents": opp.get("spread_cents"),
                    "heuristic_prob": opp.get("heuristic_prob"),
                    "empirical_prob": opp.get("empirical_prob"),
                    "model_prob": opp.get("model_prob"),
                    "calibration_samples": opp.get("calibration_samples"),
                    "calibration_confidence": opp.get("calibration_confidence"),
                    "kelly_base": opp.get("kelly_base"),
                    "confidence_factor": opp.get("confidence_factor"),
                    "drawdown_factor": opp.get("drawdown_factor"),
                    "event_key": event_key,
                    "order_id": order.get("order_id"),
                    "status": order.get("status", "unknown"),
                    "created_epoch": time.time(),
                }
                self.trades.insert(0, trade)
                if len(self.trades) > 50:
                    self.trades = self.trades[:50]

                self.already_bet.add(ticker)
                if event_key:
                    self.event_trade_counts[event_key] = self.event_trade_counts.get(event_key, 0) + 1
                self.total_bets += 1
                bets_this_cycle += 1

                # Persist trade to DB
                self.db.save_trade(trade)
            except requests.HTTPError as e:
                details = ""
                status = e.response.status_code if e.response is not None else "?"
                if e.response is not None:
                    try:
                        payload = e.response.json()
                        details = str(payload)
                    except ValueError:
                        details = e.response.text[:400]
                log.error(f"  Order failed ({status}): {details or e}")
        return bets_this_cycle

    def _refresh_trade_statuses(self):
        if not self.client:
            return

        # "executed"/"filled" = order filled but market NOT yet settled. Keep polling.
        # Only resolve when API returns a true settlement status (won/lost) or
        # when settlement fields appear on the order object.
        settled_statuses = {"won", "win", "lost", "loss", "settled"}
        filled_statuses = {"filled", "executed"}
        cancelled_statuses = {"cancelled", "canceled", "expired", "rejected"}

        open_trades = [
            t for t in self.trades
            if t.get("order_id")
            and (
                not t.get("_outcome_recorded")
                or str(t.get("outcome", "")).lower() in {"", "pending"}
            )
        ]
        if not open_trades:
            return

        for trade in open_trades[:20]:
            order_id = trade.get("order_id")
            try:
                data = self.client.get_order(order_id)
                order = data.get("order", data)
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 404:
                    created_epoch = float(trade.get("created_epoch") or 0.0)
                    age_seconds = time.time() - created_epoch if created_epoch else ORDER_REFRESH_404_GRACE_SECONDS + 1
                    if age_seconds < ORDER_REFRESH_404_GRACE_SECONDS:
                        log.warning(
                            f"Order {order_id} refresh 404 after {int(age_seconds)}s; "
                            f"retrying until {ORDER_REFRESH_404_GRACE_SECONDS}s grace elapses."
                        )
                        continue
                    # Order no longer queryable for this account/environment; stop polling it.
                    trade["status"] = "not_found"
                    trade["_outcome_recorded"] = True
                    trade["outcome"] = "unknown"
                    trade["pnl_dollars"] = 0.0
                    log.warning(f"Order {order_id} not found (404); marking as not_found and skipping future refresh.")
                    self.db.update_trade_status(
                        order_id,
                        "not_found",
                        float(trade.get("reported_fee") or 0.0),
                        float(trade.get("potential_profit_net") or 0.0),
                        outcome="unknown",
                        pnl_dollars=0.0,
                        outcome_recorded=True,
                    )
                    continue
                log.warning(f"Could not refresh order {order_id}: {e}")
                continue
            except Exception as e:
                log.warning(f"Unexpected order refresh error for {order_id}: {e}")
                continue

            new_status = order.get("status", trade.get("status", "unknown"))
            old_status = trade.get("status", "unknown")
            if new_status != old_status:
                log.info(f"  Order update: {order_id} {old_status} -> {new_status}")
                trade["status"] = new_status

            # Debug: log ALL fields from API response to discover settlement fields
            if not trade.get("_outcome_recorded"):
                log.info(f"  Order poll {order_id[:12]}...: {dict(order)}")

            refreshed_fee = extract_order_fees_dollars(order)
            old_fee = float(trade.get("reported_fee") or 0.0)
            if refreshed_fee > old_fee:
                self.total_reported_fees += (refreshed_fee - old_fee)
                trade["reported_fee"] = refreshed_fee
                gross_profit = float(trade.get("potential_profit") or 0.0)
                trade["potential_profit_net"] = max(0.0, gross_profit - refreshed_fee)

            # Track trade outcomes for resolved orders
            new_lower = new_status.lower()
            if new_lower in cancelled_statuses and not trade.get("_outcome_recorded"):
                trade["_outcome_recorded"] = True
                trade["outcome"] = "cancelled"
                trade["pnl_dollars"] = 0.0
                self.history.record_trade_outcome(
                    order_id=order_id,
                    ticker=trade.get("ticker", ""),
                    title=trade.get("title", ""),
                    side=trade.get("side", ""),
                    count=trade.get("count", 0),
                    price_cents=trade.get("price_cents", 0),
                    cost_dollars=trade.get("cost", 0.0),
                    outcome="cancelled",
                    pnl_dollars=0.0,
                    fee_dollars=float(trade.get("reported_fee") or 0.0),
                    score=trade.get("score", 0),
                )
                self.db.update_trade_status(
                    order_id, new_status, float(trade.get("reported_fee") or 0.0),
                    float(trade.get("potential_profit_net") or 0.0),
                    outcome="cancelled", pnl_dollars=0.0, outcome_recorded=True,
                )
            elif (new_lower in settled_statuses or new_lower in filled_statuses) and (
                not trade.get("_outcome_recorded")
                or str(trade.get("outcome", "")).lower() in {"", "pending"}
            ):
                # Try to extract settlement info from the order object.
                # For filled/executed orders the market may not have settled yet —
                # in that case we just skip and keep polling next cycle.
                cost = float(trade.get("cost") or 0.0)
                count = int(trade.get("count") or 0)
                fee = float(trade.get("reported_fee") or trade.get("estimated_fee") or 0.0)

                settle_status = order.get("settlement_status")
                if settle_status is None:
                    settle_status = order.get("settled")
                if settle_status is None:
                    settle_status = order.get("outcome")
                if settle_status is None:
                    settle_status = order.get("result")
                if settle_status is None and new_lower in {"won", "win", "lost", "loss"}:
                    settle_status = new_lower

                won = None
                if isinstance(settle_status, bool):
                    won = settle_status
                elif isinstance(settle_status, (int, float)) and settle_status in {0, 1}:
                    won = bool(settle_status)
                elif isinstance(settle_status, str):
                    status_text = settle_status.strip().lower()
                    if status_text in {"won", "win", "yes", "true", "settled_yes", "resolved_yes"}:
                        won = True
                    elif status_text in {"lost", "loss", "no", "false", "settled_no", "resolved_no"}:
                        won = False

                # If order API didn't give settlement, try fetching market result
                if won is None and new_lower in filled_statuses:
                    ticker_str = trade.get("ticker", "")
                    if ticker_str:
                        try:
                            mkt_data = self.client.get_market(ticker_str)
                            mkt = mkt_data.get("market", mkt_data)
                            mkt_result = mkt.get("result")
                            mkt_status = (mkt.get("status") or "").lower()
                            log.info(f"  Market poll {ticker_str}: status={mkt_status}, result={mkt_result}")
                            if mkt_result is not None and mkt_result != "":
                                trade_side = trade.get("side", "").lower()
                                mkt_result_lower = str(mkt_result).lower()
                                if mkt_result_lower in {"yes", "true", "1"}:
                                    won = (trade_side == "yes")
                                elif mkt_result_lower in {"no", "false", "0"}:
                                    won = (trade_side == "no")
                                elif mkt_result_lower in {"all_yes"}:
                                    won = (trade_side == "yes")
                                elif mkt_result_lower in {"all_no"}:
                                    won = (trade_side == "no")
                        except Exception as e:
                            log.debug(f"  Market fetch failed for {ticker_str}: {e}")

                if won is not None:
                    if won:
                        pnl = (count * 1.0) - cost - fee
                        self.wins += 1
                        trade["_outcome_recorded"] = True
                        trade["outcome"] = "win"
                        trade["pnl_dollars"] = pnl
                        self.history.record_trade_outcome(
                            order_id=order_id, ticker=trade.get("ticker", ""),
                            title=trade.get("title", ""),
                            side=trade.get("side", ""), count=count,
                            price_cents=trade.get("price_cents", 0),
                            cost_dollars=cost, outcome="win", pnl_dollars=pnl,
                            fee_dollars=fee, score=trade.get("score", 0))
                    else:
                        pnl = -cost - fee
                        self.losses += 1
                        trade["_outcome_recorded"] = True
                        trade["outcome"] = "loss"
                        trade["pnl_dollars"] = pnl
                        self.history.record_trade_outcome(
                            order_id=order_id, ticker=trade.get("ticker", ""),
                            title=trade.get("title", ""),
                            side=trade.get("side", ""), count=count,
                            price_cents=trade.get("price_cents", 0),
                            cost_dollars=cost, outcome="loss", pnl_dollars=pnl,
                            fee_dollars=fee, score=trade.get("score", 0))
                    self.db.update_trade_status(
                        order_id, new_status, fee,
                        float(trade.get("potential_profit_net") or 0.0),
                        outcome=trade["outcome"], pnl_dollars=trade["pnl_dollars"],
                        outcome_recorded=True,
                    )
                    # Feed outcome to adaptive learner
                    adaptive_learner.record(trade, trade["outcome"], trade["pnl_dollars"])
                    self._save_learner_state()
                else:
                    # No settlement info yet — market hasn't resolved.
                    # For filled/executed orders this is normal; just keep polling.
                    # Do NOT overwrite DB with "pending" every cycle.
                    pass
            elif new_status != old_status:
                # Status changed but not yet resolved — persist the update
                self.db.update_trade_status(
                    order_id, new_status, float(trade.get("reported_fee") or 0.0),
                    float(trade.get("potential_profit_net") or 0.0),
                )

    def run_loop(self):
        self.running = True
        self.paused = False
        self._stop_event.clear()
        self._pause_event.clear()
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                self.paused = True
                try:
                    self.run_one_cycle(trading_enabled=False)
                except Exception as e:
                    log.error(f"Monitor cycle error: {e}")
                log.info(f"Paused monitoring sleep {PAUSED_LOOP_INTERVAL_SECONDS}s...")
                self._stop_event.wait(PAUSED_LOOP_INTERVAL_SECONDS)
                continue

            self.paused = False
            try:
                self.run_one_cycle()
            except Exception as e:
                log.error(f"Cycle error: {e}")
            slept = 0
            log.info(f"Sleeping {LOOP_INTERVAL_SECONDS}s...")
            while slept < LOOP_INTERVAL_SECONDS and not self._stop_event.is_set() and not self._pause_event.is_set():
                self._stop_event.wait(1)
                slept += 1
        self.running = False
        self.paused = False
        self._pause_event.clear()
        log.info("Bot stopped.")

    def stop(self):
        self._stop_event.set()
        self.paused = False
        self._pause_event.clear()

    def full_reset(self):
        """Wipe all in-memory and persisted state. Starts completely fresh."""
        was_running = self.running
        if was_running:
            self.stop()

        # Clear database
        self.db.reset_all()

        # Reset in-memory counters
        live_balance = 0
        if self.client:
            try:
                live_balance = self.client.get_balance()
            except Exception:
                pass
        self.starting_balance = live_balance
        self.current_balance = live_balance
        self.pnl = 0
        self.wins = 0
        self.losses = 0
        self.total_bets = 0
        self.total_estimated_fees = 0.0
        self.total_reported_fees = 0.0
        self.opportunities = []
        self.trades = []
        self.crypto_15m_payload = {"cards": [], "updated_at": None}
        self._crypto_15m_history_cache = {}
        self.already_bet = set()
        self.event_trade_counts = {}
        self._open_crypto_tickers = set()
        self.last_cycle = None
        self.running = False
        self.paused = False
        self._stop_event.clear()
        self._pause_event.clear()

        # Reset history tracker
        self.history = HistoryTracker()

        # Reset adaptive learner
        adaptive_learner.reset()

        # Clear logs
        self.log_capture.clear()

        log.info(f"Full reset complete. Balance: ${live_balance / 100:.2f}. All history cleared.")

    def pause(self):
        if not self.running or self.paused:
            return
        self.paused = True
        self._pause_event.set()
        log.info("Pause requested. Bot will halt before the next cycle.")

    def resume(self):
        if not self.running or not self.paused:
            return
        self.paused = False
        self._pause_event.clear()
        log.info("Resume requested. Bot will continue scanning/trading.")

    def get_state(self) -> dict:
        analytics = self.history.get_analytics_payload()
        return {
            "running": self.running,
            "paused": self.paused,
            "account_name": self.account_name,
            "starting_balance": self.starting_balance,
            "current_balance": self.current_balance,
            "pnl": self.pnl,
            "wins": analytics.get("total_wins", self.wins),
            "losses": analytics.get("total_losses", self.losses),
            "total_bets": self.total_bets,
            "total_estimated_fees": self.total_estimated_fees,
            "total_reported_fees": self.total_reported_fees,
            "post_only": POST_ONLY_ORDERS,
            "last_cycle": self.last_cycle,
            "profit_factor": analytics.get("profit_factor", 0.0),
            "roi_pct": analytics.get("roi_pct", 0.0),
            "max_drawdown_cents": analytics.get("max_drawdown_cents", 0),
            "max_drawdown_pct": analytics.get("max_drawdown_pct", 0.0),
            "expectancy_dollars": analytics.get("expectancy_dollars", 0.0),
            "stop_loss_enabled": STOP_LOSS_ENABLED,
            "stop_loss_cents": STOP_LOSS_CENTS,
            "stop_loss_crypto_enabled": STOP_LOSS_CRYPTO_ENABLED,
            "max_concurrent_crypto": MAX_CONCURRENT_CRYPTO,
            "open_crypto_positions": self._count_open_crypto_positions(),
            "learner": adaptive_learner.get_stats_summary(),
        }


# ── Account Loading ──────────────────────────────────────────────────────────

def load_accounts() -> list[dict]:
    accounts = []
    for i in range(1, 10):
        api_key = os.getenv(f"KALSHI_ACCOUNT_{i}_API_KEY")
        if not api_key: break
        accounts.append({
            "name": os.getenv(f"KALSHI_ACCOUNT_{i}_NAME", f"Account {i}"),
            "api_key": api_key,
            "private_key_path": os.getenv(f"KALSHI_ACCOUNT_{i}_PRIVATE_KEY_PATH", f"./kalshi_private_key_{i}.pem"),
        })
    if not accounts:
        api_key = os.getenv("KALSHI_API_KEY")
        if api_key:
            accounts.append({
                "name": "Default", "api_key": api_key,
                "private_key_path": os.getenv("KALSHI_PRIVATE_KEY_PATH", "./kalshi_private_key.pem"),
            })
    return accounts


def pick_account(accounts: list[dict]) -> dict | None:
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--account" and i < len(sys.argv):
            name = sys.argv[i + 1] if i + 1 <= len(sys.argv) else None
            if name:
                for acc in accounts:
                    if acc["name"].lower() == name.lower(): return acc
                log.error(f"Account '{name}' not found.")
                return None
        if arg.startswith("--account="):
            name = arg.split("=", 1)[1]
            for acc in accounts:
                if acc["name"].lower() == name.lower(): return acc
            log.error(f"Account '{name}' not found.")
            return None
    if len(accounts) == 1: return accounts[0]
    print("\nAvailable accounts:")
    for i, acc in enumerate(accounts, 1): print(f"  {i}. {acc['name']}")
    print()
    while True:
        try:
            choice = input(f"Select account (1-{len(accounts)}): ").strip()
            idx = int(choice) - 1
            if 0 <= idx < len(accounts): return accounts[idx]
        except (ValueError, EOFError): pass
        print(f"  Please enter a number 1-{len(accounts)}")


# ── CLI Main ─────────────────────────────────────────────────────────────────

def main():
    env = os.getenv("KALSHI_ENV", "demo").lower()
    accounts = load_accounts()
    if not accounts:
        log.error("No accounts configured.")
        return

    account = pick_account(accounts)
    if not account: return

    base_url = BASE_URLS.get(env)
    if not base_url:
        log.error(f"Invalid KALSHI_ENV='{env}'.")
        return

    engine = BotEngine()
    if not engine.connect(account, base_url):
        return

    if STRATEGY_MODE == "reset":
        log.info(
            f"Strategy(reset): fixed size={BET_FRACTION:.0%} | close<={MAX_CLOSE_MINUTES}m "
            f"(min {RESET_MIN_MINUTES_LEFT:.0f}m) | edge>={max(MIN_NET_EDGE_CENTS, RESET_MIN_NET_EDGE_CENTS):.1f}c "
            f"| price {SIMPLE_MIN_PRICE:.0%}-{SIMPLE_MAX_PRICE:.0%} | min vol={SIMPLE_MIN_VOLUME} "
            f"| spread<={SIMPLE_MAX_SPREAD_CENTS}c | odds {MIN_ODDS:.0%}-{MAX_ODDS:.0%} "
            f"(crypto>={MIN_CRYPTO_ODDS:.0%}) | post_only={POST_ONLY_ORDERS} "
            f"| max {MAX_BETS_PER_CYCLE} bets/cycle | event cap={MAX_TRADES_PER_EVENT}"
        )
    else:
        log.info(
            f"Strategy(calibrated): score>={MIN_SCORE} | edge>={MIN_NET_EDGE_CENTS:.1f}c "
            f"(sports>={MIN_SPORTS_NET_EDGE_CENTS:.1f}c) "
            f"| odds {MIN_ODDS:.0%}-{MAX_ODDS:.0%} (crypto >= {MIN_CRYPTO_ODDS:.0%}) "
            f"| basketball NBA Q{MIN_NBA_PERIOD_TO_BET}+ / NCAAB H{MIN_NCAAB_PERIOD_TO_BET}+ "
            f"| Kelly {BET_FRACTION:.0%}-{BET_FRACTION_MAX:.0%} "
            f"(no_data={KELLY_NO_DATA_FACTOR:.2f}, min={KELLY_MIN_FACTOR:.2f}) "
            f"| cal n>={CALIBRATION_MIN_SAMPLES} blend={CALIBRATION_BLEND_SAMPLES} "
            f"| post_only={POST_ONLY_ORDERS} | max {MAX_BETS_PER_CYCLE} bets/cycle "
            f"| dd {DRAWDOWN_SOFT_PCT:.0%}->{DRAWDOWN_HARD_PCT:.0%} min {DRAWDOWN_MIN_FACTOR:.2f} "
            f"| event cap={MAX_TRADES_PER_EVENT} | {MAX_CLOSE_MINUTES}min window"
        )

    try:
        engine.run_loop()
    except KeyboardInterrupt:
        _binance_feed.stop()
        engine.stop()
        log.info("Shutting down.")


if __name__ == "__main__":
    main()
