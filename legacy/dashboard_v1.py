"""
Kalshi Bot — Web Dashboard
Run with: python dashboard.py
Open: http://localhost:5050
"""

import os
import threading

from flask import Flask, jsonify, render_template, request
from dotenv import load_dotenv

from bot import (
    BASE_URLS,
    BET_FRACTION,
    BET_FRACTION_MAX,
    BotEngine,
    CALIBRATION_BLEND_SAMPLES,
    CALIBRATION_MIN_SAMPLES,
    DRAWDOWN_HARD_PCT,
    DRAWDOWN_MIN_FACTOR,
    DRAWDOWN_SOFT_PCT,
    EDGE_SAFETY_BUFFER_CENTS,
    KELLY_MIN_FACTOR,
    KELLY_NO_DATA_FACTOR,
    LOOP_INTERVAL_SECONDS,
    MARKET_PAGE_LIMIT,
    MAX_BETS_PER_CYCLE,
    MAX_CLOSE_MINUTES,
    MAX_CONCURRENT_CRYPTO,
    MAX_CRYPTO_MINUTES_LEFT_15M,
    MAX_CRYPTO_SCORE,
    MAX_MARKETS_SCAN,
    MAX_MODEL_EDGE_CENTS,
    MAX_ODDS,
    MAX_SPREAD_CENTS,
    MAKER_FEE_RATE,
    MIN_CRYPTO_BUFFER_PCT,
    MIN_CRYPTO_ODDS,
    MIN_CRYPTO_SCORE,
    MIN_ODDS,
    MIN_NET_EDGE_CENTS,
    MIN_SCORE,
    POST_ONLY_ORDERS,
    STOP_LOSS_ENABLED,
    STOP_LOSS_CENTS,
    STRATEGY_MODE,
    TAKER_FEE_RATE,
    adaptive_learner,
    load_accounts,
    log,
)

load_dotenv()

app = Flask(__name__)

# ── Shared State ─────────────────────────────────────────────────────────────

engine = BotEngine()
bot_thread: threading.Thread | None = None
accounts = load_accounts()
env = os.getenv("KALSHI_ENV", "demo").lower()
base_url = BASE_URLS.get(env, BASE_URLS["prod"])


def _find_account(account_name: str | None):
    if account_name:
        for acc in accounts:
            if acc["name"].lower() == account_name.lower():
                return acc
    if accounts:
        return accounts[0]
    return None


# ── Pages ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "dashboard.html",
        accounts=accounts,
        env=env,
        strategy={
            "mode": STRATEGY_MODE,
            "bet_fraction": BET_FRACTION,
            "bet_fraction_max": BET_FRACTION_MAX,
            "max_close_minutes": MAX_CLOSE_MINUTES,
            "max_bets_per_cycle": MAX_BETS_PER_CYCLE,
            "loop_interval_seconds": LOOP_INTERVAL_SECONDS,
            "min_score": MIN_SCORE,
            "min_crypto_score": MIN_CRYPTO_SCORE,
            "max_crypto_score": MAX_CRYPTO_SCORE,
            "min_crypto_odds": MIN_CRYPTO_ODDS,
            "min_net_edge_cents": MIN_NET_EDGE_CENTS,
            "edge_safety_buffer_cents": EDGE_SAFETY_BUFFER_CENTS,
            "max_model_edge_cents": MAX_MODEL_EDGE_CENTS,
            "min_odds": MIN_ODDS,
            "max_odds": MAX_ODDS,
            "max_spread_cents": MAX_SPREAD_CENTS,
            "min_crypto_buffer_pct": MIN_CRYPTO_BUFFER_PCT,
            "calibration_min_samples": CALIBRATION_MIN_SAMPLES,
            "calibration_blend_samples": CALIBRATION_BLEND_SAMPLES,
            "kelly_no_data_factor": KELLY_NO_DATA_FACTOR,
            "kelly_min_factor": KELLY_MIN_FACTOR,
            "drawdown_soft_pct": DRAWDOWN_SOFT_PCT,
            "drawdown_hard_pct": DRAWDOWN_HARD_PCT,
            "drawdown_min_factor": DRAWDOWN_MIN_FACTOR,
            "market_page_limit": MARKET_PAGE_LIMIT,
            "max_markets_scan": MAX_MARKETS_SCAN,
            "post_only": POST_ONLY_ORDERS,
            "maker_fee_rate": MAKER_FEE_RATE,
            "taker_fee_rate": TAKER_FEE_RATE,
            "max_concurrent_crypto": MAX_CONCURRENT_CRYPTO,
            "max_crypto_minutes_left_15m": MAX_CRYPTO_MINUTES_LEFT_15M,
            "stop_loss_enabled": STOP_LOSS_ENABLED,
            "stop_loss_cents": STOP_LOSS_CENTS,
        },
    )


