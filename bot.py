"""Kalshi bot v2 -- command line entry point.

    python bot.py                 # run the loop (paper mode unless TRADING_MODE=live)
    python bot.py --once          # one scan cycle, print what it would do, exit
    python bot.py --report        # print account + calibration summary
    python bot.py --account Main  # pick an account from .env (live mode)

Paper mode needs no API key: it reads public market data and simulates fills.
"""
from __future__ import annotations

import argparse
import logging
import sys

from kalshi_bot.config import Config, load_accounts
from kalshi_bot.engine import Engine


def pick_account(name: str | None) -> dict | None:
    accounts = load_accounts()
    if not accounts:
        return None
    if name:
        for a in accounts:
            if a["name"].lower() == name.lower():
                return a
        sys.exit(f"Account '{name}' not found in .env")
    return accounts[0]


def report(e: Engine) -> None:
    s = e.state()
    print(f"\nmode={s['mode']}  cash=${s['cash']:.2f}  equity=${s['equity']:.2f}  "
          f"realized=${s['realized_pnl']:+.2f}  settled trades={s['trades']} (wins {s['wins']})")
    if s["positions"]:
        print("\nopen positions:")
        for p in s["positions"]:
            print(f"  {p['side'].upper():<3} {p['ticker']:<32} x{p['count']:g} cost ${p['cost']:.2f}")
    if s["orders"]:
        print("\nresting orders:")
        for o in s["orders"]:
            print(f"  {o['side'].upper():<3} {o['ticker']:<32} x{o['count']:g} @ {o['price']:.3f}  edge {o['edge']:+.3f}")
    if s["signals"]:
        print("\ncurrent signals:")
        for g in s["signals"][:15]:
            print(f"  {g['strategy']:<9} {g['side'].upper():<3} {g['ticker']:<32} @ {g['price']:.3f} "
                  f"p={g['prob']:.3f} edge={g['edge']:+.3f}  {g['note']}")
    fq = [r for r in s.get("fill_quality", []) if r["orders"] or r["fills"]]
    if fq:
        c = lambda v: "   n/a" if v is None else f"{v * 100:+5.1f}c"  # noqa: E731
        print("\nfill quality (price move after our fills; negative = we are being picked off):")
        for r in fq:
            rate = "n/a" if r["fill_rate"] is None else f"{r['fill_rate'] * 100:.0f}%"
            print(f"  {r['tier']:<12} orders={r['orders']:<4} filled={rate:<5} +5m {c(r['markout_5m'])}  "
                  f"+1h {c(r['markout_1h'])}  close {c(r['closing_value'])}  "
                  f"settled={r['settled']:<4} pnl/contract {c(r['pnl_per_contract'])}")
    if s["calibration"]:
        print("\nmodel vs market (Brier score, lower is better):")
        for c in s["calibration"]:
            verdict = "model ahead" if c["brier_model"] < c["brier_market"] else "market ahead"
            print(f"  {c['strategy']:<10} n={c['n']:<6} model={c['brier_model']:.4f} "
                  f"market={c['brier_market']:.4f}  ({verdict})")
    print()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--report", action="store_true", help="print a summary and exit")
    ap.add_argument("--account", help="account name from .env")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    cfg = Config()
    account = pick_account(args.account) if cfg.mode == "live" else None
    engine = Engine(cfg, account)

    if args.report:
        report(engine)
        return
    if cfg.mode == "live":
        logging.getLogger("kalshi").warning(
            "LIVE MODE on %s as '%s': real orders will be placed.", cfg.env, account["name"])
    if args.once:
        engine.cycle()
        report(engine)
        engine.stop()
        return
    try:
        engine.run()
    except KeyboardInterrupt:
        engine.stop()
        print("\nstopped; resting orders cancelled.")


if __name__ == "__main__":
    main()
