"""Walk-forward backtest on Kalshi daily-high temperature markets.

Two questions:
  A. Does a forecast-error model (global-model consensus + its own recent
     error distribution) beat the market as a taker after fees?
  B. Structural: what does simply buying each side earn by price bucket, as a
     taker at the ask and as a maker at the bid (upper bound: assumes the
     resting bid fills), and does the model help as a *filter*?

The model only sees forecasts issued about a day before the afternoon of D,
with bias/sigma fitted on earlier days only.

    python research/backtest_weather.py [decision_hour_utc]
"""
from __future__ import annotations

import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from kalshi_bot.models import bracket_prob  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "weather.json")
TAKER = 0.07
MIN_HISTORY = 15
SIGMA_FLOOR = 1.6
FAV_BANDS = [(0.50, 0.70), (0.70, 0.90), (0.90, 0.95), (0.95, 0.98), (0.98, 1.00), (0.50, 0.95), (0.50, 0.98), (0.70, 0.98), (0.90, 0.98)]


def fee(p):
    return TAKER * p * (1 - p)


def event_date(ev: str) -> str:
    return datetime.strptime(ev.rsplit("-", 1)[1], "%y%b%d").strftime("%Y-%m-%d")


def actual_high(markets):
    for m in markets:
        try:
            return float(m["expiration_value"])
        except (TypeError, ValueError):
            pass
    return None


def z(n, pnl, sq):
    if n < 2:
        return 0.0
    mean = pnl / n
    var = max(sq / n - mean * mean, 1e-9)
    return mean / math.sqrt(var / n)


class Acc:
    def __init__(self):
        self.n = 0; self.pnl = 0.0; self.cost = 0.0; self.sq = 0.0; self.wins = 0

    def add(self, pnl, cost, win):
        self.n += 1; self.pnl += pnl; self.cost += cost; self.sq += pnl * pnl; self.wins += int(win)

    def row(self):
        if not self.n:
            return "n=0"
        return (f"n={self.n:<5} win={self.wins / self.n * 100:3.0f}%  {self.pnl / self.n * 100:+6.2f}c/contract  "
                f"ROI {self.pnl / self.cost * 100:+6.1f}%  z={z(self.n, self.pnl, self.sq):+.2f}")


