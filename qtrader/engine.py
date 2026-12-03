"""Live engine. Call tick() every minute or so; it does nothing outside US trading
sessions (holidays and half days come from moomoo's trading calendar).

During a session, every tick:
  * manage orders: unfilled after ORDER_TIMEOUT_MIN -> cancel, then re-place the
    unfilled remainder at a fresh price (up to MAX_REPRICES times, same day only)
  * stop-loss: a position whose price is STOP_LOSS_PCT below its cost is sold; the
    symbol is then blocked until its signal resets (same rule as the backtest)
Once per day after RUN_AFTER (ET), using *completed* daily bars (= the backtest):
  1. sell positions whose signal is 0
  2. buy symbols with signal 1 (not held / pending / cooling down), best score first,
     until MAX_POSITIONS; each sized at MAX_POSITION_PCT of total assets
Every order passes the risk manager first and is written to state/orders.csv.
"""
import csv
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from .broker import BrokerError
from .notify import Notifier
from .risk import RiskManager
from .strategy import make_strategy

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
JOURNAL_FIELDS = ["time", "env", "code", "side", "qty", "ref_price", "limit", "order_id", "status", "reason"]
SESSIONS = {"WHOLE": (570, 960), "MORNING": (570, 780), "AFTERNOON": (780, 960)}  # minutes after midnight ET
DONE = {"FILLED_ALL"}
TERMINAL = {"CANCELLED_ALL", "CANCELLED_PART", "FAILED", "SUBMIT_FAILED", "DELETED", "DISABLED",
            "FILL_CANCELLED", "TIMEOUT"}


REPORT_DELAY_MIN = 10  # daily report this many minutes after the close
HISTORY_DAYS = 560  # calendar days of history fetched for live signals (> 252 trading days + warm-up)


def read_universe_file(path):
    """Codes from a text file, one per line; '#' starts a comment. Missing file -> []."""
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [ln.split("#")[0].strip() for ln in f if ln.split("#")[0].strip()]


def _minutes(hhmm):
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def market_hours(now_et, run_after="09:35"):
    """Weekday-only approximation, used for display when the calendar isn't loaded."""
    if now_et.weekday() >= 5:
        return False
    t = now_et.hour * 60 + now_et.minute
    return _minutes(run_after) <= t < 16 * 60


def target_qty(exposure, total_assets, max_position_pct, price):
    return math.floor(total_assets * max_position_pct * exposure / price)


