"""Portfolio backtest that follows the same rules as the live engine.

Each trading day, at the open, using signals from the previous completed bar:
  1. exits: positions whose signal turned 0 are sold at the open
  2. protective exits, checked against the open first (gaps fill at the open), then the day's range:
       stop-loss     price ≤ entry × (1 - stop_loss_pct)
       trailing stop price ≤ highest high since entry × (1 - trailing_stop_pct)
       take-profit   price ≥ entry × (1 + take_profit_pct)
     after any of these the symbol can't be re-entered until its signal resets to 0
     (if a day touches both a stop and the take-profit, the stop is assumed to come first)
  3. entries: symbols with signal 1, not held, not cooling down, best score first,
     until max_positions; each sized at position_pct of current equity, cash permitting
Costs: slippage on every fill, flat commission per order. Whole shares only.
"""
import math

import numpy as np
import pandas as pd


VOL_DAYS = 63         # volatility window for vol_sizing
REGIME_SMA = 200      # market filter: SPY above its 200-day average = buying allowed


def market_regime(spy_bars, n=REGIME_SMA):
    """True on days whose *previous* close was above its n-day average, i.e. what is known
    at that day's open (same timing as the signals)."""
    c = spy_bars["close"].sort_index()
    return (c > c.rolling(n).mean()).where(c.rolling(n).count() >= n, True).shift(1).fillna(True).astype(bool)


def vol_scale(ref, own, lo=0.5, hi=1.5):
    """Position-size multiplier for vol_sizing; 1 when either volatility is unknown."""
    if not (ref > 0 and own > 0):
        return 1.0
    return float(min(max(ref / own, lo), hi))


