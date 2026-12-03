import json
import os
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from qtrader.backtest import evaluate, optimize, simulate, synthetic_bars, trade_stats
from qtrader.config import Settings
from qtrader.engine import ET, Engine, target_qty
from qtrader.notify import Notifier
from qtrader.risk import RiskManager
from qtrader.engine import read_universe_file
from qtrader.strategy import STRATEGIES, Breakout, Momentum, MultiFactor, RsiReversion, SmaCross, Strategy, make_strategy

ALL = [RsiReversion(trend=50), SmaCross(fast=5, slow=20), Momentum(lookback=40, trend=30), Breakout(entry=20, exit=10)]
ALL_PANEL = ALL + [MultiFactor(top=2)]


# ---------------- strategies ----------------
@pytest.mark.parametrize("strat", ALL, ids=lambda s: s.NAME)
def test_strategy_no_lookahead(strat):
    bars = synthetic_bars(400)
    full, part = strat.signals(bars), strat.signals(bars.iloc[:300])
    pd.testing.assert_series_equal(full.iloc[:300], part)
    pd.testing.assert_series_equal(strat.scores(bars).iloc[:300], strat.scores(bars.iloc[:300]))
    assert set(full.unique()) <= {0.0, 1.0}


def test_grids_are_valid():
    for cls in STRATEGIES.values():
        combos = list(cls.grid())
        assert combos and all(cls(**p) for p in combos)
    assert all(p["fast"] < p["slow"] for p in SmaCross.grid())


def test_make_strategy_with_params():
    s = Settings()
    s.strategy, s.params = "rsi", {"rsi": {"entry": 5}}
    st = make_strategy(s)
    assert isinstance(st, RsiReversion) and st.entry == 5 and st.n == 2
    with pytest.raises(ValueError):
        make_strategy("rsi", {"nope": 1})


# ---------------- portfolio backtest ----------------
def _universe(n=6, length=600):
    return {f"US.S{i}": synthetic_bars(length, seed=i) for i in range(n)}


@pytest.mark.parametrize("strat", ALL_PANEL, ids=lambda s: s.NAME)
def test_simulate_respects_limits(strat):
    res = simulate(_universe(), strat, cash=100_000, max_positions=3, position_pct=0.3)
    eq = res["equity"]
    assert eq.min() > 0 and len(eq) == 600
    tr = res["trades"]
    if len(tr):
        # never more than 3 overlapping positions
        events = sorted([(d, 1) for d in tr["entry_date"]] + [(d, -1) for d in tr["exit_date"]],
                        key=lambda x: (x[0], x[1]))
        live = peak = 0
        for _, e in events:
            live += e
            peak = max(peak, live)
        assert peak <= 3


def test_stop_loss_exits_and_cools_down():
    idx = pd.bdate_range("2024-01-01", periods=8)
    #               day0  day1  day2   day3  day4  day5  day6  day7
    close = np.array([100, 100, 100.0, 85.0, 86.0, 87.0, 88.0, 89.0])
    bars = pd.DataFrame({"open": close, "high": close, "low": close, "close": close}, index=idx)

    class Always(Strategy):  # always wants to hold
        NAME = "always"

        def signals(self, b):
            return pd.Series(1.0, index=b.index)

        def scores(self, b):
            return pd.Series(0.0, index=b.index)

    res = simulate({"US.X": bars}, Always(), cash=10_000, max_positions=1, position_pct=1.0,
                   stop_loss_pct=0.08, commission=0, slippage_pct=0)
    tr = res["trades"]
    assert len(tr) == 1 and tr["reason"].iloc[0] == "stop"     # bought day1 @100, stopped day3 @85
    assert tr["return"].iloc[0] == pytest.approx(-0.15)
    assert res["equity"].iloc[-1] == pytest.approx(8_500)    # no re-entry: signal never reset


def test_trade_stats():
    st = trade_stats([0.02, 0.01, -0.05, 0.03])
    assert st["win_rate"] == 0.75 and st["avg_loss"] == -0.05
    assert st["expectancy"] == pytest.approx(0.0025)
    assert trade_stats([])["win_rate"] is None


def test_optimize_ranks_by_in_sample_and_reports_oos():
    data = _universe(4, 700)
    df = optimize(data, Breakout, split="2024-06-01", max_positions=2, position_pct=0.5)
    assert len(df) == len(list(Breakout.grid()))
    assert df["is_sharpe"].is_monotonic_decreasing
    assert {"oos_cagr", "oos_sharpe", "oos_bench_cagr"} <= set(df.columns)
    row = evaluate(data, Breakout(), split="2024-06-01")
    assert row["strategy"] == "breakout"


# ---------------- risk ----------------
@pytest.fixture
def risk(tmp_path):
    s = Settings()
    s.kill_switch_file = str(tmp_path / "STOP")
    return RiskManager(s), s


def _chk(rm, **kw):
    base = dict(side="BUY", qty=10, price=100, current_qty=0, total_assets=10_000,
                day_start_assets=10_000, orders_today=0)
    return rm.check(**{**base, **kw})


def test_risk_rules(risk):
    rm, s = risk
    assert _chk(rm)[0]
    assert not _chk(rm, qty=30)[0]
    assert not _chk(rm, side="SELL", qty=5, current_qty=0)[0]
    assert not _chk(rm, orders_today=s.max_orders_per_day)[0]
    assert not _chk(rm, total_assets=9_600)[0]
    assert _chk(rm, side="SELL", qty=5, current_qty=10, total_assets=9_600)[0]
    assert not _chk(rm, invested_value=9_500)[0]
    open(s.kill_switch_file, "w").close()
    assert not _chk(rm)[0]


def test_target_qty():
    assert target_qty(1.0, 10_000, 0.2, 99) == 20


# ---------------- engine ----------------
class ScriptedStrategy(Strategy):
    """signal/score per code given explicitly."""
    NAME = "scripted"
    warmup = 5

    def __init__(self, table):
        super().__init__()
        self.table = table

    def label(self):
        return "scripted"

    def signals(self, bars):
        return pd.Series(float(self.table[bars.attrs["code"]][0]), index=bars.index)

    def scores(self, bars):
        return pd.Series(float(self.table[bars.attrs["code"]][1]), index=bars.index)

    def describe(self, bars):
        return "scripted"


