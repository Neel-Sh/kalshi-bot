"""Offline unit tests: no network, no API key.  Run with:  python -m pytest -q"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kalshi_bot.broker import PaperBroker  # noqa: E402
from kalshi_bot.config import Config  # noqa: E402
from kalshi_bot.fees import order_fee  # noqa: E402
from kalshi_bot.market import Market  # noqa: E402
from kalshi_bot.models import bracket_prob, crypto_prob_above, kelly_fraction  # noqa: E402
from kalshi_bot.risk import RiskManager  # noqa: E402
from kalshi_bot.store import Store  # noqa: E402
from kalshi_bot.strategies import favorite_entry  # noqa: E402


def mk(bid="0.9000", ask="0.9200", ticker="KXHIGHNY-26NOV28-B58.5", status="active", result="", hours=20):
    close = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"ticker": ticker, "event_ticker": "KXHIGHNY-26NOV28", "title": "t", "status": status, "result": result,
            "yes_bid_dollars": bid, "yes_ask_dollars": ask, "yes_bid_size_fp": "50.00", "yes_ask_size_fp": "40.00",
            "close_time": close, "strike_type": "between", "floor_strike": 58, "cap_strike": 59,
            "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}], "exchange_index": 0}


class FakeClient:
    def __init__(self, market_json):
        self.m, self.prints = market_json, []

    def market(self, ticker):
        return Market.from_json(self.m)

    def trades(self, ticker, min_ts=None, limit=200):
        return self.prints


def test_fees_round_up_per_order():
    assert order_fee(1, 0.95) == 0.01                 # 0.33c nominal -> a full cent
    assert order_fee(100, 0.50) == 1.75
    assert order_fee(10, 0.50, maker=True) == 0.0      # resting orders are free on quadratic series
    assert order_fee(100, 0.50, maker=True, fee_type="quadratic_with_maker_fees") == 0.44


def test_market_parsing_and_no_side():
    m = Market.from_json(mk("0.0600", "0.0800"))
    assert m.bid("no") == 0.92 and m.ask("no") == 0.94
    assert abs(m.spread - 0.02) < 1e-9 and m.two_sided
    assert m.series == "KXHIGHNY"


def test_bracket_probabilities_sum_to_one():
    mu, sd = 57.3, 2.0
    parts = [bracket_prob(mu, sd, "less", None, 54)]
    parts += [bracket_prob(mu, sd, "between", lo, lo + 1) for lo in (54, 56, 58, 60)]
    parts.append(bracket_prob(mu, sd, "greater", 61, None))
    assert abs(sum(parts) - 1.0) < 1e-9
    assert max(parts) == parts[2]                       # 56-57 bracket holds the mean


def test_crypto_model_sanity():
    assert abs(crypto_prob_above(100, 100, 0.0005, 600) - 0.5) < 1e-9
    assert crypto_prob_above(101, 100, 0.0005, 600) > 0.7
    assert crypto_prob_above(101, 100, 0.0005, 30) > crypto_prob_above(101, 100, 0.0005, 600)


def test_kelly():
    assert abs(kelly_fraction(0.92, 0.90) - 0.2) < 1e-9
    assert kelly_fraction(0.50, 0.60) == 0.0


def test_favorite_entry_picks_the_favoured_side(tmp_path):
    cfg = Config()
    s = favorite_entry(cfg, Market.from_json(mk("0.0600", "0.0800")), "weather", "quadratic", 1.0)
    assert s and s.side == "no" and s.price == 0.92 and s.maker
    # longshot-only book (favourite above the cap) and maker-fee series are skipped
    assert favorite_entry(cfg, Market.from_json(mk("0.0100", "0.0200")), "weather", "quadratic", 1.0) is None
    assert favorite_entry(cfg, Market.from_json(mk("0.0600", "0.0800")), "w", "quadratic_with_maker_fees", 1.0) is None


def test_risk_caps_and_halts():
    cfg = Config()
    r = RiskManager(cfg)
    s = favorite_entry(cfg, Market.from_json(mk("0.0600", "0.0800")), "weather", "quadratic", 1.0)
    z = r.size(s, equity=25.0, cash=25.0, event_exposure=0.0, total_exposure=0.0, open_events=0, new_event=True)
    assert z and 1 <= z.count and z.cost <= cfg.max_event_fraction * 25.0 + 1e-9
    assert r.size(s, 25.0, 25.0, event_exposure=2.0, total_exposure=2.0, open_events=1, new_event=False) is None
    assert r.size(s, 25.0, 25.0, 0.0, total_exposure=15.0, open_events=3, new_event=True) is None
    assert s.tier == "low"
    hi = favorite_entry(cfg, Market.from_json(mk("0.3500", "0.3700")), "weather", "quadratic", 1.0)
    assert hi.side == "no" and hi.tier == "high"
    assert not r.check_account(equity=14.0, peak=25.0, day_start=25.0) and "drawdown" in r.halt_reason
    assert not r.check_account(equity=21.0, peak=22.0, day_start=25.0) and "daily" in r.halt_reason
    assert r.check_account(equity=25.0, peak=25.0, day_start=25.0)


def test_paper_maker_fill_needs_a_trade_through_then_settles(tmp_path):
    cfg = Config()
    cfg.paper_bankroll = 25.0
    store = Store(str(tmp_path / "t.db"))
    mj = mk("0.0600", "0.0800")
    client = FakeClient(mj)
    b = PaperBroker(cfg, client, store)
    s = favorite_entry(cfg, Market.from_json(mj), "weather", "quadratic", 1.0)
    z = RiskManager(cfg).size(s, 25.0, 25.0, 0.0, 0.0, 0, True)
    assert b.place(z)
    assert b.cash() == 25.0 - z.count * 0.92 and b.equity() == 25.0   # cash reserved, nothing spent

    future = (datetime.now(timezone.utc) + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    client.prints = [{"created_time": future, "yes_price_dollars": "0.0800", "no_price_dollars": "0.9200"}]
    assert b.sync() == []                                # a print AT our price does not fill us
    client.prints = [{"created_time": future, "yes_price_dollars": "0.0900", "no_price_dollars": "0.9100"}]
    assert len(b.sync()) == 1                            # a print THROUGH our price does
    pos = store.open_positions("paper")
    assert len(pos) == 1 and pos[0]["count"] == z.count and pos[0]["fees"] == 0.0

    store.x("UPDATE positions SET close_ts=?", (time.time() - 10,))
    client.m = mk("0.0000", "0.0100", status="finalized", result="no")
    (p, pnl), = b.settle()
    assert abs(pnl - z.count * 0.08) < 1e-9
    assert abs(b.equity() - (25.0 + z.count * 0.08)) < 1e-9


def test_paper_losing_position(tmp_path):
    cfg = Config()
    store = Store(str(tmp_path / "t.db"))
    mj = mk("0.0600", "0.0800")
    client = FakeClient(mj)
    b = PaperBroker(cfg, client, store)
    s = favorite_entry(cfg, Market.from_json(mj), "weather", "quadratic", 1.0)
    z = RiskManager(cfg).size(s, 25.0, 25.0, 0.0, 0.0, 0, True)
    b.place(z)
    client.m = mk("0.0700", "0.0800")                    # ask for NO comes down to our bid
    client.m["yes_bid_dollars"] = "0.0800"; client.m["yes_ask_dollars"] = "0.0900"
    assert len(b.sync()) == 1
    store.x("UPDATE positions SET close_ts=?", (time.time() - 10,))
    client.m = mk("0.9900", "1.0000", status="finalized", result="yes")
    (_, pnl), = b.settle()
    assert abs(pnl + z.count * 0.92) < 1e-9


def test_fill_is_logged_for_quality_tracking(tmp_path):
    cfg = Config()
    store = Store(str(tmp_path / "t.db"))
    mj = mk("0.0600", "0.0800")
    client = FakeClient(mj)
    b = PaperBroker(cfg, client, store)
    s = favorite_entry(cfg, Market.from_json(mj), "weather", "quadratic", 1.0)
    b.place(RiskManager(cfg).size(s, 25.0, 25.0, 0.0, 0.0, 0, True))
    client.m = dict(mj, yes_bid_dollars="0.0800", yes_ask_dollars="0.0900")
    assert len(b.sync()) == 1
    (f,) = store.all_fills("paper")
    assert f["side"] == "no" and f["price"] == 0.92 and f["mark_5m"] is None
    store.update_fill(f["id"], ts=time.time() - 400)
    assert [x["id"] for x in store.fills_to_mark("paper")] == [f["id"]]


def _engine(tmp_path, mode="paper"):
    from kalshi_bot.engine import Engine
    cfg = Config()
    cfg.mode, cfg.db_path, cfg.paper_bankroll = "paper", str(tmp_path / "e.db"), 25.0
    e = Engine(cfg)
    e.mode = mode          # allocation rules differ between paper and live
    return e


def _settle(store, mode, cat, n, pnl_each):
    for i in range(n):
        store.x("INSERT INTO positions(ticker,side,mode,strategy,event,title,count,cost,fees,status,pnl,category) "
                "VALUES(?,?,?,?,?,?,1,0.8,0,'settled',?,?)", (f"{cat}-{i}", "no", mode, "universe", f"E{i}", "t", pnl_each, cat))


def test_allocation_starts_from_priors_and_caps_any_one_category(tmp_path):
    e = _engine(tmp_path)
    a = e.allocate(25.0)
    assert a["weather"]["share"] > a["financials"]["share"] > 0
    assert a["weather"]["share"] <= e.cfg.alloc_max_share
    assert a["crypto15m"]["exploring"] and a["crypto15m"]["share"] == 0.06     # paper keeps it alive, small
    assert abs(a["weather"]["budget"] - a["weather"]["share"] * 0.60 * 25.0) < 0.01


def test_allocation_follows_results_and_cuts_losers_in_live(tmp_path):
    e = _engine(tmp_path, mode="live")
    before = e.allocate(25.0)
    assert not before["crypto15m"]["active"] and before["crypto15m"]["budget"] == 0   # negative prior: no real money
    _settle(e.store, "live", "financials", 80, -0.10)      # a category that keeps losing
    _settle(e.store, "live", "economics", 80, +0.06)       # and one that keeps winning
    after = e.allocate(25.0)
    assert not after["financials"]["active"] and after["financials"]["budget"] == 0
    assert after["economics"]["share"] > before["economics"]["share"]
    assert after["economics"]["edge"] > 0.03


def test_universe_lists_only_fee_free_recurring_families():
    from kalshi_bot.universe import FAMILIES, PRIOR_EDGE
    cats = {f["category"] for f in FAMILIES}
    assert cats <= set(PRIOR_EDGE) and len(FAMILIES) > 30
    assert len({f["series"] for f in FAMILIES}) == len(FAMILIES)