def simulate(data, strategy, cash=100_000.0, max_positions=5, position_pct=0.2, stop_loss_pct=0.08,
             commission=1.0, slippage_pct=0.0005, start=None, end=None, take_profit_pct=0.0,
             trailing_stop_pct=0.0, earnings=None, earnings_block_days=0,
             gap_skip_down=0.0, gap_skip_up=0.0, gap_exit_pct=0.0, regime=None, regime_exit=False,
             vol_sizing=False):
    """data: {code: bars DataFrame with open/high/low/close}. Returns dict with equity,
    benchmark, trades, metrics.
    earnings: {code: [(date, pub_type)]}; with earnings_block_days = N > 0, no new position is
    opened when a report's reaction day is within the next N trading days (see earnings.py).
    Opening gaps (open vs previous close = everything that happened after hours / pre-market):
      gap_skip_down / gap_skip_up: don't buy a stock that opens ≥ x% lower / higher today
      gap_exit_pct: sell a held stock at the open if it opens ≥ x% lower than yesterday's close
    Market filter: regime = bool Series by date, already known at that day's open (see
      market_regime); on False days nothing is bought, and with regime_exit everything is sold.
    vol_sizing: size each buy by position_pct × (median volatility of today's candidates / the
      stock's own 63-day volatility), clipped to 0.5×–1.5×, so calmer stocks get bigger positions."""
    data = {c: b.sort_index() for c, b in data.items() if len(b) >= 2}
    if not data:
        raise ValueError("no data")
    sig_all, score_all = strategy.panel(data)
    cols = {}
    for code, bars in data.items():
        cols[code] = pd.DataFrame({
            "open": bars["open"], "high": bars["high"], "low": bars["low"], "close": bars["close"],
            "prevc": bars["close"].shift(1),  # the symbol's previous close, for opening gaps
            # yesterday's values (the symbol's previous bar), known at today's open
            "sig": sig_all[code].reindex(bars.index).shift(1),
            "score": score_all[code].reindex(bars.index).shift(1),
            "vol": bars["close"].pct_change().rolling(VOL_DAYS).std().shift(1),
        })
    if not cols:
        raise ValueError("no data")
    dates = sorted(set().union(*(df.index for df in cols.values())))
    dates = pd.DatetimeIndex(dates)
    if start:
        dates = dates[dates >= pd.Timestamp(start)]
    if end:
        dates = dates[dates <= pd.Timestamp(end)]
    if len(dates) < 2:
        raise ValueError("not enough dates in range")
    codes = list(cols)
    A = {f: pd.DataFrame({c: cols[c][f] for c in codes}).reindex(dates) for f in
         ("open", "high", "low", "close", "prevc", "sig", "score", "vol")}
    close_ff = A["close"].ffill()
    o, hi, lo, cl, sg, sc, vol = (A[f].values for f in ("open", "high", "low", "close", "sig", "score", "vol"))
    risk_on = (np.ones(len(dates), bool) if regime is None
               else regime.reindex(dates).ffill().fillna(True).astype(bool).values)
    with np.errstate(invalid="ignore", divide="ignore"):
        gap = o / A["prevc"].values - 1  # NaN on a symbol's first day
    cf = close_ff.values
    from .earnings import blocked_mask
    blk = blocked_mask(earnings, codes, dates, earnings_block_days)

    pos = {}            # j -> {"qty", "entry", "cost", "date"}
    cooldown = set()    # j stopped out, waiting for signal reset
    trades, equity = [], []
    buy_f, sell_f = 1 + slippage_pct, 1 - slippage_pct

    def close_pos(j, price, i, reason):
        nonlocal cash
        p = pos.pop(j)
        proceeds = p["qty"] * price * sell_f - commission
        cash += proceeds
        trades.append({"code": codes[j], "entry_date": p["date"], "exit_date": dates[i],
                       "return": proceeds / p["cost"] - 1, "pnl": proceeds - p["cost"], "reason": reason})

    for i in range(len(dates)):
        has = ~np.isnan(o[i])
        # 1-2: exits and stops on positions held from earlier days
        for j in list(pos):
            if not has[j]:
                continue
            if regime_exit and not risk_on[i]:
                close_pos(j, o[i, j], i, "market filter")
                continue
            p = pos[j]
            fixed = p["entry"] * (1 - stop_loss_pct) if stop_loss_pct else -1
            trail = p["peak"] * (1 - trailing_stop_pct) if trailing_stop_pct else -1
            stop, why = (fixed, "stop") if fixed >= trail else (trail, "trailing")
            target = p["entry"] * (1 + take_profit_pct) if take_profit_pct else np.inf
            if o[i, j] <= stop:
                close_pos(j, o[i, j], i, why)
                cooldown.add(j)
            elif gap_exit_pct and gap[i, j] <= -gap_exit_pct:
                close_pos(j, o[i, j], i, "gap-down")
                cooldown.add(j)
            elif o[i, j] >= target:
                close_pos(j, o[i, j], i, "take-profit")
                cooldown.add(j)
            elif sg[i, j] == 0:
                close_pos(j, o[i, j], i, "signal")
            elif lo[i, j] <= stop:
                close_pos(j, stop, i, why)
                cooldown.add(j)
            elif hi[i, j] >= target:
                close_pos(j, target, i, "take-profit")
                cooldown.add(j)
        cooldown = {j for j in cooldown if not (has[j] and sg[i, j] == 0)}
        # 3: entries
        slots = max_positions - len(pos)
        if slots > 0 and risk_on[i]:
            cand = [j for j in range(len(codes)) if has[j] and sg[i, j] == 1 and j not in pos
                    and j not in cooldown and not blk[i, j] and not np.isnan(sc[i, j])
                    and not (gap_skip_down and gap[i, j] <= -gap_skip_down)
                    and not (gap_skip_up and gap[i, j] >= gap_skip_up)]
            cand.sort(key=lambda j: sc[i, j])
            eq = cash + sum(p["qty"] * (o[i, j] if has[j] else cf[i - 1, j]) for j, p in pos.items())
            pick = cand[:slots]
            ref = np.nanmedian([vol[i, j] for j in pick]) if vol_sizing and pick else np.nan
            for j in pick:
                fill = o[i, j] * buy_f
                pct = position_pct * vol_scale(ref, vol[i, j]) if vol_sizing else position_pct
                qty = math.floor(min(eq * pct, cash - commission) / fill)
                if qty <= 0:
                    continue
                cost = qty * fill + commission
                cash -= cost
                pos[j] = {"qty": qty, "entry": fill, "cost": cost, "date": dates[i], "peak": fill}
        for j, p in pos.items():  # highest price since entry, for tomorrow's trailing stop
            if not np.isnan(hi[i, j]):
                p["peak"] = max(p["peak"], hi[i, j])
        equity.append(cash + sum(p["qty"] * cf[i, j] for j, p in pos.items() if not np.isnan(cf[i, j])))

    curve = pd.Series(equity, index=dates, name="strategy")
    # benchmark: equal-weight buy & hold of symbols that trade on the first day
    first = close_ff.iloc[0]
    live = first.notna()
    bench = (close_ff.loc[:, live] / first[live]).mean(axis=1) * curve.iloc[0]
    bench.name = "buy_and_hold"
    tr = pd.DataFrame(trades)
    # positions still open at the end, valued at the last close (for the per-stock table only)
    still_open = {codes[j]: (p["qty"] * cf[-1, j] * sell_f - commission - p["cost"], p["cost"])
                  for j, p in pos.items()}
    by_symbol = per_symbol(tr, still_open, close_ff)
    return {"equity": curve, "benchmark": bench, "trades": tr, "by_symbol": by_symbol,
            "metrics": {**metrics(curve), **trade_stats(tr["return"] if len(tr) else []),
                        "stops": int((tr["reason"] == "stop").sum()) if len(tr) else 0,
                        "bench_return": round(bench.iloc[-1] / bench.iloc[0] - 1, 4),
                        "bench_cagr": metrics(bench)["cagr"],
                        "bench_max_drawdown": metrics(bench)["max_drawdown"]}}