class FakeBroker:
    def __init__(self, codes, held=None, prices=None, costs=None):
        self.codes, self.held, self.orders = codes, dict(held or {}), []
        self.prices = prices or {}
        self.costs = costs or {}
        self.status = {}      # order_id -> (status, dealt)
        self.cancelled = []
        self.calendar = {"2026-11-27": "MORNING", "2026-11-30": "WHOLE"}
        self.cash = 10_000.0

    def watchlist(self, group):
        return self.codes

    def kl_quota(self):
        return 0, 100, set()

    def trading_days(self, start, end):
        return self.calendar

    def daily_bars(self, code, start=None):
        bars = synthetic_bars(30)
        bars.attrs["code"] = code
        return bars

    def last_prices(self, codes):
        return {c: self.prices.get(c, 100.0) for c in codes}

    def total_assets(self):
        return 10_000.0

    def earnings_calendar(self, start, end):
        return [r for r in getattr(self, "upcoming", []) if start <= r[1] <= end]

    def quotes(self, codes):
        q = getattr(self, "q", {})
        return {c: {"last": 100.0, "open": 100.0, "prev_close": 100.0, "pre": 0.0, "after": 0.0, "overnight": 0.0,
                    **q.get(c, {})} for c in codes}

    def day_changes(self, codes):
        return {c: 0.004 for c in codes}

    def todays_orders(self):
        return pd.DataFrame([{"code": o[0], "trd_side": o[1], "qty": o[2], "dealt_qty": o[2], "dealt_avg_price": o[3],
                              "order_status": "FILLED_ALL", "remark": "qtrader"} for o in self.orders])

    def account_summary(self):
        return {"total_assets": 10_000.0, "cash": self.cash, "market_val": self.market_value()}

    def market_value(self):
        return sum(q * self.prices.get(c, 100.0) for c, q in self.held.items())

    def positions(self):
        return dict(self.held)

    def positions_table(self):
        return pd.DataFrame([{"code": c, "qty": q, "cost_price": self.costs.get(c, 100.0),
                              "nominal_price": self.prices.get(c, 100.0)} for c, q in self.held.items()])

    def place_limit(self, code, side, qty, price):
        oid = f"oid{len(self.orders) + 1}"
        self.orders.append((code, side, qty, round(price, 2)))
        self.status[oid] = ("SUBMITTED", 0)
        return oid

    def order_info(self, oid):
        st, dealt = self.status[oid]
        qty = self.orders[int(oid[3:]) - 1][2]
        return st, qty, dealt

    def cancel(self, oid):
        self.cancelled.append(oid)
        self.status[oid] = ("CANCELLED_PART" if self.status[oid][1] else "CANCELLED_ALL", self.status[oid][1])


def _engine(tmp_path, broker, table, **settings):
    s = Settings()
    s.watchlist, s.state_dir, s.kill_switch_file = "US", str(tmp_path), str(tmp_path / "STOP")
    s.universe_file = ""  # tests must not read the real universe.txt
    s.manage_only_own = False  # older tests: the program manages every position
    s.max_positions = 2
    for k, v in settings.items():
        setattr(s, k, v)
    return Engine(s, broker, ScriptedStrategy(table), notifier=Notifier(), request_pause=0)


NOW = datetime(2026, 11, 30, 10, 0, tzinfo=ET)  # Monday, normal session


def test_daily_scan_sells_keeps_and_buys_best(tmp_path):
    table = {"US.H1": (0, 0), "US.H2": (1, 0), "US.A": (1, 5), "US.B": (1, 1), "US.C": (1, 3)}
    br = FakeBroker(list(table), held={"US.H1": 5, "US.H2": 5})
    eng = _engine(tmp_path, br, table)
    eng.run_once(now_et=NOW)
    assert ("US.H1", "SELL", 5, 99.8) in br.orders
    assert [o[:3] for o in br.orders if o[1] == "BUY"] == [("US.B", "BUY", 20)]  # 1 slot, best score
    eng.run_once(now_et=NOW)
    assert len(br.orders) == 2  # once per day
    book = eng.load_book()
    assert {o["code"] for o in book["open_orders"]} == {"US.H1", "US.B"}


def test_dry_run_places_nothing(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    plan = _engine(tmp_path, br, table).run_once(now_et=NOW, dry_run=True)
    assert br.orders == [] and plan[0]["status"] == "DRY-RUN"
    assert not os.path.exists(tmp_path / "orders.csv")


def test_tick_respects_calendar(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table)
    eng.tick(datetime(2026, 11, 26, 10, 0, tzinfo=ET))   # Thanksgiving: not in calendar
    eng.tick(datetime(2026, 11, 27, 13, 30, tzinfo=ET))  # half day, after 13:00 close
    eng.tick(datetime(2026, 11, 30, 9, 31, tzinfo=ET))   # open but before RUN_AFTER
    assert br.orders == []
    eng.tick(datetime(2026, 11, 30, 9, 40, tzinfo=ET))
    assert len(br.orders) == 1


def test_unfilled_order_is_cancelled_and_repriced(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table, order_timeout_min=5, max_reprices=2)
    eng.run_once(now_et=NOW)
    br.status["oid1"] = ("FILLED_PART", 8)          # 8 of 20 filled
    eng.manage_orders(datetime(2026, 11, 30, 10, 3, tzinfo=ET))
    assert br.cancelled == []                       # not timed out yet
    eng.manage_orders(datetime(2026, 11, 30, 10, 6, tzinfo=ET))
    assert br.cancelled == ["oid1"]
    br.prices["US.A"] = 101.0
    eng.manage_orders(datetime(2026, 11, 30, 10, 7, tzinfo=ET))  # sees CANCELLED_PART -> re-place 12
    assert br.orders[-1] == ("US.A", "BUY", 12, 101.2)
    br.status["oid2"] = ("FILLED_ALL", 12)
    eng.manage_orders(datetime(2026, 11, 30, 10, 8, tzinfo=ET))
    assert eng.load_book()["open_orders"] == []


def test_reprice_gives_up_after_limit(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table, max_reprices=1)
    eng.run_once(now_et=NOW)
    br.status["oid1"] = ("CANCELLED_ALL", 0)
    eng.manage_orders(NOW)
    assert len(br.orders) == 2
    br.status["oid2"] = ("CANCELLED_ALL", 0)
    eng.manage_orders(NOW)
    assert len(br.orders) == 2 and eng.load_book()["open_orders"] == []


def test_stop_loss_sells_and_blocks_reentry(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10}, prices={"US.A": 90.0}, costs={"US.A": 100.0})
    eng = _engine(tmp_path, br, table, stop_loss_pct=0.08)
    eng.check_stops(NOW)
    assert br.orders == [("US.A", "SELL", 10, 89.82)]
    assert eng.load_book()["cooldown"] == ["US.A"]
    br.held = {}
    br.status["oid1"] = ("FILLED_ALL", 10)
    eng.manage_orders(NOW)
    eng.run_once(now_et=NOW)               # signal still 1, but cooling down -> no buy
    assert len(br.orders) == 1
    table["US.A"] = (0, 0)                 # signal resets -> cooldown cleared
    eng.run_once(now_et=NOW, force=True)
    assert eng.load_book()["cooldown"] == []