class Engine:
    def __init__(self, settings, broker, strategy=None, notifier=None, request_pause=0.6):
        self.s, self.broker = settings, broker
        self.strategy = strategy or make_strategy(settings)
        self.notify = notifier or Notifier(settings.telegram_token, settings.telegram_chat_id,
                                           discord_webhook=settings.discord_webhook)
        self.risk = RiskManager(settings)
        self.request_pause = request_pause  # moomoo rate-limits history requests
        os.makedirs(settings.state_dir, exist_ok=True)
        self.state_path = os.path.join(settings.state_dir, "state.json")
        self.book_path = os.path.join(settings.state_dir, "book.json")
        self.journal_path = os.path.join(settings.state_dir, "orders.csv")
        self._cal = {}
        self._clock = None  # "now" of the current call; orders are stamped with it
        self.last_scan = None  # full ranking from the latest daily scan (shown in the app)
        self.on_progress = None  # optional callback(n, total) while downloading bars for a scan
        self.last_report = None  # text of the latest daily report

    # ---------- persistence ----------
    def _load_state(self, today):
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                st = json.load(f)
            if st.get("date") == today:
                return st
        return {"date": today, "day_start_assets": None, "orders_today": 0, "done": False}

    def _save_state(self, st):
        with open(self.state_path, "w") as f:
            json.dump(st, f, indent=2)

    def load_book(self):
        """Persistent across days: orders we're tracking and symbols cooling down after a stop."""
        if os.path.exists(self.book_path):
            with open(self.book_path) as f:
                book = json.load(f)
            book.setdefault("owned", {})
            return book
        return {"open_orders": [], "cooldown": [], "owned": {}}

    def _save_book(self, book):
        with open(self.book_path, "w") as f:
            json.dump(book, f, indent=2)

    def _journal(self, row):
        new = not os.path.exists(self.journal_path)
        with open(self.journal_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)

    def _env_tag(self):
        return "LIVE" if self.s.trd_env == "REAL" else "paper"

    # ---------- calendar ----------
    def session(self, now_et):
        """(open_min, close_min) for today's US session, or None if the market is closed all day."""
        day = now_et.date()
        key = day.isoformat()
        if key not in self._cal:
            days = self.broker.trading_days((day - timedelta(days=3)).isoformat(),
                                            (day + timedelta(days=30)).isoformat())
            for k in range(-3, 31):
                d = (day + timedelta(days=k)).isoformat()
                self._cal[d] = days.get(d)
        return SESSIONS.get(self._cal[key])

    # ---------- main loop step ----------
    def tick(self, now_et=None):
        now_et = self._clock = now_et or datetime.now(ET)
        sess = self.session(now_et)
        if not sess:
            return []
        t = now_et.hour * 60 + now_et.minute
        if not sess[0] <= t < sess[1]:
            self.extended_alerts(now_et)
        if t >= sess[1] + REPORT_DELAY_MIN:
            if not self._load_state(now_et.date().isoformat()).get("report_done"):
                self.daily_report(now_et)
            return []
        if not sess[0] <= t < sess[1]:
            return []
        st = self._load_state(now_et.date().isoformat())
        if st["day_start_assets"] is None:
            st["day_start_assets"] = self.broker.total_assets()
            self._save_state(st)
        self.manage_orders(now_et)
        if self.risk.kill_switch_on():
            return []
        self.check_stops(now_et)
        if t >= _minutes(self.s.run_after):
            return self.run_once(now_et)
        return []

    def daily_report(self, now_et=None):
        """Build, save and send today's close report (also callable any time from the app)."""
        from . import report
        now_et = now_et or datetime.now(ET)
        text, record = report.build(self, now_et)
        path = report.save(self, now_et, text, record)
        st = self._load_state(now_et.date().isoformat())
        st["report_done"] = True
        self._save_state(st)
        self.notify.send(text)
        log.info("daily report written to %s", path)
        try:
            if self.last_trading_day_of_week(now_et):
                weekly = report.build_weekly(self, now_et)
                wpath = report.save_weekly(self, now_et, weekly)
                self.notify.send(weekly)
                log.info("weekly report written to %s", wpath)
                text = text + "\n\n" + weekly
        except Exception as e:  # noqa: BLE001  the daily report must never fail because of the weekly one
            log.warning("weekly report skipped: %s", e)
        self.last_report = text
        return text

    def last_trading_day_of_week(self, now_et):
        """True if no later day of this Mon..Sun week is a trading day (moomoo calendar)."""
        self.session(now_et)  # loads the calendar for the next 30 days
        day = now_et.date()
        return not any(SESSIONS.get(self._cal.get((day + timedelta(days=k)).isoformat()))
                       for k in range(1, 7 - day.weekday()))

    # ---------- universe & signals ----------
    def universe(self):
        codes = self.broker.watchlist(self.s.watchlist) if self.s.watchlist else list(self.s.symbols)
        codes = list(codes) + read_universe_file(self.s.universe_file)
        return list(dict.fromkeys(c.strip() for c in codes if c.strip()))

    def _check_quota(self, codes):
        used, remain, seen = self.broker.kl_quota()
        new = [c for c in codes if c not in seen]
        if len(new) > remain:
            raise BrokerError(f"history quota: {len(new)} new symbols but only {remain} left this 30 days")
        if new:
            log.info("history quota: %d new symbols will use quota (%d left)", len(new), remain)

    def evaluate_all(self, codes, today):
        """Completed daily bars for every code, then one panel() call so cross-sectional
        strategies can rank stocks against each other exactly like the backtest."""
        start = (datetime.fromisoformat(today) - timedelta(days=HISTORY_DAYS)).date().isoformat()
        self._failed = set()
        data = {}
        for n, code in enumerate(codes, 1):
            if self.on_progress:
                self.on_progress(n, len(codes))
            try:
                bars = self.broker.daily_bars(code, start=start)
            except BrokerError as e:
                log.error("%s: %s", code, e)
                self._failed.add(code)
                continue
            finally:
                time.sleep(self.request_pause)
            bars = bars[bars.index.strftime("%Y-%m-%d") < today]  # completed bars only
            if len(bars) < self.strategy.warmup + 1:
                log.info("%s: only %d bars, need %d, skipped", code, len(bars), self.strategy.warmup + 1)
                continue
            data[code] = bars
        if not data:
            return {}
        sig, sc = self.strategy.panel(data)
        evals = {}
        for code in data:
            if code not in sig:
                continue
            s, r = sig[code].dropna(), sc[code].dropna()
            if not len(s):
                continue
            evals[code] = {"exposure": float(s.iloc[-1]),
                           "score": float(r.iloc[-1]) if len(r) else float("inf"),
                           "why": self.strategy.explain(code, data)}
        return evals

    # ---------- daily rebalance ----------
    def run_once(self, now_et=None, force=False, dry_run=False):
        now_et = self._clock = now_et or datetime.now(ET)
        today = now_et.date().isoformat()
        st = self._load_state(today)
        if st["done"] and not force:
            return []
        if self.risk.kill_switch_on() and not dry_run:
            log.warning("kill switch on, skipping")
            return []

        book = self.load_book()
        pending = {o["code"] for o in book["open_orders"]}
        pending_buys = sum(1 for o in book["open_orders"] if o["side"] == "BUY")
        universe = self.universe()
        held_all = self.broker.positions()
        # forget ownership of positions that were closed outside the program
        book["owned"] = {c: q for c, q in book["owned"].items() if c in held_all or c in pending}
        held = self.managed(book, held_all)
        codes = list(dict.fromkeys(universe + list(held)))
        self._check_quota(codes)
        log.info("scanning %d symbols with %s (%d managed position(s))", len(codes), self.strategy.label(), len(held))

        evals = self.evaluate_all(codes, today)

        cooldown = {c for c in book["cooldown"] if not (c in evals and evals[c]["exposure"] == 0)}
        wanted = [c for c, e in evals.items() if e["exposure"] > 0 and c not in held]
        soon = self._earnings_soon(wanted, now_et)  # {code: reaction date}; empty when the filter is off
        money = self._money(held)
        if st["day_start_assets"] is None:
            st["day_start_assets"] = money["assets"]

        sells = [c for c in held if c in evals and evals[c]["exposure"] == 0 and c not in pending]
        keeps = [c for c in held if c not in sells]
        entries = sorted((c for c, e in evals.items() if e["exposure"] > 0 and c not in held
                          and c not in pending and c not in cooldown and c not in soon),
                         key=lambda c: evals[c]["score"])
        gapped = self._gap_skips(entries)  # {code: gap}: opened too far down/up today, skip buying
        entries = [c for c in entries if c not in gapped]
        slots = max(self.s.max_positions - len(keeps) - pending_buys, 0)
        buys = entries[:slots]
        log.info("plan: sell=%s keep=%s buy=%s waiting-for-slot=%s cooling-down=%s earnings-soon=%s",
                 sells, keeps, buys, entries[slots:], sorted(cooldown), soon)
        self.last_scan = self._ranking(codes, evals, held, sells, buys, entries[slots:], cooldown, pending,
                                       now_et, soon, gapped)

        need = sells + buys
        prices = self.broker.last_prices(need) if need else {}
        plan = []
        for code in sells:
            qty, price = held[code], prices[code]
            plan.append(self._order(code, "SELL", qty, price, f"exit: {evals[code]['why']}",
                                    st, book, held, money, dry_run))
        for code in buys:
            price = prices[code]
            qty = target_qty(1.0, money["budget"], self.s.max_position_pct, price)
            plan.append(self._order(code, "BUY", qty, price, f"entry: {evals[code]['why']}",
                                    st, book, held, money, dry_run))
        if not dry_run:
            book["cooldown"] = sorted(cooldown)
            self._save_book(book)
            st["done"] = True
            self._save_state(st)
            sent = [r for r in plan if r["status"] == "SENT"]
            self.notify.send(f"[{self._env_tag()}] Daily scan done: {len(sent)} order(s) sent, "
                             f"{len(keeps)} position(s) kept." +
                             "".join(f"\n{r['side']} {r['qty']} {r['code']} @ {r['limit']}" for r in sent))
        return plan

    # ---------- what the program is responsible for ----------
    def managed(self, book, held=None):
        """{code: qty} the program manages. With MANAGE_ONLY_OWN only shares it bought itself
        (tracked from its own fills in book['owned']); your other holdings are never touched."""
        held = self.broker.positions() if held is None else held
        if not self.s.manage_only_own:
            return dict(held)
        owned = book.get("owned", {})
        return {c: min(q, owned[c]) for c, q in held.items() if owned.get(c, 0) > 0}

    def _money(self, managed):
        """assets = whole account (daily-loss rule); budget = money the program may use;
        invested = value of what the program holds; cash = account cash (no margin)."""
        acc = self.broker.account_summary()
        assets = float(acc.get("total_assets", 0))
        if self.s.manage_only_own or self.s.capital_limit:
            px = self.broker.last_prices(list(managed)) if managed else {}
            invested = sum(q * px.get(c, 0) for c, q in managed.items())
        else:
            invested = float(acc.get("market_val", 0))
        return {"assets": assets, "budget": self.s.capital_limit or assets, "invested": invested,
                "cash": float(acc["cash"]) if "cash" in acc else None}

    def _earnings_soon(self, codes, now_et):
        """{code: reaction date} for candidates whose earnings hit within EARNINGS_BLOCK_DAYS
        trading days (today included). Empty when the filter is off. If the calendar can't be
        read, nothing is blocked and you get a warning."""
        n = self.s.earnings_block_days
        if not n or not codes:
            return {}
        from .earnings import reaction_days, upcoming
        try:
            self.session(now_et)  # makes sure the trading calendar is loaded
            up = upcoming(self.broker, now_et.date().isoformat(), 14)
        except Exception as e:  # noqa: BLE001
            log.warning("earnings calendar unavailable, earnings filter skipped today: %s", e)
            self.notify.send(f"[{self._env_tag()}] Earnings calendar unavailable, filter skipped: {e}",
                             key="earnings-error")
            return {}
        tdays = pd.DatetimeIndex(sorted(pd.Timestamp(d) for d, t in self._cal.items() if t))
        i0 = int(tdays.searchsorted(pd.Timestamp(now_et.date())))
        out = {}
        for c in codes:
            hits = [r for r in reaction_days(up.get(c, []), tdays) if i0 <= r <= i0 + n]
            if hits:
                out[c] = tdays[min(hits)].date().isoformat()
        return out

    def _gap_skips(self, codes):
        """{code: opening gap} for candidates that opened ≥ GAP_SKIP_DOWN lower or ≥ GAP_SKIP_UP
        higher than yesterday's close today. Needs today's open, so it does nothing pre-market."""
        dn, up = self.s.gap_skip_down, self.s.gap_skip_up
        if not (dn or up) or not codes:
            return {}
        out = {}
        for c, q in self.broker.quotes(codes).items():
            if q["open"] <= 0 or q["prev_close"] <= 0:
                continue
            g = q["open"] / q["prev_close"] - 1
            if (dn and g <= -dn) or (up and g >= up):
                out[c] = g
        return out

    def extended_quotes(self, codes, now_et=None, sess=None):
        """{code: (session, change vs the last regular-session price)} while the market is closed:
        pre-market 04:00 → open, after-hours close → 20:00, overnight otherwise (ET).
        {} during the regular session. sess: today's (open, close) minutes, for half days."""
        now_et = now_et or datetime.now(ET)
        t = now_et.hour * 60 + now_et.minute
        op, cl = sess or (570, 960)
        if op <= t < cl or not codes:
            return {}
        name = "pre-market" if 240 <= t < op else "after-hours" if cl <= t < 1200 else "overnight"
        key = {"pre-market": "pre", "after-hours": "after", "overnight": "overnight"}[name]
        out = {}
        for c, q in self.broker.quotes(codes).items():
            if q[key] > 0 and q["last"] > 0:
                out[c] = (name, q[key] / q["last"] - 1)
        return out

    def extended_alerts(self, now_et):
        """Alert (no trading) when a program position moves ≥ EXT_ALERT_PCT outside regular hours."""
        pct = self.s.ext_alert_pct
        if not pct or not self.notify.enabled:
            return
        held = self.managed(self.load_book())
        for c, (name, chg) in self.extended_quotes(list(held), now_et, self.session(now_et)).items():
            if abs(chg) >= pct:
                self.notify.send(f"[{self._env_tag()}] {c[3:]} {name} {chg:+.1%} vs the last close "
                                 f"(you hold {held[c]} shares; nothing is traded until the open)",
                                 key=f"ext-{c}-{now_et.date()}-{name}-{'up' if chg > 0 else 'down'}")

    def _ranking(self, codes, evals, held, sells, buys, waiting, cooldown, pending, now_et, soon=None,
                 gapped=None):
        """Every scanned stock, best score first, with what the scan decided for it."""
        status = {**{c: f"opened {g:+.1%} vs yesterday: not buying" for c, g in (gapped or {}).items()},
                  **{c: f"earnings {d}: not buying" for c, d in (soon or {}).items()},
                  **{c: "hold" for c in held}, **{c: "sell" for c in sells}, **{c: "buy" for c in buys},
                  **{c: "waiting for a slot" for c in waiting},
                  **{c: "order working" for c in pending}}
        for c in cooldown:
            status.setdefault(c, "cooling down after stop-loss")
        rows = []
        for n, (c, e) in enumerate(sorted(evals.items(), key=lambda kv: kv[1]["score"]), 1):
            rows.append({"rank": n, "code": c, "signal": "✓" if e["exposure"] > 0 else "",
                         "status": status.get(c, ""), "why": e["why"]})
        failed = getattr(self, "_failed", set())
        for c in codes:
            if c not in evals:
                err = c in failed
                rows.append({"rank": "—", "code": c, "signal": "",
                             "status": status.get(c, "data error" if err else "not enough history"),
                             "why": "could not download data, see Log" if err else "skipped: listed too recently"})
        if failed:
            log.warning("scan finished with %d stock(s) missing because of data errors: %s",
                        len(failed), sorted(failed))
            self.notify.send(f"[{self._env_tag()}] Scan: {len(failed)} stock(s) missing (data errors): "
                             f"{', '.join(sorted(failed))}", key="scan-failed")
        return {"time": now_et.strftime("%Y-%m-%d %H:%M ET"), "at": now_et, "strategy": self.strategy.label(),
                "rows": rows}

    # ---------- orders ----------
    def _order(self, code, side, qty, price, reason, st, book, held, money, dry_run,
               attempt=0, count_toward_limit=True):
        """held: positions the program manages. money: from _money(); updated in place as
        orders go out (sells are assumed to fill, freeing cash and budget for buys)."""
        now = self._clock or datetime.now(ET)
        row = {"time": now.isoformat(timespec="seconds"), "env": self.s.trd_env,
               "code": code, "side": side, "qty": qty, "ref_price": price, "limit": "",
               "order_id": "", "status": "", "reason": reason}
        ok, why = self.risk.check(side=side, qty=qty, price=price, current_qty=held.get(code, 0),
                                  total_assets=money["assets"], day_start_assets=st["day_start_assets"],
                                  orders_today=st["orders_today"] if count_toward_limit else 0,
                                  invested_value=money["invested"], budget=money["budget"], cash=money["cash"])
        if not ok:
            log.warning("%s %s blocked: %s", side, code, why)
            row["status"] = f"BLOCKED: {why}"
        else:
            buf = self.s.limit_buffer_pct
            limit = round(price * (1 + buf) if side == "BUY" else price * (1 - buf), 2)
            row["limit"] = limit
            if dry_run:
                row["status"] = "DRY-RUN"
            else:
                try:
                    oid = self.broker.place_limit(code, side, qty, limit)
                    row["order_id"], row["status"] = oid, "SENT"
                    if count_toward_limit:
                        st["orders_today"] += 1
                    book["open_orders"].append({
                        "order_id": oid, "code": code, "side": side, "qty": qty, "dealt": 0,
                        "placed": now.isoformat(timespec="seconds"),
                        "date": st["date"], "attempts": attempt, "reason": reason})
                except BrokerError as e:
                    row["status"] = f"ERROR: {e}"
                    self.notify.send(f"[{self._env_tag()}] Order error {side} {qty} {code}: {e}")
            log.info("%s %s %d @ %.2f [%s] %s", side, code, qty, limit, row["status"], reason)
            if row["status"] in ("SENT", "DRY-RUN"):
                sign = 1 if side == "BUY" else -1
                money["invested"] += sign * qty * price
                if money["cash"] is not None:
                    money["cash"] -= sign * qty * price
        if not dry_run:
            self._journal(row)
            self._save_state(st)
            self._save_book(book)
        return row

    def manage_orders(self, now_et=None):
        now_et = self._clock = now_et or datetime.now(ET)
        today = now_et.date().isoformat()
        book = self.load_book()
        if not book["open_orders"]:
            return
        st = self._load_state(today)
        keep, replace, fills = [], [], []
        for o in book["open_orders"]:
            try:
                status, qty, dealt = self.broker.order_info(o["order_id"])
            except BrokerError as e:
                log.error("order %s status: %s", o["order_id"], e)
                keep.append(o)
                continue
            if dealt > o["dealt"]:
                log.info("%s %s filled %d/%d", o["side"], o["code"], dealt, o["qty"])
                fills.append(f"{o['side']} {o['code'][3:]} {dealt}/{o['qty']}")
                # remember which shares are the program's own
                new = dealt - o["dealt"]
                if o["side"] == "BUY":
                    book.setdefault("bought", {}).setdefault(o["code"], today)
                owned = book["owned"].get(o["code"], 0) + (new if o["side"] == "BUY" else -new)
                if owned > 0:
                    book["owned"][o["code"]] = owned
                else:
                    book["owned"].pop(o["code"], None)
                o["dealt"] = dealt
            if status in DONE:
                continue
            if status in TERMINAL or status == "UNKNOWN":
                remaining = o["qty"] - dealt
                if remaining > 0 and o["date"] == today and o["attempts"] < self.s.max_reprices \
                        and status != "UNKNOWN":
                    replace.append((o, remaining))
                elif remaining > 0:
                    log.warning("%s %s: %d share(s) left unfilled (%s), giving up",
                                o["side"], o["code"], remaining, status)
                    self.notify.send(f"[{self._env_tag()}] Gave up on {o['side']} {remaining} {o['code']} "
                                     f"after {o['attempts']} re-price(s) ({status})")
                continue
            age = (now_et - datetime.fromisoformat(o["placed"])).total_seconds() / 60
            if age >= self.s.order_timeout_min and not o.get("cancel_sent"):
                try:
                    self.broker.cancel(o["order_id"])
                    o["cancel_sent"] = True
                    log.info("%s %s unfilled after %.0f min, cancelling to re-price", o["side"], o["code"], age)
                except BrokerError as e:
                    log.error("cancel %s: %s", o["order_id"], e)
            keep.append(o)
        book["open_orders"] = keep
        self._save_book(book)
        if fills:  # one message for all fills of this check, not one per order
            self.notify.send(f"[{self._env_tag()}] Filled: " + ", ".join(fills))
        if replace:
            held = self.managed(book)
            prices = self.broker.last_prices([o["code"] for o, _ in replace])
            money = self._money(held)
            for o, remaining in replace:
                if o["side"] == "SELL":
                    remaining = min(remaining, held.get(o["code"], 0))
                if remaining <= 0:
                    continue
                self._order(o["code"], o["side"], remaining, prices[o["code"]],
                            f"re-price #{o['attempts'] + 1}: {o['reason']}", st, book, held, money,
                            dry_run=False, attempt=o["attempts"] + 1, count_toward_limit=False)

    @staticmethod
    def exit_levels(cost, peak, s):
        """(stop price, stop kind, take-profit price) for a position. The higher of the fixed
        stop-loss and the trailing stop wins; any of them can be turned off with 0."""
        fixed = cost * (1 - s.stop_loss_pct) if s.stop_loss_pct else 0.0
        trail = peak * (1 - s.trailing_stop_pct) if s.trailing_stop_pct and peak else 0.0
        stop, kind = (fixed, "stop-loss") if fixed >= trail else (trail, "trailing stop")
        target = cost * (1 + s.take_profit_pct) if s.take_profit_pct else float("inf")
        return stop, kind, target

    def check_stops(self, now_et=None):
        """Every tick: stop-loss, trailing stop, take-profit and gap-down exit on the program's
        positions. The gap-down exit only applies to positions bought before today."""
        if not (self.s.stop_loss_pct or self.s.trailing_stop_pct or self.s.take_profit_pct
                or self.s.gap_exit_pct):
            return
        now_et = self._clock = now_et or datetime.now(ET)
        book = self.load_book()
        pending = {o["code"] for o in book["open_orders"]}
        tbl = self.broker.positions_table()
        if not len(tbl):
            return
        held = self.managed(book, {r["code"]: int(r["qty"]) for r in tbl.to_dict("records")})
        peaks = book.setdefault("peak", {})
        bought = book.setdefault("bought", {})
        for d in (peaks, bought):  # forget positions that are gone
            for c in list(d):
                if c not in held and c not in pending:
                    d.pop(c)
        today = now_et.date().isoformat()
        gaps = {}
        if self.s.gap_exit_pct:
            for c, q in self.broker.quotes([c for c in held if c not in pending]).items():
                if bought.get(c) != today and q["open"] > 0 and q["prev_close"] > 0:
                    gaps[c] = q["open"] / q["prev_close"] - 1
        hits = []
        for r in tbl.to_dict("records"):
            code = r["code"]
            cost, price = float(r.get("cost_price") or 0), float(r.get("nominal_price") or 0)
            if code not in held or cost <= 0 or price <= 0:
                continue
            peaks[code] = max(peaks.get(code, cost), price)  # highest price seen while held
            if code in pending:
                continue
            stop, kind, target = self.exit_levels(cost, peaks[code], self.s)
            if price <= stop:
                hits.append((code, kind, f"{kind}: {price:.2f} ≤ {stop:.2f} "
                             f"({price / cost - 1:+.1%} vs cost {cost:.2f}, peak {peaks[code]:.2f})", price))
            elif code in gaps and gaps[code] <= -self.s.gap_exit_pct:
                hits.append((code, "gap-down", f"gap-down: opened {gaps[code]:+.1%} vs yesterday's close "
                             f"(after-hours / pre-market news)", price))
            elif price >= target:
                hits.append((code, "take-profit", f"take-profit: {price:.2f} ≥ {target:.2f} "
                             f"({price / cost - 1:+.1%} vs cost {cost:.2f})", price))
        self._save_book(book)
        if not hits:
            return
        st = self._load_state(now_et.date().isoformat())
        money = self._money(held)
        for code, kind, reason, price in hits:
            self.notify.send(f"[{self._env_tag()}] {kind.upper()} {code}: {reason}")
            self._order(code, "SELL", held[code], price, reason, st, book, held, money,
                        dry_run=False, count_toward_limit=False)
            if code not in book["cooldown"]:
                book["cooldown"].append(code)
        self._save_book(book)

    def run_forever(self):
        log.info("engine started env=%s watchlist=%s strategy=%s",
                 self.s.trd_env, self.s.watchlist or self.s.symbols, self.strategy.label())
        while True:
            try:
                self.tick()
            except Exception as e:  # keep running; OpenD may reconnect
                log.exception("tick failed; retrying in %ss", self.s.poll_seconds)
                self.notify.send(f"[{self._env_tag()}] Error: {e}", key="tick-error")
            time.sleep(self.s.poll_seconds)
