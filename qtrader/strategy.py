"""Strategies.

Interface (all causal: the value on bar t uses only data up to and including t):
  signals(bars) -> Series of 0/1   1 = want to hold, 0 = want to be flat
  scores(bars)  -> Series           ranks candidates when slots are limited (lower = better)
  describe(bars) -> str             human-readable reason for the latest bar
  warmup                            bars needed before signals are meaningful
  GRID                              parameter grid used by the optimizer
Add a class with the same interface and register it in STRATEGIES.
"""
import itertools

import numpy as np
import pandas as pd


def rsi(close: pd.Series, n: int) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    down = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / down.replace(0, np.nan))


class Strategy:
    NAME = ""
    TITLE = ""
    DEFAULTS: dict = {}
    GRID: dict = {}

    def __init__(self, **params):
        unknown = set(params) - set(self.DEFAULTS)
        if unknown:
            raise ValueError(f"unknown parameters for {self.NAME}: {unknown}")
        self.params = {**self.DEFAULTS, **params}
        self.__dict__.update(self.params)

    @classmethod
    def grid(cls):
        keys = list(cls.GRID)
        for combo in itertools.product(*(cls.GRID[k] for k in keys)):
            p = dict(zip(keys, combo))
            if cls.valid(p):
                yield p

    @staticmethod
    def valid(p):
        return True

    def label(self):
        return f"{self.NAME}(" + ", ".join(f"{k}={v}" for k, v in self.params.items()) + ")"

    def panel(self, data):
        """All symbols at once: {code: bars} -> (signals, scores) DataFrames (dates × codes).
        Per-symbol strategies just stack their own series; cross-sectional ones override this."""
        sig = pd.DataFrame({c: self.signals(b) for c, b in data.items()}).sort_index()
        sc = pd.DataFrame({c: self.scores(b) for c, b in data.items()}).sort_index()
        return sig, sc

    def explain(self, code, data):
        """Reason text for the latest bar of `code` (call after panel())."""
        return self.describe(data[code])


class SmaCross(Strategy):
    """Trend following: hold while fast SMA > slow SMA."""
    NAME, TITLE = "sma", "Moving-average trend"
    DEFAULTS = {"fast": 20, "slow": 50}
    GRID = {"fast": [10, 20, 50], "slow": [50, 100, 200]}

    @staticmethod
    def valid(p):
        return p["fast"] < p["slow"]

    def __init__(self, **params):
        super().__init__(**params)
        if self.fast >= self.slow:
            raise ValueError("fast must be < slow")

    @property
    def warmup(self):
        return self.slow

    def _ratio(self, close):
        return close.rolling(self.fast).mean() / close.rolling(self.slow).mean() - 1

    def signals(self, bars):
        r = self._ratio(bars["close"])
        return (r > 0).astype(float).where(r.notna(), 0.0)

    def scores(self, bars):
        return -self._ratio(bars["close"])

    def describe(self, bars):
        return f"sma{self.fast}/sma{self.slow} gap {self._ratio(bars['close']).iloc[-1]:+.1%}"


class RsiReversion(Strategy):
    """Buy sharp short-term dips inside an uptrend, sell on the bounce.
    Enter: RSI(n) < entry and close > SMA(trend). Exit: close > SMA(exit_sma) or after max_hold bars."""
    NAME, TITLE = "rsi", "RSI dip-buying"
    DEFAULTS = {"n": 2, "entry": 10, "trend": 200, "exit_sma": 5, "max_hold": 10}
    GRID = {"n": [2, 3], "entry": [5, 10, 20], "trend": [200], "exit_sma": [5, 10], "max_hold": [5, 10]}

    @property
    def warmup(self):
        return self.trend + 1

    def signals(self, bars):
        close = bars["close"]
        r = rsi(close, self.n).values
        trend = close.rolling(self.trend).mean().values
        ex = close.rolling(self.exit_sma).mean().values
        c = close.values
        out = np.zeros(len(c))
        held = 0
        for i in range(len(c)):
            if held:
                if c[i] > ex[i] or held >= self.max_hold:
                    held = 0
                else:
                    held += 1
                    out[i] = 1.0
            elif not np.isnan(trend[i]) and c[i] > trend[i] and r[i] < self.entry:
                held = 1
                out[i] = 1.0
        return pd.Series(out, index=bars.index)

    def scores(self, bars):
        return rsi(bars["close"], self.n)

    def describe(self, bars):
        c = bars["close"]
        return (f"rsi{self.n}={rsi(c, self.n).iloc[-1]:.1f}, close {c.iloc[-1]:.2f} "
                f"vs sma{self.trend} {c.rolling(self.trend).mean().iloc[-1]:.2f}")


