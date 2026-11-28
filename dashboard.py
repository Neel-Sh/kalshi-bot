"""Kalshi bot v2 -- web dashboard.

    python dashboard.py      then open http://localhost:5050

The dashboard owns one Engine. Start/Stop control the trading loop; in paper
mode (the default) nothing is ever sent to Kalshi.
"""
from __future__ import annotations

import logging
import threading

from flask import Flask, jsonify, request, send_from_directory

from kalshi_bot.config import Config, load_accounts
from kalshi_bot.engine import Engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True  # pick up dashboard.html edits without a restart
cfg = Config()
accounts = load_accounts()
engine = Engine(cfg, accounts[0] if (cfg.mode == "live" and accounts) else None)
thread: threading.Thread | None = None
lock = threading.Lock()


@app.route("/")
def index():
    # Served as a plain file: the page has no server-side variables, and its
    # JavaScript template literals would collide with Jinja's {{ }} syntax.
    resp = send_from_directory(app.template_folder, "dashboard.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/state")
def api_state():
    return jsonify(engine.state())


@app.route("/api/start", methods=["POST"])
def api_start():
    global thread
    with lock:
        if engine.running:
            engine.paused = False
            return jsonify(ok=True)
        thread = threading.Thread(target=engine.run, daemon=True)
        thread.start()
    return jsonify(ok=True)


@app.route("/api/pause", methods=["POST"])
def api_pause():
    """Stop opening new positions; keep managing and settling existing ones."""
    engine.paused = True
    return jsonify(ok=True)


@app.route("/api/stop", methods=["POST"])
def api_stop():
    engine.stop(cancel_orders=True)
    return jsonify(ok=True)


@app.route("/api/scan", methods=["POST"])
def api_scan():
    """One read-only cycle: refresh signals without placing anything."""
    if engine.running:
        return jsonify(ok=False, error="Engine is running; it scans on its own.")
    try:
        engine._slow_ts = 0
        engine.cycle(trade=False)
    except Exception as e:
        return jsonify(ok=False, error=str(e))
    return jsonify(ok=True)


@app.route("/api/reset_paper", methods=["POST"])
def api_reset_paper():
    if engine.mode != "paper" or engine.running:
        return jsonify(ok=False, error="Only available in paper mode while stopped.")
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify(ok=False, error="confirm required")
    for t in ("orders", "positions", "equity", "fills"):
        engine.store.x(f"DELETE FROM {t} WHERE mode='paper'")
    engine.store.set("paper_cash", cfg.paper_bankroll)
    engine.store.set("peak_paper", cfg.paper_bankroll)
    engine.store.set("daystart_paper", {})
    return jsonify(ok=True)


if __name__ == "__main__":
    print(f"\n  Kalshi bot dashboard  http://localhost:5050   mode={cfg.mode} env={cfg.env}\n")
    app.run(host="127.0.0.1", port=5050, debug=False)