def test_kill_switch_blocks_tick(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table)
    open(eng.s.kill_switch_file, "w").close()
    eng.tick(datetime(2026, 11, 30, 10, 0, tzinfo=ET))
    assert br.orders == []


def test_notifier_disabled_without_config():
    assert Notifier().send("x") is False
    n = Notifier("t", "1")
    n._post = lambda text: True
    assert n.send("a", key="k", block=True) is True
    assert n.send("b", key="k", block=True) is False  # throttled


def test_real_env_refused_without_flag(monkeypatch):
    from qtrader.broker import BrokerError, MoomooBroker
    monkeypatch.delenv("QT_ALLOW_REAL", raising=False)
    s = Settings()
    s.trd_env = "REAL"
    with pytest.raises(BrokerError):
        MoomooBroker(s)


# ---------------- multi-factor & universe ----------------
def _mf_universe(n=8, length=600):
    return {f"US.M{i}": synthetic_bars(length, seed=100 + i) for i in range(n)}


def test_multifactor_no_lookahead():
    data = _mf_universe()
    full_sig, full_sc = MultiFactor(top=3).panel(data)
    cut = {c: b.iloc[:450] for c, b in data.items()}
    part_sig, part_sc = MultiFactor(top=3).panel(cut)
    pd.testing.assert_frame_equal(full_sig.iloc[:450], part_sig)
    pd.testing.assert_frame_equal(full_sc.iloc[:450], part_sc)


def test_multifactor_changes_only_on_month_start_and_holds_top_n():
    sig, _ = MultiFactor(top=3, trend_filter=0).panel(_mf_universe())
    held = sig.sum(axis=1)
    assert held.iloc[300:].max() <= 3 and held.iloc[300:].min() == 3   # exactly top 3 once warmed up
    changed = sig.ne(sig.shift(1)).any(axis=1)
    months = sig.index.to_period("M")
    first_of_month = pd.Series(months != months.shift(1), index=sig.index)
    assert not (changed & ~first_of_month).iloc[1:].any()              # never changes mid-month


def test_multifactor_explain_and_engine_reason():
    data = _mf_universe()
    st = MultiFactor(top=3)
    st.panel(data)
    assert "multi-factor" in st.explain("US.M0", data)


def test_read_universe_file(tmp_path):
    p = tmp_path / "u.txt"
    p.write_text("# comment\nUS.AAA\n\nUS.BBB  # inline\n", encoding="utf-8")
    assert read_universe_file(str(p)) == ["US.AAA", "US.BBB"]
    assert read_universe_file(str(tmp_path / "missing.txt")) == []


def test_engine_merges_watchlist_and_universe_file(tmp_path):
    p = tmp_path / "u.txt"
    p.write_text("US.A\nUS.Z\n", encoding="utf-8")
    br = FakeBroker(["US.A", "US.B"])
    eng = _engine(tmp_path, br, {}, universe_file=str(p))
    assert eng.universe() == ["US.A", "US.B", "US.Z"]

# ---------------- more factors & forward selection ----------------
@pytest.mark.parametrize("factor", MultiFactor.FACTORS)
def test_each_factor_alone_is_causal(factor):
    data = _mf_universe(6, 520)
    p = {f"w_{f}": 0 for f in MultiFactor.FACTORS}
    p[f"w_{factor}"], p["top"] = 1, 2
    full_sig, full_sc = MultiFactor(**p).panel(data)
    part_sig, part_sc = MultiFactor(**p).panel({c: b.iloc[:450] for c, b in data.items()})
    pd.testing.assert_frame_equal(full_sig.iloc[:450], part_sig)
    pd.testing.assert_frame_equal(full_sc.iloc[:450], part_sc)
    assert full_sc.iloc[300:].notna().any().any()


def test_saved_old_params_still_load():
    st = MultiFactor(w_mom=1, w_vol=0, w_trend=0, w_rev=0, top=10, trend_filter=1)
    assert st.w_beta == 0 and st.w_high52 == 0


def test_forward_selection_only_uses_in_sample_and_stops():
    from qtrader.backtest import forward_select
    data = _mf_universe(6, 700)
    calls = []
    df = forward_select(data, MultiFactor, split="2024-06-01", max_factors=2, tops=(3, 2),
                        on_progress=lambda n, t: calls.append((n, t)), max_positions=2, position_pct=0.5)
    assert df["is_sharpe"].is_monotonic_decreasing
    k = len(MultiFactor.FACTORS)
    assert len(df) <= k + (k - 1) + 1 and len(df) == calls[-1][0]
    assert all(f in MultiFactor.FACTORS for fs in df["factors"] for f in fs.split(" + "))

# ---------------- per-stock contribution & ranking ----------------
def test_by_symbol_adds_up_to_total_profit():
    data = _universe(6, 600)
    res = simulate(data, Breakout(entry=20, exit=10), cash=100_000, max_positions=3, position_pct=0.3,
                   commission=1.0, slippage_pct=0.001)
    bs = res["by_symbol"]
    assert len(bs) and bs["pnl"].is_monotonic_decreasing
    total_profit = res["equity"].iloc[-1] - 100_000
    # closed + still-open P/L per stock must add up to the account's profit
    # (the open positions' exit commission and slippage are included in both)
    assert bs["pnl"].sum() == pytest.approx(total_profit, abs=1.0 + 6 * 0.001 * 100_000)
    assert bs["trades"].sum() == res["metrics"]["trades"]


