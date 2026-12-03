"""Thin wrapper around moomoo OpenAPI (requires OpenD running and logged in).

Safety: defaults to the SIMULATE (paper) environment. REAL is refused unless the
environment variable QT_ALLOW_REAL=YES is also set, and trading must still be
unlocked by you in OpenD. This code never handles your trading password.
"""
import logging
import os
import socket
import time

import pandas as pd

log = logging.getLogger(__name__)
RATE_LIMIT_RETRIES, RATE_LIMIT_WAIT = 6, 6  # up to ~36 s of waiting per request


class BrokerError(RuntimeError):
    pass


class MoomooBroker:
    def __init__(self, settings):
        import moomoo as mm  # imported lazily so backtests don't need it
        self.mm, self.s = mm, settings
        if settings.trd_env == "REAL":
            if os.environ.get("QT_ALLOW_REAL") != "YES":
                raise BrokerError("REAL trading refused: set QT_ALLOW_REAL=YES yourself to enable it")
            self.trd_env = mm.TrdEnv.REAL
            log.warning("*** REAL TRADING ENVIRONMENT ***")
        elif settings.trd_env == "SIMULATE":
            self.trd_env = mm.TrdEnv.SIMULATE
        else:
            raise BrokerError(f"unknown trd_env {settings.trd_env}")
        # moomoo's SDK keeps retrying forever if OpenD isn't there; fail fast with a clear message
        try:
            socket.create_connection((settings.host, settings.port), timeout=3).close()
        except OSError:
            raise BrokerError("OpenD is not running: open moomoo OpenD and log in") from None
        self.quote = mm.OpenQuoteContext(host=settings.host, port=settings.port)
        self.trade = mm.OpenSecTradeContext(
            filter_trdmarket=mm.TrdMarket.US, host=settings.host, port=settings.port,
            security_firm=getattr(mm.SecurityFirm, settings.security_firm))

    def close(self):
        for ctx in (self.quote, self.trade):
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass

    def _ok(self, ret, data, what):
        if ret != self.mm.RET_OK:
            raise BrokerError(f"{what} failed: {data}")
        return data

    # --- market data ---
    def daily_bars(self, code, start=None, end=None, max_count=1000):
        # moomoo treats a missing end as start+365 days, so default end to today
        end = end or pd.Timestamp.today().strftime("%Y-%m-%d")
        frames, key = [], None
        while True:
            for attempt in range(RATE_LIMIT_RETRIES + 1):
                ret, data, next_key = self.quote.request_history_kline(
                    code, start=start, end=end, ktype=self.mm.KLType.K_DAY,
                    autype=self.mm.AuType.QFQ, max_count=max_count, page_req_key=key)
                # moomoo allows 60 history requests per 30 s (shared by everything on this
                # account); wait and retry instead of silently skipping the stock
                if ret != self.mm.RET_OK and "frequency" in str(data) and attempt < RATE_LIMIT_RETRIES:
                    log.info("%s: moomoo rate limit, waiting %ss", code, RATE_LIMIT_WAIT)
                    time.sleep(RATE_LIMIT_WAIT)
                    continue
                break
            frames.append(self._ok(ret, data, f"history kline {code}"))
            key = next_key
            if key is None:
                break
        df = pd.concat(frames)
        df.index = pd.to_datetime(df["time_key"])
        return df[["open", "high", "low", "close", "volume"]].astype(float)

    def last_price(self, code):
        return self.last_prices([code])[code]

    def last_prices(self, codes):
        data = self._ok(*self.quote.get_market_snapshot(list(codes)), "snapshot")
        return dict(zip(data["code"], data["last_price"].astype(float)))

    def day_changes(self, codes):
        """{code: today's % change vs previous close} from the live snapshot."""
        data = self._ok(*self.quote.get_market_snapshot(list(codes)), "snapshot")
        return {r["code"]: float(r["last_price"]) / float(r["prev_close_price"]) - 1
                for r in data.to_dict("records") if float(r.get("prev_close_price") or 0) > 0}

    def earnings_history(self, code, periods=50):
        """DataFrame(date, pub_type) of past earnings reports (equities only)."""
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            ret, data = self.quote.get_financials_earnings_price_move(code, period_count=periods)
            if ret != self.mm.RET_OK and "frequen" in str(data).lower() and attempt < RATE_LIMIT_RETRIES:
                log.info("%s: moomoo rate limit (earnings), waiting %ss", code, RATE_LIMIT_WAIT)
                time.sleep(RATE_LIMIT_WAIT)
                continue
            break
        data = self._ok(ret, data, f"earnings history {code}")
        ev = data[["pub_trading_day_str", "pub_type"]].drop_duplicates()
        return ev.rename(columns={"pub_trading_day_str": "date"}).astype(str).reset_index(drop=True)

    def earnings_calendar(self, start, end):
        """[(code, date, pub_type)] for US reports between start and end (max 7 days apart)."""
        data = self._ok(*self.quote.get_earnings_calendar(self.mm.Market.US, begin_date=start, end_date=end),
                        "earnings calendar")
        return [(r["security"], str(r["earnings_date"])[:10], r["pub_type"]) for r in data.to_dict("records")]

    def quotes(self, codes):
        """{code: {last, open, prev_close, pre, after, overnight}} from the live snapshot.
        open is 0 before today's first trade; extended-hours prices are 0 when there was none."""
        if not codes:
            return {}
        data = self._ok(*self.quote.get_market_snapshot(list(codes)), "snapshot")
        f = lambda r, k: float(r.get(k) or 0)  # noqa: E731
        return {r["code"]: {"last": f(r, "last_price"), "open": f(r, "open_price"),
                            "prev_close": f(r, "prev_close_price"), "pre": f(r, "pre_price"),
                            "after": f(r, "after_price"), "overnight": f(r, "overnight_price")}
                for r in data.to_dict("records")}

    def todays_orders(self):
        """Today's orders on this account (code, side, qty, filled qty, avg fill price, status, remark)."""
        data = self._ok(*self.trade.order_list_query(trd_env=self.trd_env), "today's orders")
        cols = [c for c in ("code", "trd_side", "qty", "dealt_qty", "dealt_avg_price", "price",
                            "order_status", "remark", "create_time") if c in data.columns]
        return data[cols]

    def watchlist(self, group):
        """US codes in a moomoo watchlist group (read-only)."""
        data = self._ok(*self.quote.get_user_security(group), f"watchlist '{group}'")
        return [c for c in data["code"] if c.startswith("US.")]

    def kl_quota(self):
        """(used, remaining, codes already counted) for the 30-day history-kline quota."""
        ret, data = self.quote.get_history_kl_quota(get_detail=True)
        self._ok(ret, data, "kline quota")
        used, remain, detail = data
        return used, remain, {d["code"] for d in detail}

    # --- account ---
    def _accinfo(self):
        data = self._ok(*self.trade.accinfo_query(trd_env=self.trd_env, currency="USD"), "accinfo")
        return data.iloc[0]

    def total_assets(self):
        return float(self._accinfo()["total_assets"])

    def market_value(self):
        return float(self._accinfo()["market_val"])

    def positions(self):
        data = self._ok(*self.trade.position_list_query(trd_env=self.trd_env), "positions")
        if not len(data):
            return {}
        data = data[data["qty"] > 0]
        return {c: int(q) for c, q in data.groupby("code")["qty"].sum().items()}

    def account_summary(self):
        a = self._accinfo()
        return {k: float(a[k]) for k in ("total_assets", "cash", "market_val") if k in a}

    def positions_table(self):
        data = self._ok(*self.trade.position_list_query(trd_env=self.trd_env), "positions")
        if not len(data):
            return data
        data = data[data["qty"] > 0]
        cols = [c for c in ("code", "stock_name", "qty", "cost_price", "nominal_price",
                            "market_val", "pl_ratio", "pl_val") if c in data.columns]
        data = data[cols].copy()
        # OpenD's position prices can lag (very noticeably on paper accounts), so re-price with the
        # live quote: P/L on screen and the stop-loss checks then use real-time prices.
        try:
            live = self.quotes(list(data["code"]))
        except BrokerError as e:
            log.warning("live quotes unavailable, using OpenD's position prices: %s", e)
            return data
        for i, r in data.iterrows():
            px = live.get(r["code"], {}).get("last", 0)
            if px > 0:
                data.at[i, "nominal_price"] = px
                data.at[i, "market_val"] = px * r["qty"]
                data.at[i, "pl_val"] = (px - r["cost_price"]) * r["qty"]
                data.at[i, "pl_ratio"] = (px / r["cost_price"] - 1) * 100 if r["cost_price"] else 0.0  # in %
        return data

    def position_qty(self, code):
        return self.positions().get(code, 0)

    def trading_days(self, start, end):
        """{'YYYY-MM-DD': 'WHOLE' | 'MORNING' | 'AFTERNOON'} for US exchanges."""
        data = self._ok(*self.quote.request_trading_days(
            market=self.mm.TradeDateMarket.US, start=start, end=end), "trading days")
        return {d["time"]: d["trade_date_type"] for d in data}

    # --- orders ---
    def order_info(self, order_id):
        """(status, qty, dealt_qty) for one order."""
        data = self._ok(*self.trade.order_list_query(order_id=order_id, trd_env=self.trd_env),
                        f"order {order_id}")
        if not len(data):
            # today's list may not include it any more; check history
            data = self._ok(*self.trade.history_order_list_query(trd_env=self.trd_env),
                            "order history")
            data = data[data["order_id"].astype(str) == str(order_id)]
            if not len(data):
                return "UNKNOWN", 0, 0
        r = data.iloc[0]
        return str(r["order_status"]), int(r["qty"]), int(r["dealt_qty"])

    def cancel(self, order_id):
        self._ok(*self.trade.modify_order(self.mm.ModifyOrderOp.CANCEL, order_id, 0, 0,
                                          trd_env=self.trd_env), f"cancel {order_id}")

    def place_limit(self, code, side, qty, price):
        trd_side = self.mm.TrdSide.BUY if side == "BUY" else self.mm.TrdSide.SELL
        data = self._ok(*self.trade.place_order(
            price=round(price, 2), qty=qty, code=code, trd_side=trd_side,
            order_type=self.mm.OrderType.NORMAL, trd_env=self.trd_env,
            remark="qtrader"), f"place_order {side} {qty} {code}")
        return str(data["order_id"].iloc[0])
