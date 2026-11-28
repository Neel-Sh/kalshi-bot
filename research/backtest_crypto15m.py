"""Backtest on settled Kalshi 15-minute crypto markets.

Answers three questions with real data:
  1. Is the market itself calibrated? (bucket the mid price vs. realised outcome)
  2. Does a volatility fair-value model beat the market after fees as a TAKER?
  3. What would resting MAKER quotes at the bid have earned (upper bound: assumes fill)?

    python research/backtest_crypto15m.py research/data/KXBTC15M.json
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

TAKER = 0.07


def phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def fee(p: float, rate: float = TAKER) -> float:
    """Per-contract fee in dollars (un-rounded; rounding hurts small orders more)."""
    return rate * p * (1 - p)


def realized_vol_per_sec(spot: dict, t_min: int, lookback: int) -> float | None:
    rets = []
    for k in range(lookback):
        a, b = spot.get(t_min - 60 * (k + 1)), spot.get(t_min - 60 * k)
        if a and b:
            rets.append(math.log(b / a))
    if len(rets) < lookback * 0.7:
        return None
    var = sum(r * r for r in rets) / len(rets)
    return math.sqrt(var / 60.0)


def model_prob(s: float, k: float, sigma_sec: float, tau: float) -> float:
    # Settlement = mean of the last 60s -> variance of a Brownian average.
    tau_eff = (tau - 60.0) + 20.0 if tau > 60 else max(tau, 1.0) / 3.0
    sd = sigma_sec * math.sqrt(max(tau_eff, 1.0))
    if sd <= 0:
        return 1.0 if s >= k else 0.0
    return phi(math.log(s / k) / sd)


def main(path: str) -> None:
    d = json.load(open(path))
    spot = {int(k): v for k, v in d["spot"].items()}
    mk = d["markets"]
    print(f"{len(mk)} markets, yes rate {sum(m['result']=='yes' for m in mk)/len(mk):.3f}")

    calib = defaultdict(lambda: [0, 0.0, 0.0])        # bucket -> n, sum mid, sum outcome
    model_cal = defaultdict(lambda: [0, 0.0, 0.0])
    brier_mkt = brier_mod = 0.0
    nb = 0
    taker = defaultdict(lambda: [0, 0.0, 0.0])        # (threshold, vol_lb) -> n, pnl, cost
    taker_by_min = defaultdict(lambda: [0, 0.0, 0.0])
    maker = defaultdict(lambda: [0, 0.0, 0.0])        # price bucket of favourite -> n, pnl, cost
    fav_take = defaultdict(lambda: [0, 0.0, 0.0])

    for m in mk:
        y = 1.0 if m["result"] == "yes" else 0.0
        traded = set()
        for (end_ts, yb, ya, _vol) in m["candles"]:
            tau = m["close"] - end_ts
            if tau < 30 or tau > 840:
                continue
            if not (0.0 < yb < ya < 1.0) or ya - yb > 0.05:
                continue
            mid = (yb + ya) / 2
            minute = int(round((end_ts - m["open"]) / 60))
            s = spot.get(end_ts - 60)  # coinbase candle starting 60s earlier closes at end_ts
            if not s:
                continue

            b = min(int(mid * 10), 9)
            if minute in (3, 6, 9, 12):
                c = calib[(minute, b)]
                c[0] += 1; c[1] += mid; c[2] += y

            # favourite-side economics, sampled once per market at minute 8
            if minute == 8:
                fav_yes = mid >= 0.5
                fav_bid = yb if fav_yes else 1 - ya
                fav_ask = ya if fav_yes else 1 - yb
                win = y if fav_yes else 1 - y
                fb = min(int(fav_ask * 10), 9)
                mm = maker[fb]; mm[0] += 1; mm[1] += win - fav_bid; mm[2] += fav_bid
                ft = fav_take[fb]; ft[0] += 1; ft[1] += win - fav_ask - fee(fav_ask); ft[2] += fav_ask

            for lb in (30, 60, 120):
                sig = realized_vol_per_sec(spot, end_ts - 60, lb)
                if sig is None:
                    continue
                p = model_prob(s, m["strike"], sig, tau)
                if lb == 60:
                    brier_mkt += (mid - y) ** 2; brier_mod += (p - y) ** 2; nb += 1
                    mc = model_cal[min(int(p * 10), 9)]
                    mc[0] += 1; mc[1] += p; mc[2] += y
                for thr in (0.03, 0.05, 0.08, 0.12):
                    key = (thr, lb)
                    if (key, m["ticker"]) in traded:
                        continue
                    edge_yes = p - ya - fee(ya)
                    edge_no = (1 - p) - (1 - yb) - fee(1 - yb)
                    if edge_yes > thr and 0.10 <= ya <= 0.90:
                        pnl, cost = y - ya - fee(ya), ya
                    elif edge_no > thr and 0.10 <= 1 - yb <= 0.90:
                        pnl, cost = (1 - y) - (1 - yb) - fee(1 - yb), 1 - yb
                    else:
                        continue
                    traded.add((key, m["ticker"]))
                    t = taker[key]; t[0] += 1; t[1] += pnl; t[2] += cost
                    if key == (0.05, 60):
                        tm = taker_by_min[minute]; tm[0] += 1; tm[1] += pnl; tm[2] += cost

    print("\n1) MARKET CALIBRATION  (minute, bucket): n  avg_mid  realised  diff")
    for key in sorted(calib):
        n, sm, sy = calib[key]
        if n >= 15:
            print(f"   min{key[0]:>2} {key[1]*10:>2}-{key[1]*10+10:<3}c  n={n:<4} mid={sm/n:.3f} real={sy/n:.3f} diff={sy/n-sm/n:+.3f}")

    print(f"\n   Brier (lower=better) over {nb} obs: market={brier_mkt/max(nb,1):.4f}  model(60m vol)={brier_mod/max(nb,1):.4f}")
    print("   MODEL CALIBRATION bucket: n  avg_p  realised")
    for b in sorted(model_cal):
        n, sp, sy = model_cal[b]
        print(f"   {b*10:>2}-{b*10+10:<3}%  n={n:<5} p={sp/n:.3f} real={sy/n:.3f}")

    print("\n2) TAKER vs MODEL (one entry per market, after 7% quadratic fee)")
    print("   thr   vol_lb  trades  pnl/contract  ROI     t-stat-ish")
    for key in sorted(taker):
        n, pnl, cost = taker[key]
        if n:
            avg = pnl / n
            se = 0.5 / math.sqrt(n)
            print(f"   {key[0]:.2f}  {key[1]:>4}m   {n:<6}  {avg*100:+6.2f}c      {pnl/cost*100:+5.1f}%  {avg/se:+.2f}")
    print("   by minute (thr .05, 60m vol):")
    for mn in sorted(taker_by_min):
        n, pnl, cost = taker_by_min[mn]
        print(f"     min{mn:>2} n={n:<4} {pnl/n*100:+6.2f}c/contract")

    print("\n3) FAVOURITE SIDE at minute 8, by favourite ask bucket")
    print("   bucket   n    maker@bid(if filled)   taker@ask(after fee)")
    for b in sorted(maker):
        n, pnl, cost = maker[b]
        n2, pnl2, cost2 = fav_take[b]
        print(f"   {b*10:>2}-{b*10+10:<3}c  {n:<4} {pnl/n*100:+6.2f}c ({pnl/cost*100:+5.1f}%)       {pnl2/n2*100:+6.2f}c ({pnl2/cost2*100:+5.1f}%)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "research/data/KXBTC15M.json")