def test_ranking_lists_every_stock_with_decision(tmp_path):
    table = {"US.H1": (0, 0), "US.H2": (1, 0), "US.A": (1, 5), "US.B": (1, 1), "US.C": (1, 3)}
    br = FakeBroker(list(table) + ["US.NEW"], held={"US.H1": 5, "US.H2": 5})

    class Short(ScriptedStrategy):
        def panel(self, data):
            return super().panel({c: b for c, b in data.items() if c != "US.NEW"})

    eng = Engine(_engine(tmp_path, br, table).s, br, Short(table), notifier=Notifier(), request_pause=0)
    eng.run_once(now_et=NOW, dry_run=True)
    rows = {r["code"]: r for r in eng.last_scan["rows"]}
    assert set(rows) == set(table) | {"US.NEW"}
    assert rows["US.H1"]["status"] == "sell" and rows["US.H2"]["status"] == "hold"
    assert rows["US.B"]["status"] == "buy" and rows["US.C"]["status"] == "waiting for a slot"
    assert rows["US.NEW"]["rank"] == "—"
    assert [r["code"] for r in eng.last_scan["rows"]][:2] == ["US.H1", "US.H2"]  # score 0 first

def test_strategy_percent_compounds_trades_per_stock():
    data = _universe(4, 600)
    res = simulate(data, Breakout(entry=20, exit=10), cash=100_000, max_positions=2, position_pct=0.5)
    bs, tr = res["by_symbol"], res["trades"]
    for r in bs.to_dict("records"):
        if r["open_pnl"] == 0 and r["trades"]:
            expect = float(np.prod(1 + tr[tr["code"] == r["code"]]["return"]) - 1)
            assert r["strat_return"] == pytest.approx(expect, abs=1e-4)
        assert r["bh_return"] is not None

# ---------------- only manage the program's own positions ----------------
def test_own_only_leaves_your_holdings_alone(tmp_path):
    table = {"US.MINE": (0, 0), "US.BOT": (0, 0), "US.A": (1, 1)}
    br = FakeBroker(list(table), held={"US.MINE": 10, "US.BOT": 5},
                    prices={"US.MINE": 50.0}, costs={"US.MINE": 100.0})   # yours is down 50%
    eng = _engine(tmp_path, br, table, manage_only_own=True)
    book = eng.load_book()
    book["owned"] = {"US.BOT": 5}
    eng._save_book(book)
    eng.check_stops(NOW)                      # your -50% stock is NOT stopped out
    assert br.orders == []
    eng.run_once(now_et=NOW)
    sells = [o for o in br.orders if o[1] == "SELL"]
    assert sells == [("US.BOT", "SELL", 5, 99.8)]   # only the program's own position is sold
    assert ("US.MINE", "SELL") not in [(o[0], o[1]) for o in br.orders]


def test_fills_are_tracked_as_owned(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table, manage_only_own=True)
    eng.run_once(now_et=NOW)
    br.status["oid1"] = ("FILLED_PART", 7)
    eng.manage_orders(NOW)
    assert eng.load_book()["owned"] == {"US.A": 7}
    br.status["oid1"] = ("FILLED_ALL", 20)
    eng.manage_orders(NOW)
    assert eng.load_book()["owned"] == {"US.A": 20}


def test_capital_limit_sizes_and_caps_buys(tmp_path):
    table = {"US.A": (1, 0), "US.B": (1, 1), "US.C": (1, 2)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table, manage_only_own=True, capital_limit=2_000.0,
                  max_positions=3, max_position_pct=0.5)
    eng.run_once(now_et=NOW)
    buys = [o for o in br.orders if o[1] == "BUY"]
    assert [o[2] for o in buys] == [10, 10]           # 50% of $2,000 at $100 = 10 shares each
    plan_blocked = list(open(tmp_path / "orders.csv", encoding="utf-8"))
    assert any("exceed the program's money" in line for line in plan_blocked)  # 3rd buy blocked


def test_not_enough_cash_blocks_buy(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    br.cash = 500.0
    eng = _engine(tmp_path, br, table)
    eng.run_once(now_et=NOW)
    assert br.orders == []

# ---------------- take-profit & trailing stop ----------------
class _Always(Strategy):
    NAME = "always"

    def signals(self, b):
        return pd.Series(1.0, index=b.index)

    def scores(self, b):
        return pd.Series(0.0, index=b.index)


def _bars(close, high=None):
    idx = pd.bdate_range("2024-01-01", periods=len(close))
    close = np.asarray(close, float)
    high = close if high is None else np.asarray(high, float)
    return pd.DataFrame({"open": close, "high": high, "low": close, "close": close}, index=idx)


def test_backtest_take_profit_fills_at_target_and_cools_down():
    #            d0   d1(buy) d2   d3 (high touches 130)  d4   d5
    bars = _bars([100, 100, 110, 120, 125, 126], high=[100, 100, 110, 131, 125, 126])
    res = simulate({"US.X": bars}, _Always(), cash=10_000, max_positions=1, position_pct=1.0,
                   stop_loss_pct=0, take_profit_pct=0.30, commission=0, slippage_pct=0)
    tr = res["trades"]
    assert list(tr["reason"]) == ["take-profit"]
    assert tr["return"].iloc[0] == pytest.approx(0.30)
    assert len(tr) == 1          # not bought back while the signal is still on


def test_backtest_trailing_stop_locks_in_gains():
    #            d0  d1(buy) d2   d3   d4 (falls 15% from peak 150 -> 127.5)
    bars = _bars([100, 100, 130, 150, 120, 118])
    res = simulate({"US.X": bars}, _Always(), cash=10_000, max_positions=1, position_pct=1.0,
                   stop_loss_pct=0.08, trailing_stop_pct=0.15, commission=0, slippage_pct=0)
    tr = res["trades"]
    assert list(tr["reason"]) == ["trailing"]
    assert tr["return"].iloc[0] == pytest.approx(0.20)   # gap open at 120 (< 127.5) fills at the open


def test_exit_levels_pick_the_higher_stop():
    s = Settings()
    s.stop_loss_pct, s.trailing_stop_pct, s.take_profit_pct = 0.08, 0.15, 0.3
    assert Engine.exit_levels(100, 100, s) == (92.0, "stop-loss", 130.0)
    stop, kind, _ = Engine.exit_levels(100, 120, s)
    assert kind == "trailing stop" and stop == pytest.approx(102.0)


def test_live_take_profit_and_trailing(tmp_path):
    table = {"US.A": (1, 0), "US.B": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10, "US.B": 10}, prices={"US.A": 131.0, "US.B": 120.0},
                    costs={"US.A": 100.0, "US.B": 100.0})
    eng = _engine(tmp_path, br, table, take_profit_pct=0.30, trailing_stop_pct=0.15, stop_loss_pct=0.08)
    book = eng.load_book()
    book["peak"] = {"US.B": 145.0}          # B peaked at 145, now 120 = -17% from peak
    eng._save_book(book)
    eng.check_stops(NOW)
    reasons = {o[0]: o for o in br.orders}
    assert set(reasons) == {"US.A", "US.B"}
    rows = list(open(tmp_path / "orders.csv", encoding="utf-8"))
    assert any("take-profit" in r and "US.A" in r for r in rows)
    assert any("trailing stop" in r and "US.B" in r for r in rows)
    assert sorted(eng.load_book()["cooldown"]) == ["US.A", "US.B"]