def main(decision_hour: int):
    data = json.load(open(DATA))
    err_all = defaultdict(list)
    taker_model = defaultdict(Acc)
    by_city = defaultdict(Acc)
    brier = {"market": 0.0, "model": 0.0, "blend": 0.0, "n": 0}
    struct_take = defaultdict(Acc)       # price bucket -> buy that side at ask
    struct_make = defaultdict(Acc)       # price bucket -> buy that side at bid (if filled)
    filt_make = defaultdict(Acc)         # (bucket, model agrees) -> maker
    rule = defaultdict(Acc)              # candidate live rules
    fav = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0]))  # band -> event -> [pnl, cost, n]

    for series, blob in data.items():
        fc = blob["forecasts"]
        evs = sorted(blob["events"], key=lambda e: event_date(e["event"]))
        hist = []
        for e in evs:
            day = event_date(e["event"])
            act = actual_high(e["markets"])
            f = fc.get(day, {})
            leads = [v["1"] for v in f.values() if "1" in v]
            if act is None or len(leads) < 2:
                continue
            cons = sum(leads) / len(leads)
            spread = max(leads) - min(leads)
            for model, v in f.items():
                if "1" in v:
                    err_all[model].append(act - v["1"])
            err_all["consensus"].append(act - cons)

            if len(hist) >= MIN_HISTORY:
                errs = [a - c for c, a in hist[-45:]]
                bias = sum(errs) / len(errs)
                sd = math.sqrt(sum((x - bias) ** 2 for x in errs) / (len(errs) - 1))
                sd = max(SIGMA_FLOOR, math.sqrt(sd * sd + (spread / 2.5) ** 2))
                mu = cons + bias
                dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                t_dec = int(dt.timestamp()) + decision_hour * 3600
                for m in e["markets"]:
                    p = bracket_prob(mu, sd, m["strike_type"], m.get("floor"), m.get("cap"))
                    if p is None:
                        continue
                    c = [k for k in m["candles"] if abs(k[0] - t_dec) <= 3600]
                    if not c:
                        continue
                    _, yb, ya = min(c, key=lambda k: abs(k[0] - t_dec))
                    if not (0 < yb < ya < 1) or ya - yb > 0.10:
                        continue
                    y = 1.0 if m["result"] == "yes" else 0.0
                    mid = (yb + ya) / 2
                    blend = 0.5 * p + 0.5 * mid
                    brier["market"] += (mid - y) ** 2
                    brier["model"] += (p - y) ** 2
                    brier["blend"] += (blend - y) ** 2
                    brier["n"] += 1

                    # A. model as taker
                    for kind, q in (("model", p), ("blend", blend)):
                        for thr in (0.03, 0.06, 0.10):
                            ey = q - ya - fee(ya)
                            en = (1 - q) - (1 - yb) - fee(1 - yb)
                            if ey > thr and ey >= en:
                                px, win = ya, y
                            elif en > thr:
                                px, win = 1 - yb, 1 - y
                            else:
                                continue
                            taker_model[(kind, thr)].add(win - px - fee(px), px, win)
                            if (kind, thr) == ("blend", 0.06):
                                by_city[series].add(win - px - fee(px), px, win)

                    # B. structural, both sides
                    for side, bid, ask, win, q in (("yes", yb, ya, y, p), ("no", 1 - ya, 1 - yb, 1 - y, 1 - p)):
                        b = min(int(ask * 10), 9)
                        struct_take[(side, b)].add(win - ask - fee(ask), ask, win)
                        struct_make[(side, b)].add(win - bid, bid, win)
                        agrees = q >= bid + 0.03
                        filt_make[(b, agrees)].add(win - bid, bid, win)
                        # C. favourite rule: rest a bid on any side priced in a band, no model
                        for lo, hi in FAV_BANDS:
                            if lo <= bid < hi:
                                for kind, px_ in (("maker", bid), ("taker", ask)):
                                    cell = fav[(lo, hi, kind)][e["event"]]
                                    cell[0] += win - px_ - (fee(px_) if kind == "taker" else 0.0)
                                    cell[1] += px_; cell[2] += 1
                        # candidate rules: maker bid one tick over the bid, model must agree
                        px = min(bid + 0.01, ask - 0.01) if ask - bid > 0.011 else bid
                        for lo, hi, need in ((0.55, 0.92, 0.00), (0.55, 0.92, 0.04), (0.55, 0.92, 0.08),
                                             (0.15, 0.92, 0.06), (0.70, 0.95, 0.03)):
                            bq = 0.5 * q + 0.5 * (bid + ask) / 2
                            if lo <= px <= hi and bq - px >= need and q - px >= need:
                                rule[(lo, hi, need)].add(win - px, px, win)
            hist.append((cons, act))

    print(f"decision time: {decision_hour:02d}:00 UTC on the market's date")
    print("FORECAST ERROR (actual - day-ahead forecast), deg F")
    for k, v in sorted(err_all.items()):
        n = len(v); b = sum(v) / n
        sd = math.sqrt(sum((x - b) ** 2 for x in v) / max(n - 1, 1))
        print(f"  {k:<16} n={n:<5} bias={b:+.2f} sd={sd:.2f} mae={sum(abs(x) for x in v) / n:.2f}")

    n = max(brier["n"], 1)
    print(f"\nBRIER over {brier['n']} bracket-quotes (lower is better): market={brier['market'] / n:.4f} "
          f"model={brier['model'] / n:.4f} blend={brier['blend'] / n:.4f}")

    print("\nA. MODEL AS TAKER (buy at ask when model edge > thr, hold to settlement, after fees)")
    for key in sorted(taker_model):
        print(f"  {key[0]:<6} thr {key[1]:.2f}  {taker_model[key].row()}")
    print("  blend thr .06 by city:")
    for k in sorted(by_city):
        print(f"    {k:<12} {by_city[k].row()}")

    print("\nB. STRUCTURAL: buy a side blindly, by that side's ask price")
    for side in ("yes", "no"):
        print(f"  side={side}")
        for b in range(10):
            t, mk = struct_take[(side, b)], struct_make[(side, b)]
            if t.n >= 10:
                print(f"    {b * 10:>2}-{b * 10 + 10:<3}c  taker: {t.row()}")
                print(f"             maker: {mk.row()}")
    print("\n  maker at bid, split by whether the model agrees (model prob >= bid + 3c)")
    for b in range(10):
        for ag in (True, False):
            a = filt_make[(b, ag)]
            if a.n >= 10:
                print(f"    {b * 10:>2}-{b * 10 + 10:<3}c agrees={str(ag):<5} {a.row()}")

    print("\nC. FAVOURITE RULE, no model: buy every side whose bid is in the band; z clustered by event-day")
    for lo, hi in FAV_BANDS:
        for kind in ("maker", "taker"):
            ev = fav[(lo, hi, kind)]
            if len(ev) < 5:
                continue
            pnls = [v[0] for v in ev.values()]
            cost = sum(v[1] for v in ev.values()); nc = sum(v[2] for v in ev.values())
            mean = sum(pnls) / len(pnls)
            sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (len(pnls) - 1))
            zc = mean / (sd / math.sqrt(len(pnls))) if sd > 0 else 0.0
            worst = min(pnls)
            print(f"    bid {lo:.2f}-{hi:.2f} {kind}: events={len(ev):<4} contracts={nc:<5} "
                  f"ROI {sum(pnls) / cost * 100:+5.2f}%  per-contract {sum(pnls) / nc * 100:+5.2f}c  z={zc:+.2f}  worst event {worst * 100:+.0f}c")

    print("\n  CANDIDATE LIVE RULES (maker, one tick over bid, assumes fill)")
    for key in sorted(rule):
        print(f"    price {key[0]:.2f}-{key[1]:.2f}, edge>={key[2]:.2f}:  {rule[key].row()}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 3)