class Momentum(Strategy):
    """Hold the strongest stocks: past `lookback`-day return > 0 and close > SMA(trend).
    When slots are limited, the highest return wins."""
    NAME, TITLE = "mom", "Momentum"
    DEFAULTS = {"lookback": 126, "trend": 100}
    GRID = {"lookback": [63, 126, 252], "trend": [50, 100, 200]}

    @property
    def warmup(self):
        return max(self.lookback, self.trend) + 1

    def _roc(self, close):
        return close / close.shift(self.lookback) - 1

    def signals(self, bars):
        c = bars["close"]
        roc, sma = self._roc(c), c.rolling(self.trend).mean()
        sig = ((roc > 0) & (c > sma)).astype(float)
        return sig.where(roc.notna() & sma.notna(), 0.0)

    def scores(self, bars):
        return -self._roc(bars["close"])

    def describe(self, bars):
        return f"{self.lookback}-day return {self._roc(bars['close']).iloc[-1]:+.1%}"


class Breakout(Strategy):
    """Donchian breakout: enter when close breaks the highest high of the last `entry` days,
    exit when close breaks the lowest low of the last `exit` days."""
    NAME, TITLE = "breakout", "Breakout"
    DEFAULTS = {"entry": 55, "exit": 20}
    GRID = {"entry": [20, 55, 100], "exit": [10, 20, 50]}

    @staticmethod
    def valid(p):
        return p["exit"] < p["entry"]

    @property
    def warmup(self):
        return self.entry + 1

    def signals(self, bars):
        c = bars["close"].values
        hi = bars["high"].rolling(self.entry).max().shift(1).values
        lo = bars["low"].rolling(self.exit).min().shift(1).values
        out = np.zeros(len(c))
        held = False
        for i in range(len(c)):
            if held and c[i] < lo[i]:
                held = False
            elif not held and not np.isnan(hi[i]) and c[i] > hi[i]:
                held = True
            out[i] = 1.0 if held else 0.0
        return pd.Series(out, index=bars.index)

    def scores(self, bars):
        c = bars["close"]
        return -(c / c.shift(20) - 1)

    def describe(self, bars):
        hi = bars["high"].rolling(self.entry).max().shift(1).iloc[-1]
        return f"close {bars['close'].iloc[-1]:.2f} vs {self.entry}-day high {hi:.2f}"