def test_live_peak_is_tracked(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10}, prices={"US.A": 110.0}, costs={"US.A": 100.0})
    eng = _engine(tmp_path, br, table, trailing_stop_pct=0.2)
    eng.check_stops(NOW)
    br.prices["US.A"] = 125.0
    eng.check_stops(NOW)
    br.prices["US.A"] = 115.0
    eng.check_stops(NOW)
    assert eng.load_book()["peak"]["US.A"] == 125.0 and br.orders == []   # 115 > 125 × 0.8

# ---------------- daily report ----------------
def test_daily_report_content_and_history(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10, "US.MINE": 3}, prices={"US.A": 110.0},
                    costs={"US.A": 100.0})
    eng = _engine(tmp_path, br, table, manage_only_own=True)
    book = eng.load_book()
    book["owned"] = {"US.A": 10}
    eng._save_book(book)
    st = eng._load_state("2026-11-30")
    st["day_start_assets"] = 9_900.0
    eng._save_state(st)
    text = eng.daily_report(datetime(2026, 11, 30, 16, 15, tzinfo=ET))
    assert "today +$100" in text and "SPY +0.40%" in text
    assert "A " in text and "+10.0%" in text and "MINE" not in text   # only the program's position
    assert os.path.exists(tmp_path / "reports" / "2026-11-30.txt")
    rows = list(open(tmp_path / "daily.csv", encoding="utf-8"))
    assert len(rows) == 2 and rows[1].startswith("2026-11-30,SIMULATE,10000.0")
    # second day accumulates; re-running a day replaces its row instead of duplicating it
    eng.daily_report(datetime(2026, 12, 1, 16, 15, tzinfo=ET))
    eng.daily_report(datetime(2026, 12, 1, 16, 20, tzinfo=ET))
    rows = list(open(tmp_path / "daily.csv", encoding="utf-8"))
    assert len(rows) == 3


def test_daily_report_comparisons(tmp_path):
    table = {"US.A": (1, 0), "US.B": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10}, prices={"US.A": 110.0}, costs={"US.A": 100.0})
    eng = _engine(tmp_path, br, table)
    text = ""
    for d in range(1, 8):    # Dec 1..7 (dates only label the rows here)
        now = datetime(2026, 12, d, 16, 15, tzinfo=ET)
        eng.last_scan = {"at": now, "rows": [{"rank": 1, "code": "US.B"}, {"rank": 2, "code": "US.A"},
                                             {"rank": "—", "code": "US.X"}]}
        text = eng.daily_report(now)
    assert "Top 5 by score today: B A" in text and "X " not in text.split("Top 5 by score today")[1]
    assert "vs yesterday" in text and "vs last week (2026-12-02)" in text    # 5 reports before the 7th
    line = next(ln for ln in text.splitlines() if ln.startswith("Top 5 by score "))
    assert line.split()[4:] == ["+0.40%", "+0.40%", "+2.02%"]       # 1.004^5 - 1
    assert any(ln.startswith("QQQ ") for ln in text.splitlines())
    assert "Max drawdown (at closes): account +0.00% · SPY +0.00% · QQQ +0.00%" in text
    rows = list(open(tmp_path / "daily.csv", encoding="utf-8"))
    assert rows[-1].rstrip().endswith(",B A,0.004,10000.0,0.0")


def test_daily_report_cash_not_from_trades(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table)
    text = eng.daily_report(datetime(2026, 11, 30, 16, 15, tzinfo=ET))
    assert "Cash $10,000.00 (the daily cash change shows from the next report)" in text
    # next day: bought 10 @ 100 and sold 5 @ 50 (−1,000 + 250), plus a 30.50 dividend, minus 1.00 fees
    br.orders = [("US.A", "BUY", 10, 100.0), ("US.B", "SELL", 5, 50.0)]
    br.cash = 10_000.0 - 750.0 + 30.5 - 1.0
    text = eng.daily_report(datetime(2026, 12, 1, 16, 15, tzinfo=ET))
    assert "Cash $9,279.50 · today −$720.50: −$750.00 from trades, +$29.50 not from trades" in text
    # nothing but trades: no "not from trades" part
    br.orders = []
    text = eng.daily_report(datetime(2026, 12, 2, 16, 15, tzinfo=ET)).split("\n\n🗓️ ")[0]  # daily part only
    assert "Cash $9,279.50 · today +$0.00: +$0.00 from trades" in text and "not from trades" not in text


def test_daily_pnl_counts_overnight_moves(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table)
    # older rows were measured from the open: 11-27 says −0.5% but the close-to-close move is +2%
    with open(tmp_path / "daily.csv", "w", encoding="utf-8") as f:
        f.write("date,env,total_assets,program_value,day_pnl,day_return,spy_day\n"
                "2026-11-26,SIMULATE,9600.0,0,0,0,0\n"
                "2026-11-27,SIMULATE,9792.0,0,-49.0,-0.005,0\n")
    st = eng._load_state("2026-11-30")
    st["day_start_assets"] = 9_900.0          # the account gapped up overnight from 9,792
    eng._save_state(st)
    text = eng.daily_report(datetime(2026, 11, 30, 16, 15, tzinfo=ET)).split("\n\n🗓️ ")[0]
    assert "today +$208 (+2.12%)" in text                      # 10,000 vs the 9,792 close, not vs 9,900
    acct = next(ln for ln in text.splitlines() if ln.startswith("Account    "))   # the comparison row
    assert acct.split()[1:3] == ["+2.12%", "+2.00%"]           # yesterday recomputed close to close
    assert "Since 2026-11-26: account +2.00%" not in text and "account +4.17%" in text   # 10,000 / 9,600


