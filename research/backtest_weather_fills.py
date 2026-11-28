"""Fill-realistic backtest of the favourite-side maker rule on temperature markets.

The earlier backtest assumed every resting bid fills at the bid. This one
replays the public trade tape: each hour (while the market is at least
MIN_HOURS from closing) it rests a bid at the favourite side's current bid, and
that bid only fills if a taker actually sold into it during the next hour.

Three fill rules, from generous to strict:
  touch    a taker trade prints at our price or better
  queue    at least QUEUE contracts trade at our price or better (we are behind others)
  through  a taker trade prints strictly better than our price (what paper mode uses)

For each it reports how often we fill, what filled bets earned to settlement,
the mark one hour after the fill (did the price run away from us?), and what
the bets that never filled would have earned - the gap between those two is
adverse selection.

    python research/backtest_weather_fills.py [min_hours_left]
"""
from __future__ import annotations

import bisect
import json
import math
import os
import sys
from collections import defaultdict

DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
BANDS = [("low risk 80-95c", 0.80, 0.95), ("high risk 50-80c", 0.50, 0.80), ("all 50-95c", 0.50, 0.95),
         ("50-60c", 0.50, 0.60), ("60-70c", 0.60, 0.70), ("70-80c", 0.70, 0.80),
         ("80-90c", 0.80, 0.90), ("90-95c", 0.90, 0.95)]
QUEUE = 100.0
MAX_SPREAD = 0.10
EPS = 1e-9


class Acc:
    """Per-contract results, with z clustered by event-day."""

    def __init__(self):
        self.ev = defaultdict(lambda: [0.0, 0.0, 0])
        self.wins = 0
        self.mark = []

    def add(self, event, pnl, cost, win, mark=None):
        c = self.ev[event]
        c[0] += pnl; c[1] += cost; c[2] += 1
        self.wins += int(win)
        if mark is not None:
            self.mark.append(mark)

    @property
    def n(self):
        return sum(c[2] for c in self.ev.values())

    def row(self):
        n = self.n
        if n < 5:
            return f"n={n}"
        pnls = [c[0] for c in self.ev.values()]
        cost = sum(c[1] for c in self.ev.values())
        mean = sum(pnls) / len(pnls)
        sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / max(len(pnls) - 1, 1))
        z = mean / (sd / math.sqrt(len(pnls))) if sd > 0 else 0.0
        mk = f"  1h-mark {sum(self.mark) / len(self.mark) * 100:+5.2f}c" if self.mark else ""
        return (f"n={n:<5} win={self.wins / n * 100:3.0f}% avg px={cost / n * 100:4.1f}c  "
                f"{sum(pnls) / n * 100:+6.2f}c/contract  ROI {sum(pnls) / cost * 100:+6.2f}%  z={z:+.2f}{mk}")


def side_quotes(yb, ya, side):
    return (yb, ya) if side == "yes" else (1 - ya, 1 - yb)


def main(min_hours: float) -> None:
    weather = json.load(open(os.path.join(DIR, "weather.json")))
    res = {b[0]: defaultdict(Acc) for b in BANDS}
    elig = {b[0]: 0 for b in BANDS}
    n_series = 0
    for series, blob in weather.items():
        path = os.path.join(DIR, f"trades_{series}.json")
        if not os.path.exists(path):
            continue
        n_series += 1
        trades = json.load(open(path))
        for e in blob["events"]:
            for m in e["markets"]:
                tr = trades.get(m["ticker"]) or []
                t_times = [t[0] for t in tr]
                cs = [c for c in m["candles"] if 0 < c[1] < c[2] < 1 and c[2] - c[1] <= MAX_SPREAD]
                if not cs:
                    continue
                y = 1.0 if m["result"] == "yes" else 0.0
                for name, lo, hi in BANDS:
                    # One position per market: the first side to qualify owns the campaign.
                    filled = {"touch": None, "queue": None, "through": None}
                    first = None                      # (side, price) of the first eligible bid
                    for i, (t, yb, ya) in enumerate(cs):
                        if (m["close"] - t) / 3600.0 < min_hours:
                            break
                        pick = None
                        for side in ("yes", "no"):
                            bid, _ask = side_quotes(yb, ya, side)
                            if lo <= bid < hi + EPS:
                                pick = (side, bid)
                                break
                        if not pick:
                            continue
                        if first is None:
                            first = pick
                        side, price = pick
                        t_end = cs[i + 1][0] if i + 1 < len(cs) else t + 3600
                        vol = 0.0
                        for k in range(bisect.bisect_right(t_times, t), bisect.bisect_right(t_times, t_end)):
                            ts_, yp, cnt, taker_yes = tr[k]
                            # A resting YES bid is hit by a taker buying NO, and vice versa.
                            if (side == "yes") == bool(taker_yes):
                                continue
                            px = yp if side == "yes" else 1 - yp
                            if px > price + EPS:
                                continue
                            vol += cnt
                            if filled["touch"] is None:
                                filled["touch"] = (side, price, ts_)
                            if filled["queue"] is None and vol >= QUEUE:
                                filled["queue"] = (side, price, ts_)
                            if filled["through"] is None and px < price - EPS:
                                filled["through"] = (side, price, ts_)
                        if all(filled.values()):
                            break
                    if first is None:
                        continue
                    elig[name] += 1
                    side0, p0 = first
                    win0 = y if side0 == "yes" else 1 - y
                    res[name]["always"].add(e["event"], win0 - p0, p0, win0)
                    for mode, f in filled.items():
                        if f is None:
                            res[name][f"miss:{mode}"].add(e["event"], win0 - p0, p0, win0)
                            continue
                        side, price, ts_ = f
                        win = y if side == "yes" else 1 - y
                        later = [c for c in cs if c[0] >= ts_ + 3600]
                        mark = None
                        if later:
                            b, a = side_quotes(later[0][1], later[0][2], side)
                            mark = (b + a) / 2 - price
                        res[name][mode].add(e["event"], win - price, price, win, mark)

    print(f"{n_series} cities with trade data; entries stop {min_hours:g}h before close; queue rule = {QUEUE:g} contracts\n")
    for name, _lo, _hi in BANDS:
        r = res[name]
        print(f"{name}   ({elig[name]} markets where a bid qualified)")
        print(f"  assumed (always filled at first bid)  {r['always'].row()}")
        for mode in ("touch", "queue", "through"):
            rate = r[mode].n / max(elig[name], 1) * 100
            print(f"  {mode:<7} filled {rate:3.0f}%                    {r[mode].row()}")
            print(f"          never filled (would have made)  {r['miss:' + mode].row()}")
        print()


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 13.0)
