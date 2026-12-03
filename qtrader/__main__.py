"""Command line (the desktop app does the same things: python -m qtrader.app).

  python -m qtrader backtest [--strategy rsi]          # portfolio backtest on the watchlist
  python -m qtrader compare                            # all strategies, in-sample vs out-of-sample
  python -m qtrader optimize --strategy rsi            # grid search, ranked on in-sample Sharpe
  python -m qtrader paper --once --dry-run             # show today's plan, place nothing
  python -m qtrader paper                              # run the live loop (paper unless LIVE enabled)
"""
import argparse
import logging
import os

import pandas as pd

from .backtest import compare, optimize, simulate
from .config import Settings
from .strategy import STRATEGIES, make_strategy

SPLIT = "2024-01-01"     # out-of-sample starts here
START = "2017-01-01"     # simulations start here (earlier data is warm-up)


def setup_logging(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(os.path.join(state_dir, "trader.log"), encoding="utf-8")])
    logging.getLogger("moomoo").setLevel(logging.WARNING)


def sim_kwargs(s):
    return dict(max_positions=s.max_positions, position_pct=s.max_position_pct, stop_loss_pct=s.stop_loss_pct,
                take_profit_pct=s.take_profit_pct, trailing_stop_pct=s.trailing_stop_pct,
                gap_skip_down=s.gap_skip_down, gap_skip_up=s.gap_skip_up, gap_exit_pct=s.gap_exit_pct,
                commission=s.commission_per_order, slippage_pct=s.slippage_pct)


def load_data(s):
    from .broker import MoomooBroker
    from .data import BarStore
    from .engine import Engine
    br = MoomooBroker(s)
    try:
        eng = Engine(s, br)
        codes = eng.universe()
        eng._check_quota(codes)
        return BarStore(br, os.path.join(s.state_dir, "bars")).get_many(codes)
    finally:
        br.close()


def main():
    p = argparse.ArgumentParser(prog="qtrader")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("backtest", "compare", "optimize"):
        c = sub.add_parser(name)
        c.add_argument("--strategy", choices=list(STRATEGIES))
        c.add_argument("--start", default=START)
        c.add_argument("--split", default=SPLIT)
    r = sub.add_parser("paper")
    r.add_argument("--once", action="store_true", help="one daily scan now (ignores time window)")
    r.add_argument("--dry-run", action="store_true", help="print the plan, place no orders")
    a = p.parse_args()

    s = Settings()
    setup_logging(s.state_dir)
    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 30)

    if a.cmd in ("backtest", "compare", "optimize"):
        if a.strategy:
            s.strategy = a.strategy
        data = load_data(s)
        kw = sim_kwargs(s)
        if a.cmd == "backtest":
            res = simulate(data, make_strategy(s), start=a.start, **kw)
            for k, v in res["metrics"].items():
                print(f"  {k:20s} {v}")
        elif a.cmd == "compare":
            print(compare(data, [cls() for cls in STRATEGIES.values()], a.split, a.start, **kw).to_string())
        else:
            df = optimize(data, STRATEGIES[s.strategy], a.split, a.start,
                          on_progress=lambda n, t: print(f"\r{n}/{t}", end=""), **kw)
            print()
            print(df.head(15).to_string())
        return

    from .broker import MoomooBroker
    from .engine import Engine
    br = MoomooBroker(s)
    try:
        eng = Engine(s, br)
        if a.once:
            plan = eng.run_once(force=True, dry_run=a.dry_run)
            print(pd.DataFrame(plan).to_string() if plan else "no orders today")
        else:
            eng.run_forever()
    finally:
        br.close()


if __name__ == "__main__":
    main()