def test_weekly_report_only_on_last_trading_day(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10}, prices={"US.A": 110.0}, costs={"US.A": 100.0})
    # week of Mon 30 Nov: trading Mon..Thu, Friday 4 Dec a holiday; next week trades again
    br.calendar = {d: "WHOLE" for d in ("2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
                                        "2026-12-07", "2026-12-08")}
    eng = _engine(tmp_path, br, table)
    book = eng.load_book()
    book["owned"] = {"US.A": 10}
    eng._save_book(book)
    with open(tmp_path / "orders.csv", "w", encoding="utf-8") as f:
        f.write("time,env,code,side,qty,ref_price,limit,order_id,status,reason\n"
                "2026-11-30T09:35:45-05:00,SIMULATE,US.A,BUY,10,100,100.2,1,SENT,entry: rank 1\n"
                "2026-12-01T09:35:45-05:00,SIMULATE,US.Z,BUY,5,10,10.1,,BLOCKED: daily loss,entry\n"
                "2026-11-27T09:35:45-05:00,SIMULATE,US.OLD,SELL,1,10,10,2,SENT,last week\n")
    weekly_dir = tmp_path / "reports" / "weekly"
    for d in (30, 1, 2):
        now = datetime(2026, 11 if d == 30 else 12, d, 16, 15, tzinfo=ET)
        br.cash += 12.5                       # a dividend every day, no trades
        text = eng.daily_report(now)
        assert "week of" not in text and not weekly_dir.exists()
    br.cash += 12.5
    text = eng.daily_report(datetime(2026, 12, 3, 16, 15, tzinfo=ET))      # Thursday = last trading day
    assert (weekly_dir / "2026-12-03.txt").exists()
    weekly = text.split("\n\n🗓️ ")[1]
    assert weekly.startswith("US Auto Trader · week of 2026-11-30 (paper)")
    assert "SPY +1.61%" in weekly                                      # 1.004^4 - 1
    assert "Cash not from trades (dividends, fees, interest): +$37.50 (1 day without data)" in weekly
    assert "Orders this week (1)" in weekly and "BUY  A" in weekly and "US.Z" not in weekly and "OLD" not in weekly
    assert "A          10  100.00 → 110.00  +10.0%  (+$100, since bought)" in weekly
    assert weekly.count("\nMon 30 Nov") == 1 and "Thu 03 Dec" in weekly
    assert eng.last_report == text


def test_migrate_state_copies_once(tmp_path):
    from qtrader.app import migrate_state
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "bars").mkdir(parents=True)
    (old / "book.json").write_text('{"owned": {"US.A": 5}}')
    (old / "bars" / "US.A.csv").write_text("x")
    assert migrate_state(str(new), str(old))
    assert (new / "book.json").read_text() == '{"owned": {"US.A": 5}}' and (new / "bars" / "US.A.csv").exists()
    assert (old / "MOVED.txt").exists() and (old / "book.json").exists()     # old copy kept
    (new / "book.json").write_text("{}")
    assert not migrate_state(str(new), str(old))                              # never copies again
    assert (new / "book.json").read_text() == "{}"


def test_worker_alerts_on_error_and_recovery():
    import queue as _q
    import time as _t
    from qtrader.app import Worker
    from qtrader.broker import BrokerError
    sent = []

    class N:
        def send(self, text, key=None, block=False):
            sent.append(text)

    class E:
        last_scan = last_report = None
        calls = 0

        def tick(self):
            E.calls += 1
            if E.calls == 1:
                raise BrokerError("OpenD is not running")
            return []

    s = Settings()
    s.poll_seconds = 0
    w = Worker(s, _q.Queue())
    w._notifier = lambda: N()
    w._connect = lambda: setattr(w, "engine", E()) or setattr(w, "broker", None)
    w._status = lambda: None
    w.send("auto", True)
    w.start()
    deadline = _t.time() + 5
    while E.calls < 2 and _t.time() < deadline:
        _t.sleep(0.05)
    w.send("quit")
    w.join(3)
    assert sent[0].endswith("▶ Auto-trading started")
    assert any("Auto-trading error" in m and "OpenD is not running" in m for m in sent)
    assert any("Back online" in m for m in sent)


def test_market_regime_and_vol_scale():
    from qtrader.backtest import market_regime, vol_scale
    idx = pd.bdate_range("2024-01-01", periods=6)
    spy = pd.DataFrame({"close": [10, 10, 10, 13, 7, 7]}, index=idx)
    r = market_regime(spy, n=3)
    # day 3 = its average (not above) -> no buying day 4; day 4 above -> day 5 ok; day 5 below -> not day 6
    assert list(r) == [True, True, True, False, True, False]
    assert vol_scale(0.02, 0.04) == 0.5 and vol_scale(0.02, 0.01) == 1.5 and vol_scale(float("nan"), 0.02) == 1.0


def test_regime_blocks_buys_and_can_sell_all():
    data = {"US.A": synthetic_bars(300, seed=1), "US.B": synthetic_bars(300, seed=2)}
    strat = make_strategy("sma", {"fast": 5, "slow": 20})
    base = simulate(data, strat, max_positions=2, position_pct=0.5)
    off = pd.Series(False, index=data["US.A"].index)
    blocked = simulate(data, strat, max_positions=2, position_pct=0.5, regime=off)
    assert len(base["trades"]) > 0 and len(blocked["trades"]) == 0
    assert blocked["equity"].iloc[-1] == pytest.approx(blocked["equity"].iloc[0])   # stayed in cash
    half = pd.Series(True, index=data["US.A"].index)
    half.iloc[150:] = False
    sold = simulate(data, strat, max_positions=2, position_pct=0.5, regime=half, regime_exit=True)
    t = sold["trades"]
    assert all(t["entry_date"] < half.index[150])                    # nothing bought once it's off
    assert not len(sold["by_symbol"]) or sold["by_symbol"]["open_pnl"].eq(0).all()   # nothing left open
    late = t[t["exit_date"] >= half.index[150]]
    assert len(late) == 0 or set(late["reason"]) == {"market filter"}


