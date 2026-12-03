"""Earnings dates, used to avoid opening a position just before a company reports.

A report "hits" the price on its reaction day:
  * before the open (PRE_MARKET / BEFORE)  -> that same trading day
  * after the close (AFTER_MARKET / AFTER)  -> the next trading day
  * unknown or during the session          -> both days (to be safe)
The filter blocks new entries when a reaction day falls within the next N trading days
(today included). Positions already held are not affected.

History (for backtests) comes from moomoo's per-stock earnings history, cached in
state/earnings/<code>.csv and refreshed weekly. Upcoming dates (for live trading) come from
moomoo's earnings calendar.
"""
import logging
import os
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
CACHE_DAYS = 7


def _kind(pub_type):
    t = str(pub_type).upper()
    if "PRE" in t or "BEFORE" in t:
        return "before"
    if "AFTER" in t:
        return "after"
    return "unknown"


def reaction_days(events, trading_days):
    """events: [(YYYY-MM-DD, pub_type)]; trading_days: sorted DatetimeIndex.
    Returns the set of trading-day positions (indexes into trading_days) that react."""
    out = set()
    for d, typ in events:
        i = int(trading_days.searchsorted(pd.Timestamp(d)))  # first trading day >= d
        if i >= len(trading_days):
            continue
        same_day = trading_days[i] == pd.Timestamp(d)
        k = _kind(typ)
        if k == "before":
            out.add(i)
        elif k == "after":
            out.add(i + 1 if same_day else i)
        else:
            out.update({i, i + 1} if same_day else {i})
    return {i for i in out if i < len(trading_days)}


def blocked_mask(earnings, codes, dates, days):
    """Boolean array (len(dates) × len(codes)): True where a new entry is blocked because a
    reaction day falls within [today, today + days] trading days."""
    mask = np.zeros((len(dates), len(codes)), dtype=bool)
    if not days or not earnings:
        return mask
    for j, c in enumerate(codes):
        for r in reaction_days(earnings.get(c, []), dates):
            mask[max(r - days, 0): r + 1, j] = True
    return mask


class EarningsStore:
    def __init__(self, broker, cache_dir, pause=0.6):
        self.broker, self.dir, self.pause = broker, cache_dir, pause
        self.failed = set()  # codes whose history couldn't be fetched this time
        os.makedirs(cache_dir, exist_ok=True)

    def _path(self, code):
        return os.path.join(self.dir, code.replace(".", "_") + ".csv")

    def history(self, code):
        """[(date, pub_type)] for past reports; [] for ETFs or when unavailable."""
        p = self._path(code)
        if os.path.exists(p) and time.time() - os.path.getmtime(p) < CACHE_DAYS * 86400:
            df = pd.read_csv(p, dtype=str)
        else:
            try:
                df = self.broker.earnings_history(code)
            except Exception as e:  # noqa: BLE001
                if "equities" not in str(e):  # a real error: don't cache it, try again next time
                    log.warning("%s: earnings history unavailable for now: %s", code, str(e)[:120])
                    self.failed.add(code)
                    return []
                log.info("%s: no earnings (not a stock)", code)  # ETFs: cache "none"
                df = pd.DataFrame(columns=["date", "pub_type"])
            finally:
                time.sleep(self.pause)
            df.to_csv(p, index=False)
        return [(r["date"], r["pub_type"]) for r in df.to_dict("records") if isinstance(r["date"], str)]

    def history_many(self, codes):
        return {c: self.history(c) for c in codes}


def upcoming(broker, start, days_ahead=14):
    """{code: [(date, pub_type)]} for reports from `start` over the next `days_ahead` calendar days
    (the calendar API allows at most 7 days per request)."""
    out = {}
    d0 = date.fromisoformat(start)
    for k in range(0, days_ahead, 7):
        a, b = d0 + timedelta(days=k), d0 + timedelta(days=min(k + 6, days_ahead - 1))
        for r in broker.earnings_calendar(a.isoformat(), b.isoformat()):
            out.setdefault(r[0], []).append((r[1], r[2]))
    return out