def per_symbol(trades, still_open, close_ff):
    """How much each stock contributed inside the portfolio backtest.
    pnl = closed trades + the position still open at the end (open_pnl), in dollars.
    strat_return = every trade's return compounded (open position included), in %, so it can be
    compared with bh_return, the stock's own buy & hold over the same period."""
    rows = []
    for code in close_ff.columns:
        t = trades[trades["code"] == code] if len(trades) else trades
        open_pnl, open_cost = still_open.get(code, (0.0, 0.0))
        if not len(t) and code not in still_open:
            continue
        px = close_ff[code].dropna()
        rets = list(t["return"]) if len(t) else []
        if open_cost:
            rets.append(open_pnl / open_cost)
        rows.append({
            "code": code,
            "trades": len(t),
            "win_rate": round(float((t["return"] > 0).mean()), 4) if len(t) else None,
            "strat_return": round(float(np.prod([1 + r for r in rets]) - 1), 4) if rets else None,
            "avg_return": round(float(t["return"].mean()), 4) if len(t) else None,
            "pnl": round(float(t["pnl"].sum() if len(t) else 0.0) + open_pnl, 2),
            "open_pnl": round(open_pnl, 2),
            "stops": int((t["reason"] == "stop").sum()) if len(t) else 0,
            "bh_return": round(float(px.iloc[-1] / px.iloc[0] - 1), 4) if len(px) > 1 else None,
        })
    df = pd.DataFrame(rows)
    return df.sort_values("pnl", ascending=False).reset_index(drop=True) if len(df) else df


def metrics(curve):
    rets = curve.pct_change().dropna()
    years = max((curve.index[-1] - curve.index[0]).days / 365.25, 1e-9)
    total = curve.iloc[-1] / curve.iloc[0] - 1
    dd = (curve / curve.cummax() - 1).min()
    sd = rets.std()
    return {
        "total_return": round(total, 4),
        "cagr": round((1 + total) ** (1 / years) - 1, 4) if total > -1 else -1.0,
        "max_drawdown": round(dd, 4),
        "sharpe": round(rets.mean() / sd * np.sqrt(252), 2) if sd > 0 else 0.0,
    }


def trade_stats(returns):
    rt = np.asarray(returns, dtype=float)
    if len(rt) == 0:
        return {"trades": 0, "win_rate": None, "avg_win": None, "avg_loss": None,
                "payoff": None, "expectancy": None}
    wins, losses = rt[rt > 0], rt[rt <= 0]
    avg_w = float(wins.mean()) if len(wins) else 0.0
    avg_l = float(losses.mean()) if len(losses) else 0.0
    return {
        "trades": len(rt),
        "win_rate": round(len(wins) / len(rt), 4),
        "avg_win": round(avg_w, 4),
        "avg_loss": round(avg_l, 4),
        "payoff": round(avg_w / -avg_l, 2) if avg_l < 0 else None,
        "expectancy": round(float(rt.mean()), 4),  # average net return per trade
    }


