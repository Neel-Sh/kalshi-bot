"""Favourite-side resting bids on 15-minute crypto markets.

At each entry minute, rest a bid at the favourite side's current bid.
Two fill assumptions bracket reality:
  optimistic  - filled immediately at the bid
  adverse     - filled only if a later minute's ask comes down to our bid
                (i.e. only when the market moves against us); else no trade

    python research/backtest_crypto_maker.py research/data/KXBTC15M.json
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

BANDS = [(0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 0.97), (0.60, 0.90), (0.55, 0.95)]


def main(path):
    mk = json.load(open(path))["markets"]
    res = defaultdict(lambda: defaultdict(list))  # (band, minute-group) -> fill model -> pnl list
    for m in mk:
        y = 1.0 if m["result"] == "yes" else 0.0
        cs = [c for c in m["candles"] if 0.0 < c[1] < c[2] < 1.0]
        for i, (ts, yb, ya, _v) in enumerate(cs):
            minute = int(round((ts - m["open"]) / 60))
            if minute not in (2, 5, 8, 11):
                continue
            if ya - yb > 0.03:
                continue
            fav_yes = (yb + ya) / 2 >= 0.5
            bid = yb if fav_yes else 1 - ya
            win = y if fav_yes else 1 - y
            later_asks = [(c[2] if fav_yes else 1 - c[1]) for c in cs[i + 1:]]
            for lo, hi in BANDS:
                if lo <= bid < hi:
                    res[(lo, hi, minute)]["optimistic"].append(win - bid)
                    if any(a <= bid + 1e-9 for a in later_asks):
                        res[(lo, hi, minute)]["adverse"].append(win - bid)
                    res[(lo, hi, "all")]["optimistic"].append(win - bid)
                    if any(a <= bid + 1e-9 for a in later_asks):
                        res[(lo, hi, "all")]["adverse"].append(win - bid)

    def row(x):
        if len(x) < 2:
            return "n=0"
        mu = sum(x) / len(x)
        sd = math.sqrt(sum((v - mu) ** 2 for v in x) / (len(x) - 1))
        return f"n={len(x):<5} {mu * 100:+6.2f}c/contract  z={mu / (sd / math.sqrt(len(x))):+.2f}"

    for key in sorted(res, key=lambda k: (k[0], k[1], str(k[2]))):
        r = res[key]
        print(f"bid {key[0]:.2f}-{key[1]:.2f} min {str(key[2]):>3}:  optimistic {row(r['optimistic']):<40} adverse-only {row(r['adverse'])}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "research/data/KXBTC15M.json")