# ── API Endpoints ────────────────────────────────────────────────────────────

@app.route("/api/status")
def api_status():
    state = engine.get_state()
    return jsonify(state)


@app.route("/api/opportunities")
def api_opportunities():
    return jsonify(engine.opportunities)


@app.route("/api/crypto15m")
def api_crypto15m():
    return jsonify(engine.crypto_15m_payload)


@app.route("/api/trades")
def api_trades():
    return jsonify(engine.trades)


@app.route("/api/logs")
def api_logs():
    return jsonify(engine.log_capture.get_lines())


@app.route("/api/history")
def api_history():
    return jsonify(engine.history.get_history_payload())


@app.route("/api/analytics")
def api_analytics():
    return jsonify(engine.history.get_analytics_payload())


@app.route("/api/learner")
def api_learner():
    return jsonify(adaptive_learner.get_stats_summary())


@app.route("/api/accounts")
def api_accounts():
    return jsonify([{"name": a["name"]} for a in accounts])


@app.route("/api/start", methods=["POST"])
def api_start():
    global bot_thread

    if engine.running and engine.paused:
        engine.resume()
        return jsonify({"ok": True, "resumed": True})
    if engine.running:
        return jsonify({"ok": False, "error": "Bot is already running"})

    data = request.get_json(silent=True) or {}
    account_name = data.get("account")

    account = _find_account(account_name)
    if not account:
        return jsonify({"ok": False, "error": "No accounts configured"})

    # Connect if needed or switching accounts
    if not engine.client or engine.account_name.lower() != account["name"].lower():
        if not engine.connect(account, base_url):
            return jsonify({"ok": False, "error": "Failed to connect"})

    bot_thread = threading.Thread(target=engine.run_loop, daemon=True)
    bot_thread.start()
    return jsonify({"ok": True})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    if engine.running:
        return jsonify({"ok": False, "error": "Bot loop is active. Pause or wait for automatic updates."})

    data = request.get_json(silent=True) or {}
    account_name = data.get("account")
    account = _find_account(account_name)
    if not account:
        return jsonify({"ok": False, "error": "No accounts configured"})

    # Connect if needed or account changed.
    if not engine.client or engine.account_name.lower() != account["name"].lower():
        if not engine.connect(account, base_url):
            return jsonify({"ok": False, "error": "Failed to connect"})

    try:
        engine.run_one_cycle(trading_enabled=False)
    except Exception as e:
        log.error(f"Sync failed: {e}")
        return jsonify({"ok": False, "error": "Failed to sync data"})
    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def api_pause():
    if not engine.running:
        return jsonify({"ok": False, "error": "Bot is not running"})
    if engine.paused:
        return jsonify({"ok": True})
    engine.pause()
    return jsonify({"ok": True})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    if not engine.running:
        return jsonify({"ok": False, "error": "Bot is not running. Use Start to begin."})
    if not engine.paused:
        return jsonify({"ok": False, "error": "Bot is already running"})
    engine.resume()
    return jsonify({"ok": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    if not engine.running:
        return jsonify({"ok": False, "error": "Bot is not running"})
    engine.stop()
    return jsonify({"ok": True})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """Full reset: wipe all trades, history, calibration data, and counters."""
    data = request.get_json(silent=True) or {}
    if not data.get("confirm"):
        return jsonify({"ok": False, "error": "Must confirm reset"})
    engine.full_reset()
    return jsonify({"ok": True})


# ── Run ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n  Kalshi Bot Dashboard")
    print("  http://localhost:5050")
    print(f"  Environment: {env}")
    print(f"  Accounts: {', '.join(a['name'] for a in accounts)}\n")
    app.run(host="0.0.0.0", port=5050, debug=False)
