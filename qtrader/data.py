"""Daily bar cache: fetch once from moomoo, keep a CSV per symbol under state/bars.

Re-downloading a symbol you already fetched in the last 30 days does not use
extra history quota, but the cache keeps research fast and gentle on rate limits.
"""
import os
import time

import pandas as pd

HISTORY_START = "2016-01-01"


class BarStore:
    def __init__(self, broker, cache_dir, max_age_hours=12, pause=0.6):
        self.broker, self.dir, self.max_age, self.pause = broker, cache_dir, max_age_hours * 3600, pause
        os.makedirs(cache_dir, exist_ok=True)

    def _path(self, code):
        return os.path.join(self.dir, code.replace(".", "_") + ".csv")

    def get(self, code):
        p = self._path(code)
        if os.path.exists(p) and time.time() - os.path.getmtime(p) < self.max_age:
            return pd.read_csv(p, index_col=0, parse_dates=True)
        bars = self.broker.daily_bars(code, start=HISTORY_START)
        bars.to_csv(p)
        time.sleep(self.pause)
        return bars

    def get_many(self, codes, on_skip=print):
        out = {}
        for c in codes:
            try:
                out[c] = self.get(c)
            except Exception as e:  # noqa: BLE001
                on_skip(f"{c}: skipped ({e})")
        return out