def test_resume_flag(tmp_path):
    import subprocess
    import sys as _sys
    import time as _t
    from qtrader.app import RESUME_FILE, process_running, take_resume_flag
    p = tmp_path / RESUME_FILE
    assert take_resume_flag(str(tmp_path)) is None                           # normal start
    p.write_text(json.dumps({"pid": 123, "time": _t.time(), "auto": True}))
    assert take_resume_flag(str(tmp_path)) == 123 and not p.exists()        # used once
    p.write_text(json.dumps({"pid": 123, "time": _t.time(), "auto": False}))
    assert take_resume_flag(str(tmp_path)) is None                           # wasn't auto-trading
    p.write_text(json.dumps({"pid": 123, "time": _t.time() - 600, "auto": True}))
    assert take_resume_flag(str(tmp_path)) is None                           # stale flag ignored
    old = subprocess.Popen([_sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert process_running(old.pid)
    finally:
        old.kill()
        old.wait()
    assert not process_running(old.pid) and not process_running(0)


def test_max_drawdown_from_history():
    from qtrader.report import _since_start
    rows = [{"date": f"d{i}", "day_return": r, "spy_day": "", "qqq_day": ""}
            for i, r in enumerate([0.10, -0.20, 0.05, ""])]
    s = _since_start(rows)
    assert s["dd"]["acct"] == pytest.approx(-0.20)            # 1.10 → 0.88 is -20% from the high
    assert s["acct"] == pytest.approx(1.1 * 0.8 * 1.05 - 1)
    assert s["dd"]["spy"] == 0.0


def test_tick_makes_report_once_after_close(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    eng = _engine(tmp_path, br, table)
    calls = []
    eng.daily_report = lambda now=None: calls.append(now)
    eng.tick(datetime(2026, 11, 30, 16, 5, tzinfo=ET))    # closed, but < 10 min after close
    assert calls == []
    eng._save_state({**eng._load_state("2026-11-30"), "report_done": False})
    eng.tick(datetime(2026, 11, 30, 16, 12, tzinfo=ET))
    assert len(calls) == 1
    eng._save_state({**eng._load_state("2026-11-30"), "report_done": True})
    eng.tick(datetime(2026, 11, 30, 16, 30, tzinfo=ET))
    assert len(calls) == 1
    eng.tick(datetime(2026, 11, 27, 13, 15, tzinfo=ET))   # half day: report after 13:10
    assert len(calls) == 2

# ---------------- Discord alerts ----------------
def test_discord_webhook_posts_and_splits(monkeypatch):
    import json as _json

    import qtrader.notify as N
    sent = []

    class Resp:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10):
        sent.append(_json.loads(req.data)["content"])
        return Resp()

    monkeypatch.setattr(N.urllib.request, "urlopen", fake_urlopen)
    n = N.Notifier(discord_webhook="https://discord.com/api/webhooks/123/abc")
    assert n.enabled and n.discord_on and not n.telegram_on
    assert n.send("hello", block=True) and sent == ["hello"]
    long_report = "\n".join(f"line {i:04d} " + "x" * 60 for i in range(80))   # ~5,600 chars
    sent.clear()
    assert n.send(long_report, block=True)
    assert len(sent) >= 3 and all(len(m) <= 2000 and m.startswith("```") for m in sent)
    assert N.Notifier(discord_webhook="https://example.com/not-discord").enabled is False

# ---------------- earnings filter ----------------
def test_reaction_days_before_after_unknown():
    from qtrader.earnings import reaction_days
    td = pd.bdate_range("2026-11-02", periods=10)            # Mon 2 Nov ...
    assert reaction_days([("2026-11-03", "PRE_MARKET")], td) == {1}      # same day
    assert reaction_days([("2026-11-03", "AFTER_MARKET")], td) == {2}    # next trading day
    assert reaction_days([("2026-11-03", "None")], td) == {1, 2}         # unknown: both
    assert reaction_days([("2026-11-07", "AFTER")], td) == {5}           # Saturday -> Monday


def test_blocked_mask_window():
    from qtrader.earnings import blocked_mask
    td = pd.bdate_range("2026-11-02", periods=10)
    m = blocked_mask({"US.A": [("2026-11-09", "BEFORE")]}, ["US.A", "US.B"], td, 3)   # reacts at index 5
    assert list(np.where(m[:, 0])[0]) == [2, 3, 4, 5] and not m[:, 1].any()
    assert not blocked_mask({"US.A": [("2026-11-09", "BEFORE")]}, ["US.A"], td, 0).any()


def test_backtest_skips_entry_before_earnings_and_takes_next_best():
    idx = pd.bdate_range("2024-01-01", periods=6)
    flat = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0}, index=idx)

    class Rank(Strategy):
        NAME = "rank"

        def signals(self, b):
            return pd.Series(1.0, index=b.index)

        def scores(self, b):
            return pd.Series(b.attrs["score"], index=b.index)

    a, b = flat.copy(), flat.copy()
    a.attrs["score"], b.attrs["score"] = 0.0, 1.0                    # A is the better pick
    kw = dict(cash=10_000, max_positions=1, position_pct=1.0, stop_loss_pct=0, commission=0, slippage_pct=0)
    plain = simulate({"US.A": a, "US.B": b}, Rank(), **kw)
    assert plain["trades"].empty and plain["by_symbol"]["code"].tolist() == ["US.A"]   # holds A
    earn = {"US.A": [("2024-01-03", "BEFORE")]}                       # A reports on day 2
    res = simulate({"US.A": a, "US.B": b}, Rank(), earnings=earn, earnings_block_days=3, **kw)
    assert res["by_symbol"]["code"].tolist() == ["US.B"]              # bought B instead


def test_live_earnings_filter(tmp_path):
    table = {"US.A": (1, 0), "US.B": (1, 1)}
    br = FakeBroker(list(table))
    br.upcoming = [("US.A", "2026-12-01", "AFTER")]                   # reacts Wed 2 Dec
    br.calendar = {d: "WHOLE" for d in ("2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04")}
    eng = _engine(tmp_path, br, table, max_positions=1, earnings_block_days=3)
    eng.run_once(now_et=NOW, dry_run=True)
    rows = {r["code"]: r for r in eng.last_scan["rows"]}
    assert rows["US.A"]["status"] == "earnings 2026-12-02: not buying"
    assert rows["US.B"]["status"] == "buy"
    eng.s.earnings_block_days = 1                                     # window ends Tue: A allowed
    eng.run_once(now_et=NOW, dry_run=True)
    assert {r["code"]: r for r in eng.last_scan["rows"]}["US.A"]["status"] == "buy"

# ---------------- opening gaps (after-hours / pre-market news) ----------------
def _gap_bars(opens, closes):
    idx = pd.bdate_range("2024-01-01", periods=len(opens))
    o, cl = np.asarray(opens, float), np.asarray(closes, float)
    return pd.DataFrame({"open": o, "high": np.maximum(o, cl), "low": np.minimum(o, cl), "close": cl}, index=idx)


def test_backtest_gap_down_exit_sells_at_open():
    #                 d0   d1(buy) d2   d3 opens -7% vs d2 close
    bars = _gap_bars([100, 100, 100, 93, 95], [100, 100, 100, 94, 95])
    kw = dict(cash=10_000, max_positions=1, position_pct=1.0, stop_loss_pct=0.10, commission=0, slippage_pct=0)
    assert simulate({"US.X": bars}, _Always(), **kw)["trades"].empty            # -7% is above the 10% stop
    res = simulate({"US.X": bars}, _Always(), gap_exit_pct=0.05, **kw)
    assert list(res["trades"]["reason"]) == ["gap-down"]
    assert res["trades"]["return"].iloc[0] == pytest.approx(-0.07)


