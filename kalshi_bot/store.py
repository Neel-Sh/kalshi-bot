"""SQLite persistence: orders, positions, predictions (for calibration), equity."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, ts REAL, mode TEXT, strategy TEXT, ticker TEXT, event TEXT, title TEXT,
    side TEXT, price REAL, count REAL, filled REAL DEFAULT 0, fee REAL DEFAULT 0,
    status TEXT, model_prob REAL, market_mid REAL, edge REAL, expires REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    ticker TEXT, side TEXT, mode TEXT, strategy TEXT, event TEXT, title TEXT,
    count REAL, cost REAL, fees REAL, model_prob REAL, opened REAL, close_ts REAL,
    last_mid REAL, status TEXT DEFAULT 'open', result TEXT, pnl REAL, closed REAL,
    PRIMARY KEY (ticker, side, mode)
);
CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, strategy TEXT, ticker TEXT, event TEXT,
    close_ts REAL, model_prob REAL, market_mid REAL, outcome REAL
);
CREATE INDEX IF NOT EXISTS predictions_ticker ON predictions(ticker);
CREATE TABLE IF NOT EXISTS equity (ts REAL, mode TEXT, cash REAL, equity REAL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, mode TEXT, strategy TEXT, ticker TEXT, event TEXT,
    side TEXT, price REAL, count REAL, close_ts REAL,
    mark_5m REAL, mark_1h REAL, last_mark REAL, result TEXT
);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            for table in ("orders", "positions", "fills"):   # added in v2.1
                cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({table})")]
                if "category" not in cols:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN category TEXT")
            self.db.commit()

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql: str, args: tuple = ()) -> None:
        with self.lock:
            self.db.execute(sql, args)
            self.db.commit()

    # -- kv -----------------------------------------------------------------
    def get(self, k: str, default=None):
        r = self.q("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r[0]["v"]) if r else default

    def set(self, k: str, v) -> None:
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    # -- orders -------------------------------------------------------------
    def add_order(self, o: dict) -> None:
        cols = ("id", "ts", "mode", "strategy", "ticker", "event", "title", "side", "price", "count",
                "filled", "fee", "status", "model_prob", "market_mid", "edge", "expires", "note", "category")
        self.x(f"INSERT OR REPLACE INTO orders({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
               tuple(o.get(c) for c in cols))

    def open_orders(self, mode: str) -> list[dict]:
        return self.q("SELECT * FROM orders WHERE mode=? AND status='resting'", (mode,))

    def update_order(self, oid: str, **kw) -> None:
        sets = ",".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE orders SET {sets} WHERE id=?", (*kw.values(), oid))

    # -- positions ----------------------------------------------------------
    def add_fill(self, mode: str, o: dict, count: float, price: float, fee: float, close_ts: float) -> None:
        cat = o.get("category") or o["strategy"]
        self.x("INSERT INTO fills(ts,mode,strategy,ticker,event,side,price,count,close_ts,category) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)",
               (time.time(), mode, o["strategy"], o["ticker"], o["event"], o["side"], price, count, close_ts, cat))
        r = self.q("SELECT * FROM positions WHERE ticker=? AND side=? AND mode=?", (o["ticker"], o["side"], mode))
        if r and r[0]["status"] == "open":
            self.x("UPDATE positions SET count=count+?, cost=cost+?, fees=fees+? WHERE ticker=? AND side=? AND mode=?",
                   (count, count * price, fee, o["ticker"], o["side"], mode))
        else:
            self.x("INSERT OR REPLACE INTO positions(ticker,side,mode,strategy,event,title,count,cost,fees,"
                   "model_prob,opened,close_ts,last_mid,status,category) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)",
                   (o["ticker"], o["side"], mode, o["strategy"], o["event"], o["title"], count, count * price,
                    fee, o.get("model_prob"), time.time(), close_ts, price, cat))

    # -- fill quality -------------------------------------------------------------
    def fills_to_mark(self, mode: str, limit: int = 12) -> list[dict]:
        """Unsettled fills with a mark due, or within 15 minutes of closing (so the
        last quote before close is captured), oldest first."""
        now = time.time()
        return self.q(
            "SELECT * FROM fills WHERE mode=? AND result IS NULL AND ("
            " (mark_5m IS NULL AND ts < ?) OR (mark_1h IS NULL AND ts < ?) OR close_ts < ? + 900"
            " OR last_mark IS NULL) ORDER BY ts LIMIT ?",
            (mode, now - 300, now - 3600, now, limit))

    def update_fill(self, fid: int, **kw) -> None:
        sets = ",".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE fills SET {sets} WHERE id=?", (*kw.values(), fid))

    def all_fills(self, mode: str) -> list[dict]:
        return self.q("SELECT * FROM fills WHERE mode=?", (mode,))

    def order_outcomes(self, mode: str) -> list[dict]:
        return self.q("SELECT strategy, price, status, filled FROM orders WHERE mode=? AND status!='resting'", (mode,))

    def category_results(self, mode: str) -> dict[str, dict]:
        """Settled results per category: contracts, total pnl, sum of squared per-contract pnl."""
        out: dict[str, dict] = {}
        for r in self.q("SELECT COALESCE(category, strategy) cat, count, pnl FROM positions "
                        "WHERE mode=? AND status='settled'", (mode,)):
            a = out.setdefault(r["cat"], {"n": 0.0, "pnl": 0.0, "bets": 0, "wins": 0})
            a["n"] += r["count"]; a["pnl"] += r["pnl"] or 0.0; a["bets"] += 1; a["wins"] += 1 if (r["pnl"] or 0) > 0 else 0
        return out

    def open_positions(self, mode: str) -> list[dict]:
        return self.q("SELECT * FROM positions WHERE mode=? AND status='open'", (mode,))

    def settle_position(self, mode: str, ticker: str, side: str, result: str) -> float:
        r = self.q("SELECT * FROM positions WHERE ticker=? AND side=? AND mode=?", (ticker, side, mode))[0]
        payout = r["count"] if result == side else 0.0
        pnl = payout - r["cost"] - r["fees"]
        self.x("UPDATE positions SET status='settled', result=?, pnl=?, closed=? WHERE ticker=? AND side=? AND mode=?",
               (result, pnl, time.time(), ticker, side, mode))
        return pnl

    # -- predictions ----------------------------------------------------------
    def log_prediction(self, strategy: str, ticker: str, event: str, close_ts: float,
                       model_prob: float, market_mid: float, min_gap: float = 900) -> None:
        r = self.q("SELECT MAX(ts) t FROM predictions WHERE ticker=? AND strategy=?", (ticker, strategy))
        if r and r[0]["t"] and time.time() - r[0]["t"] < min_gap:
            return
        self.x("INSERT INTO predictions(ts,strategy,ticker,event,close_ts,model_prob,market_mid) VALUES(?,?,?,?,?,?,?)",
               (time.time(), strategy, ticker, event, close_ts, model_prob, market_mid))

    def unresolved_prediction_tickers(self, limit: int = 40) -> list[str]:
        rows = self.q("SELECT DISTINCT ticker FROM predictions WHERE outcome IS NULL AND close_ts < ? LIMIT ?",
                      (time.time() - 120, limit))
        return [r["ticker"] for r in rows]

    def resolve_predictions(self, ticker: str, outcome: float) -> None:
        self.x("UPDATE predictions SET outcome=? WHERE ticker=?", (outcome, ticker))

    def calibration(self) -> list[dict]:
        """Brier score of model vs. market per strategy, on resolved predictions."""
        return self.q(
            "SELECT strategy, COUNT(*) n, AVG((model_prob-outcome)*(model_prob-outcome)) brier_model, "
            "AVG((market_mid-outcome)*(market_mid-outcome)) brier_market "
            "FROM predictions WHERE outcome IS NOT NULL GROUP BY strategy")

    # -- equity ---------------------------------------------------------------
    def log_equity(self, mode: str, cash: float, equity: float) -> None:
        self.x("INSERT INTO equity VALUES(?,?,?,?)", (time.time(), mode, cash, equity))

    def equity_curve(self, mode: str, limit: int = 2000) -> list[dict]:
        rows = self.q("SELECT ts, cash, equity FROM equity WHERE mode=? ORDER BY ts DESC LIMIT ?", (mode, limit))
        return rows[::-1]