class MultiFactor(Strategy):
    """Rank every stock against the others on several price factors and hold the best.

    Factors (each turned into a cross-sectional percentile rank, -0.5..+0.5, on every day):
      mom   12-1 month momentum: return from 252 to 21 trading days ago (higher = better)
      vol   63-day volatility of daily returns (lower = better)
      trend distance above the 200-day average (higher = better)
      rev   last 5 days' return (lower = better: short-term reversal)
      mom3   3-month return (higher = better)
      high52 closeness to the 52-week high (higher = better)
      maxret biggest single-day gain in the last 21 days (lower = better: avoid "lottery" stocks)
      beta   252-day beta to the equal-weight average of all stocks (lower = better)
      overnight  sum of the last 63 days' overnight returns, previous close → open, i.e. what
             happened in after-hours, overnight and pre-market trading (higher = better)
    composite = Σ weight × rank. With trend_filter=1 only stocks above their 200-day average qualify.
    Rebalanced on the first trading day of each month: the `top` highest composites get signal 1
    until the next rebalance. Entries are taken best-first up to MAX_POSITIONS, so top > MAX_POSITIONS
    acts as a buffer: a holding is only sold when it drops out of the top `top`.
    The optimizer picks factors by forward selection (SEARCH = "forward"), not a full grid.
    """
    NAME, TITLE = "multi", "Multi-factor"
    DEFAULTS = {"w_mom": 1.0, "w_vol": 1.0, "w_trend": 0.5, "w_rev": 0.0,
                "w_mom3": 0.0, "w_high52": 0.0, "w_maxret": 0.0, "w_beta": 0.0, "w_overnight": 0.0,
                "top": 10, "trend_filter": 1}
    GRID = {"w_mom": [0, 1], "w_vol": [0, 1], "w_trend": [0, 1], "w_rev": [0, 0.5],
            "top": [5, 10], "trend_filter": [1]}
    FACTORS = ("mom", "vol", "trend", "rev", "mom3", "high52", "maxret", "beta", "overnight")
    SEARCH = "forward"

    @staticmethod
    def valid(p):
        return any(p.get(f"w_{f}", 0) > 0 for f in MultiFactor.FACTORS)

    @property
    def warmup(self):
        return 253

    def _factors(self, close, high, open_=None):
        """All factors oriented so that higher = better. Only the weighted ones are computed."""
        rets = close.pct_change(fill_method=None)

        def beta():
            m = rets.mean(axis=1)  # equal-weight "market" of the universe
            cov = rets.mul(m, axis=0).rolling(252).mean() - rets.rolling(252).mean().mul(m.rolling(252).mean(), axis=0)
            return -cov.div(m.rolling(252).var(ddof=0), axis=0)

        make = {
            "mom": lambda: close.shift(21) / close.shift(252) - 1,
            "vol": lambda: -rets.rolling(63).std(),
            "trend": lambda: close / close.rolling(200).mean() - 1,
            "rev": lambda: -(close / close.shift(5) - 1),
            "mom3": lambda: close / close.shift(63) - 1,
            "high52": lambda: close / high.rolling(252).max() - 1,
            "maxret": lambda: -rets.rolling(21).max(),
            "beta": beta,
            "overnight": lambda: (open_ / close.shift(1) - 1).rolling(63).sum(),
        }
        need = {n for n in self.FACTORS if self.params[f"w_{n}"]} | {"trend", "mom"}  # trend: filter; mom: explain
        return {n: make[n]() for n in need}

    def panel(self, data):
        close = pd.DataFrame({c: b["close"] for c, b in data.items()}).sort_index()
        high = pd.DataFrame({c: b["high"] for c, b in data.items()}).sort_index()
        open_ = pd.DataFrame({c: b["open"] for c, b in data.items()}).sort_index()
        f = self._factors(close, high, open_)
        comp = None
        for name in self.FACTORS:
            w = self.params[f"w_{name}"]
            if w:
                z = f[name].rank(axis=1, pct=True) - 0.5
                comp = w * z if comp is None else comp + w * z
        ok = comp.notna()
        if self.trend_filter:
            ok &= f["trend"] > 0
        rank = comp.where(ok).rank(axis=1, ascending=False, method="first")  # ties can't exceed `top`
        member = (rank <= self.top).astype(float)
        months = close.index.to_period("M")
        rebalance = pd.Series(months != months.shift(1), index=close.index)
        sig = member.where(rebalance, axis=0).ffill().fillna(0.0)
        sig = sig.where(close.notna())  # no signal where the stock has no bar
        self._last = {"comp": comp, "rank": rank, "factors": f, "eligible": ok.sum(axis=1)}
        return sig, -comp

    def explain(self, code, data):
        L = self._last
        comp, rank = L["comp"][code].dropna(), L["rank"][code].dropna()
        if not len(comp):
            return "multi-factor: not enough history"
        d = comp.index[-1]
        parts = [f"{k} {L['factors'][k][code].get(d, float('nan')):+.1%}" for k in ("mom", "trend")]
        r = f"rank {int(rank.iloc[-1])}/{int(L['eligible'].get(d, 0))}" if len(rank) else "not eligible"
        return f"multi-factor {r}, score {comp.iloc[-1]:+.2f} ({', '.join(parts)})"

    # per-symbol interface is not meaningful for a cross-sectional strategy
    def signals(self, bars):
        raise NotImplementedError("MultiFactor ranks across stocks; use panel()")

    scores = describe = signals


STRATEGIES = {cls.NAME: cls for cls in (RsiReversion, SmaCross, Momentum, Breakout, MultiFactor)}


def make_strategy(name_or_settings, params=None):
    """make_strategy('rsi', {...}) or make_strategy(settings)."""
    if not isinstance(name_or_settings, str):
        s = name_or_settings
        name_or_settings, params = s.strategy, (s.params or {}).get(s.strategy, {})
    return STRATEGIES[name_or_settings](**(params or {}))