def test_backtest_gap_skip_buys_next_best():
    a = _gap_bars([100, 100, 90, 90], [100, 100, 90, 90])     # A opens -10% on day 2 (entry day for it)
    b = _gap_bars([100, 100, 100, 100], [100, 100, 100, 100])

    class Late(Strategy):  # A and B only get a signal from day 1, so the first entry is on day 2
        NAME = "late"

        def signals(self, x):
            s = pd.Series(0.0, index=x.index)
            s.iloc[1:] = 1.0
            return s

        def scores(self, x):
            return pd.Series(x.attrs["score"], index=x.index)

    a.attrs["score"], b.attrs["score"] = 0.0, 1.0
    kw = dict(cash=10_000, max_positions=1, position_pct=1.0, stop_loss_pct=0, commission=0, slippage_pct=0)
    assert simulate({"US.A": a, "US.B": b}, Late(), **kw)["by_symbol"]["code"].tolist() == ["US.A"]
    res = simulate({"US.A": a, "US.B": b}, Late(), gap_skip_down=0.05, **kw)
    assert res["by_symbol"]["code"].tolist() == ["US.B"]


def test_live_gap_skip_and_gap_exit(tmp_path):
    table = {"US.A": (1, 0), "US.B": (1, 1), "US.H": (1, 2)}
    br = FakeBroker(list(table), held={"US.H": 10}, costs={"US.H": 100.0}, prices={"US.H": 95.0})
    br.q = {"US.A": {"open": 93.0, "prev_close": 100.0}, "US.H": {"open": 94.0, "prev_close": 100.0}}
    eng = _engine(tmp_path, br, table, max_positions=2, gap_skip_down=0.05, gap_exit_pct=0.05,
                  stop_loss_pct=0.10)
    eng.run_once(now_et=NOW, dry_run=True)
    rows = {r["code"]: r["status"] for r in eng.last_scan["rows"]}
    assert rows["US.A"].startswith("opened -7.0%") and rows["US.B"] == "buy"
    eng.check_stops(NOW)
    assert br.orders and br.orders[0][:3] == ("US.H", "SELL", 10)          # held from before today
    log = open(tmp_path / "orders.csv", encoding="utf-8").read()
    assert "gap-down: opened -6.0%" in log


def test_gap_exit_ignores_positions_bought_today(tmp_path):
    table = {"US.H": (1, 0)}
    br = FakeBroker(list(table), held={"US.H": 10}, costs={"US.H": 100.0}, prices={"US.H": 95.0})
    br.q = {"US.H": {"open": 94.0, "prev_close": 100.0}}
    eng = _engine(tmp_path, br, table, gap_exit_pct=0.05, stop_loss_pct=0.10)
    book = eng.load_book()
    book["bought"] = {"US.H": "2026-11-30"}
    eng._save_book(book)
    eng.check_stops(NOW)
    assert br.orders == []


def test_extended_quotes_windows(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table))
    br.q = {"US.A": {"last": 100.0, "pre": 97.0, "after": 104.0, "overnight": 101.0}}
    eng = _engine(tmp_path, br, table)
    at = lambda h, m: datetime(2026, 11, 30, h, m, tzinfo=ET)  # noqa: E731
    assert eng.extended_quotes(["US.A"], at(8, 0))["US.A"] == ("pre-market", pytest.approx(-0.03))
    assert eng.extended_quotes(["US.A"], at(17, 0))["US.A"] == ("after-hours", pytest.approx(0.04))
    assert eng.extended_quotes(["US.A"], at(22, 0))["US.A"] == ("overnight", pytest.approx(0.01))
    assert eng.extended_quotes(["US.A"], at(11, 0)) == {}
    assert eng.extended_quotes(["US.A"], at(13, 30), sess=(570, 780))["US.A"][0] == "after-hours"  # half day


def test_extended_alert_is_sent_once(tmp_path):
    table = {"US.A": (1, 0)}
    br = FakeBroker(list(table), held={"US.A": 10})
    br.q = {"US.A": {"last": 100.0, "after": 93.0}}
    sent = []
    n = Notifier("t", "1")
    n._post_all = lambda text: sent.append(text) or True
    eng = Engine(_engine(tmp_path, br, table).s, br, ScriptedStrategy(table), notifier=n, request_pause=0)
    eng.s.ext_alert_pct = 0.05
    for m in (5, 6, 7):
        eng.extended_alerts(datetime(2026, 11, 30, 17, m, tzinfo=ET))
    import time as _t
    _t.sleep(0.2)
    assert len(sent) == 1 and "after-hours -7.0%" in sent[0]

# ---------------- live prices & Discord rate limits ----------------
def test_positions_are_repriced_with_live_quotes():
    import moomoo as mm

    from qtrader.broker import MoomooBroker
    br = object.__new__(MoomooBroker)          # no OpenD: fake the two SDK contexts
    br.mm, br.trd_env = mm, mm.TrdEnv.SIMULATE

    class Trade:
        def position_list_query(self, trd_env):
            return mm.RET_OK, pd.DataFrame([{"code": "US.A", "stock_name": "A", "qty": 10, "cost_price": 100.0,
                                             "nominal_price": 101.0, "market_val": 1010.0,
                                             "pl_ratio": 1.0, "pl_val": 10.0}])

    class Quote:
        def get_market_snapshot(self, codes):
            return mm.RET_OK, pd.DataFrame([{"code": "US.A", "last_price": 95.0, "open_price": 99.0,
                                             "prev_close_price": 100.0}])

    br.trade, br.quote = Trade(), Quote()
    r = br.positions_table().iloc[0]
    assert r["nominal_price"] == 95.0 and r["market_val"] == 950.0
    assert r["pl_val"] == pytest.approx(-50.0) and r["pl_ratio"] == pytest.approx(-5.0)


def test_discord_retries_after_429(monkeypatch):
    import io
    import urllib.error

    import qtrader.notify as N
    calls = []

    class Resp:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "0.01"},
                                         io.BytesIO(b""))
        return Resp()

    monkeypatch.setattr(N.urllib.request, "urlopen", fake_urlopen)
    n = N.Notifier(discord_webhook="https://discord.com/api/webhooks/1/x")
    assert n.send("hi", block=True) and len(calls) == 2