RANK_BY = "sharpe"  # optimizer target: risk-adjusted return, not win rate


def evaluate(data, strategy, split, start=None, end=None, **kw):
    """In-sample (start..split) and out-of-sample (split..end) runs, each starting flat."""
    ins = simulate(data, strategy, start=start, end=pd.Timestamp(split) - pd.Timedelta(days=1), **kw)
    oos = simulate(data, strategy, start=split, end=end, **kw)
    row = {"strategy": strategy.NAME, "params": strategy.params}
    for tag, r in (("is", ins), ("oos", oos)):
        m = r["metrics"]
        for k in ("cagr", "max_drawdown", "sharpe", "win_rate", "trades", "bench_cagr"):
            row[f"{tag}_{k}"] = m[k]
    return row


def forward_select(data, strategy_cls, split, start=None, end=None, on_progress=None,
                   max_factors=4, min_gain=0.02, tops=(10, 5), **kw):
    """Factor selection for multi-factor strategies, using in-sample Sharpe only:
    try each factor alone, keep the best, then add one factor at a time while it improves
    in-sample Sharpe by at least `min_gain`. Equal weights. Far fewer combinations than a
    full grid, so less chance of fitting noise. Every tried combination is returned."""
    factors = list(strategy_cls.FACTORS)
    zero = {f"w_{f}": 0 for f in factors}
    total = sum(len(factors) - k for k in range(max_factors)) + len(tops) - 1
    rows, chosen, best, n = [], [], -np.inf, 0

    def run(fs, top):
        nonlocal n
        p = {**zero, **{f"w_{f}": 1 for f in fs}, "top": top, "trend_filter": 1}
        row = evaluate(data, strategy_cls(**p), split, start, end, **kw)
        row["factors"] = " + ".join(fs)
        rows.append(row)
        n += 1
        if on_progress:
            on_progress(n, total)
        return row

    while len(chosen) < max_factors:
        trials = [(run(chosen + [f], tops[0])["is_" + RANK_BY], f) for f in factors if f not in chosen]
        score, f = max(trials)
        if score < best + min_gain:
            break
        chosen.append(f)
        best = score
    for t in tops[1:]:
        run(chosen, t)
    return pd.DataFrame(rows).sort_values(f"is_{RANK_BY}", ascending=False).reset_index(drop=True)


def optimize(data, strategy_cls, split, start=None, end=None, on_progress=None, **kw):
    """Grid-search parameters, ranked by in-sample Sharpe only; OOS columns are the honest test.
    Strategies with SEARCH = "forward" use forward_select instead of a full grid."""
    if getattr(strategy_cls, "SEARCH", "grid") == "forward":
        return forward_select(data, strategy_cls, split, start, end, on_progress, **kw)
    rows = []
    grid = list(strategy_cls.grid())
    for n, p in enumerate(grid, 1):
        rows.append(evaluate(data, strategy_cls(**p), split, start, end, **kw))
        if on_progress:
            on_progress(n, len(grid))
    return pd.DataFrame(rows).sort_values(f"is_{RANK_BY}", ascending=False).reset_index(drop=True)


def compare(data, strategies, split, start=None, end=None, **kw):
    return pd.DataFrame([evaluate(data, s, split, start, end, **kw) for s in strategies])


def synthetic_bars(n=750, seed=0, start_price=100.0):
    """Random-walk OHLC data, for trying the pipeline without a data source."""
    rng = np.random.default_rng(seed)
    close = start_price * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n)))
    open_ = np.concatenate([[start_price], close[:-1]]) * (1 + rng.normal(0, 0.003, n))
    idx = pd.bdate_range("2022-01-03", periods=n)
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.005,
                         "low": np.minimum(open_, close) * 0.995, "close": close,
                         "volume": rng.integers(1e5, 1e6, n)}, index=idx)
