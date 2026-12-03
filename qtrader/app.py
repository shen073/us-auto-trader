"""Desktop window for qtrader (Tkinter + Sun Valley theme).

  python -m qtrader.app

All moomoo calls run on one background worker thread; the window only talks to
it through queues. The app always starts in PAPER (SIMULATE). Switching to LIVE
needs a typed confirmation every time the app is opened, and you must still
unlock trading in OpenD yourself.
"""
import csv
import json
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, simpledialog, ttk
from zoneinfo import ZoneInfo

from .backtest import compare, optimize, simulate
from .broker import BrokerError, MoomooBroker
from .config import Settings
from .data import BarStore
from .engine import ET, Engine, market_hours
from .notify import Notifier, find_chat_id
from .strategy import STRATEGIES, make_strategy

try:
    import sv_ttk
except ImportError:  # falls back to the plain Tk look
    sv_ttk = None

log = logging.getLogger("qtrader.app")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WINDOWS = sys.platform == "win32"
FONT = "Segoe UI" if WINDOWS else "Helvetica Neue"
MONO = "Consolas" if WINDOWS else "Menlo"
MYT = ZoneInfo("Asia/Kuala_Lumpur")
GREEN, RED, AMBER, MUTED, BLUE = "#3fb950", "#f85149", "#d29922", "#8b949e", "#58a6ff"
RESEARCH_START, RESEARCH_SPLIT = "2017-01-01", "2024-01-01"

EDITABLE = {  # field: (label, type, hint)
    "strategy": ("Strategy", str, "rsi · sma · mom · breakout · multi   (tune them on the Research tab)"),
    "watchlist": ("Watchlist group", str, "moomoo watchlist group to scan, plus the stocks listed in universe.txt"),
    "max_positions": ("Max positions", int, "how many stocks can be held at once"),
    "max_position_pct": ("Size per position", float, "fraction of total assets, 0.20 = 20%"),
    "stop_loss_pct": ("Stop-loss", float, "sell if price falls this far below cost, 0.08 = 8%, 0 = off"),
    "take_profit_pct": ("Take-profit", float, "sell if price rises this far above cost, 0.3 = +30%, 0 = off"),
    "trailing_stop_pct": ("Trailing stop", float, "sell if price falls this far from its high since buying, 0.15 = 15%, 0 = off"),
    "gap_skip_down": ("Skip buys that open down", float,
                      "don't buy a stock that opens this much below yesterday's close, 0.05 = 5%; 0 = off"),
    "gap_skip_up": ("Skip buys that open up", float,
                    "don't chase a stock that opens this much above yesterday's close, 0.08 = 8%; 0 = off"),
    "gap_exit_pct": ("Sell on gap-down open", float,
                     "sell a holding that opens this much below yesterday's close, 0.06 = 6%; 0 = off"),
    "ext_alert_pct": ("Pre/after-hours alert", float,
                      "alert (no trading) when a holding moves this much outside market hours; 0 = off"),
    "earnings_block_days": ("Avoid buying before earnings", int,
                            "skip new buys if the company reports within N trading days, e.g. 3; 0 = off"),
    "capital_limit": ("Money for the program (USD)", float, "the most it may invest; sizes are % of this; 0 = whole account"),
    "manage_only_own": ("Only touch its own trades", lambda v: str(v).strip().lower() in ("1", "true", "yes"),
                        "1 = never buy/sell/stop your own holdings (recommended), 0 = manage everything"),
    "max_daily_loss_pct": ("Daily loss limit", float, "stop buying after this loss today, 0.03 = 3%"),
    "max_orders_per_day": ("Max new orders per day", int, "re-prices and stop-losses don't count"),
    "telegram_token": ("Telegram bot token", str, "from @BotFather; leave empty to turn alerts off"),
    "telegram_chat_id": ("Telegram chat id", str, "message your bot once, then press “Find my chat id”"),
    "discord_webhook": ("Discord webhook URL", str, "channel settings → Integrations → Webhooks → Copy URL; empty = off"),
}


def migrate_state(new_dir, old_dir=None):
    """One-time copy of the old state folder (inside the OneDrive desktop folder) to new_dir.
    The old folder is left in place with a MOVED.txt note, and is never read again."""
    if old_dir is None and os.environ.get("QT_STATE_DIR"):  # a custom folder was chosen: leave it alone
        return False
    old_dir = old_dir or os.path.join(ROOT, "state")
    marker = os.path.join(old_dir, "MOVED.txt")
    if os.path.abspath(old_dir) == os.path.abspath(new_dir) or not os.path.isdir(old_dir) \
            or os.path.exists(marker):
        return False
    import shutil
    shutil.copytree(old_dir, new_dir, dirs_exist_ok=True)
    with open(marker, "w", encoding="utf-8") as f:
        f.write(f"The program's data moved to {new_dir} on {datetime.now():%Y-%m-%d %H:%M}.\n"
                "This folder is an old copy and is no longer used; you can delete it.\n")
    return True


def ui_settings_path(s):
    return os.path.join(s.state_dir, "ui_settings.json")


def load_settings():
    s = Settings()
    s.trd_env = "SIMULATE"  # always start on paper
    p = ui_settings_path(s)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            if k in EDITABLE:
                setattr(s, k, EDITABLE[k][1](v))
        s.params = saved.get("params", {})
    return s


def save_settings(s):
    os.makedirs(s.state_dir, exist_ok=True)
    data = {k: getattr(s, k) for k in EDITABLE}
    data["params"] = s.params
    with open(ui_settings_path(s), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def sim_kwargs(s):
    return dict(max_positions=s.max_positions, position_pct=s.max_position_pct, stop_loss_pct=s.stop_loss_pct,
                take_profit_pct=s.take_profit_pct, trailing_stop_pct=s.trailing_stop_pct,
                gap_skip_down=s.gap_skip_down, gap_skip_up=s.gap_skip_up, gap_exit_pct=s.gap_exit_pct,
                commission=s.commission_per_order, slippage_pct=s.slippage_pct)


class QueueLogHandler(logging.Handler):
    def __init__(self, q):
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%m-%d %H:%M:%S"))

    def emit(self, record):
        self.q.put(("log", (record.levelno, self.format(record))))


class Worker(threading.Thread):
    """Owns the moomoo connection. Commands in, results out."""

    def __init__(self, settings, out_q):
        super().__init__(daemon=True)
        self.s, self.out, self.cmds = settings, out_q, queue.Queue()
        self.broker = self.engine = None
        self.auto = False
        self.last_tick = self.last_status = 0.0
        self.alive = True
        self.down_since = None  # time of the first failed auto-trading check, until one succeeds

    def send(self, cmd, *args):
        self.cmds.put((cmd, args))

    def _tag(self):
        return "LIVE" if self.s.trd_env == "REAL" else "paper"

    def _notifier(self):
        return Notifier(self.s.telegram_token, self.s.telegram_chat_id, discord_webhook=self.s.discord_webhook)

    def _connect(self):
        self._disconnect()
        self.broker = MoomooBroker(self.s)
        self._new_engine()
        log.info("Connected to OpenD (%s)", "LIVE" if self.s.trd_env == "REAL" else "paper")
        self.out.put(("connected", True))

    def _new_engine(self):
        self.engine = Engine(self.s, self.broker, make_strategy(self.s), self._notifier())
        self.engine.on_progress = lambda n, t: self.out.put(("scan_progress", (n, t)))

    def _disconnect(self):
        if self.broker:
            self.broker.close()
            self.out.put(("connected", False))
        self.broker = self.engine = None

    def _ensure(self):
        if self.broker is None:
            self._connect()

    def run(self):
        while self.alive:
            try:
                cmd, args = self.cmds.get(timeout=1)
            except queue.Empty:
                cmd = None
            if cmd:
                try:
                    self._handle(cmd, *args)
                except Exception as e:  # noqa: BLE001
                    log.error("%s", e)
                    self.out.put(("error", str(e)))
                    if isinstance(e, (BrokerError, ConnectionError, OSError)):
                        self._disconnect()
                if self.cmds.empty():
                    self.out.put(("idle", None))
            now = time.time()
            try:
                if self.auto and now - self.last_tick >= self.s.poll_seconds:
                    self.last_tick = now
                    self._ensure()
                    before, before_report = self.engine.last_scan, self.engine.last_report
                    plan = self.engine.tick()
                    self.out.put(("orders_changed", None))
                    if self.engine.last_scan is not before:
                        self.out.put(("ranking", self.engine.last_scan))
                    if self.engine.last_report is not before_report:
                        self.out.put(("report", self.engine.last_report))
                    if plan:
                        self.out.put(("plan", (plan, False)))
                        self._status()
                    if self.down_since:  # first good check after an error: say it recovered
                        mins = (now - self.down_since) / 60
                        self._notifier().send(f"[{self._tag()}] ✅ Back online: auto-trading resumed after "
                                              f"{mins:.0f} min of errors (see Log for details)")
                        log.info("Auto-trading recovered after %.0f min", mins)
                        self.down_since = None
                if self.broker and now - self.last_status >= 30:
                    self._status()
            except Exception as e:  # noqa: BLE001  keep looping; OpenD may come back
                if isinstance(e, BrokerError):  # e.g. OpenD closed: short message, no traceback
                    log.warning("Auto-trading paused, will retry every %ss: %s", self.s.poll_seconds, e)
                else:
                    log.exception("Auto-trading error, will retry: %s", e)
                self.out.put(("error", str(e)))
                if self.auto and not self.down_since:
                    self.down_since = now
                self._notifier().send(f"[{self._tag()}] ⚠️ Auto-trading error, retrying every "
                                      f"{self.s.poll_seconds}s: {e}", key="auto-error")
                self._disconnect()
        self._disconnect()

    def _status(self):
        self.last_status = time.time()
        self._ensure()
        acc = self.broker.account_summary()
        pos = self.broker.positions_table()  # re-priced with live quotes
        if len(pos) and "cash" in acc:       # so the cards move with the market too
            acc["market_val"] = float(pos["market_val"].sum())
            acc["total_assets"] = acc["cash"] + acc["market_val"]
        book = self.engine.load_book()
        try:  # pre-market / after-hours / overnight move of each holding (empty during the session)
            ext = self.engine.extended_quotes(list(pos["code"]) if len(pos) else [], sess=self._sess())
        except Exception as e:  # noqa: BLE001
            log.debug("extended quotes: %s", e)
            ext = {}
        self.out.put(("status", {"acc": acc, "pos": pos, "book": book, "ext": ext}))

    def _sess(self):
        try:
            return self.engine.session(datetime.now(ET))
        except Exception:  # noqa: BLE001
            return None

    def _data(self):
        self._ensure()
        codes = self.engine.universe()
        self.engine._check_quota(codes)
        log.info("Loading daily history for %d symbols (cached after the first time)...", len(codes))
        data = BarStore(self.broker, os.path.join(self.s.state_dir, "bars")).get_many(codes, on_skip=log.info)
        self._earnings = None
        if self.s.earnings_block_days:
            from .earnings import EarningsStore
            log.info("Loading earnings history (cached for a week)...")
            self._earnings = EarningsStore(self.broker, os.path.join(self.s.state_dir, "earnings")).history_many(
                list(data))
        return data

    def _kw(self):
        """Backtest settings = current trading settings (+ earnings dates if that filter is on)."""
        return {**sim_kwargs(self.s), "earnings": getattr(self, "_earnings", None),
                "earnings_block_days": self.s.earnings_block_days}

    def _handle(self, cmd, *args):
        if cmd == "connect":
            self._connect()
            self._status()
        elif cmd == "status":
            self._status()
        elif cmd == "auto":
            self.auto = args[0]
            self.last_tick = 0.0
            self.down_since = None
            log.info("Auto-trading %s", "started" if self.auto else "stopped")
            self._notifier().send(f"[{self._tag()}] " + (
                "▶ Auto-trading started" if self.auto else
                "■ Auto-trading stopped (Stop pressed): no trades or stop-losses until it is started again"))
        elif cmd == "settings":
            for k, v in args[0].items():
                setattr(self.s, k, v)
            if self.broker:
                self._new_engine()
            log.info("Settings updated. Active strategy: %s", make_strategy(self.s).label())
        elif cmd == "env":
            self.auto = False
            self.s.trd_env = args[0]
            self._connect()
            self._status()
        elif cmd == "report":
            self._ensure()
            self.out.put(("report", self.engine.daily_report()))
        elif cmd == "dry_run":
            self._ensure()
            plan = self.engine.run_once(force=True, dry_run=True)
            self.out.put(("ranking", self.engine.last_scan))
            self.out.put(("plan", (plan, True)))
        elif cmd == "backtest":
            name, start, split = args
            data = self._data()
            strat = make_strategy(name, self.s.params.get(name))
            log.info("Backtesting %s ...", strat.label())
            res = simulate(data, strat, start=start, **self._kw())
            self.out.put(("backtest", (strat, res, split)))
        elif cmd == "compare":
            start, split = args
            data = self._data()
            strats = [make_strategy(n, self.s.params.get(n)) for n in STRATEGIES]
            log.info("Comparing %d strategies ...", len(strats))
            self.out.put(("table", ("compare", compare(data, strats, split, start, **self._kw()))))
        elif cmd == "optimize":
            name, start, split = args
            data = self._data()
            cls = STRATEGIES[name]
            log.info("Optimizing %s (%s) ...", name, "forward factor selection"
                     if getattr(cls, "SEARCH", "grid") == "forward" else f"{len(list(cls.grid()))} combinations")
            df = optimize(data, STRATEGIES[name], split, start,
                          on_progress=lambda n, t: self.out.put(("progress", f"Optimizing… {n}/{t}")),
                          **self._kw())
            self.out.put(("table", ("optimize", df)))
        elif cmd == "telegram_test":
            tok, cid, hook = args
            msgs = []
            for name, n in (("Telegram", Notifier(tok, cid)), ("Discord", Notifier(discord_webhook=hook))):
                if n.enabled:
                    ok = n.send("✅ US Auto Trader: test message. Alerts are working.", block=True)
                    msgs.append(f"{name}: {'sent, check it' if ok else 'FAILED, check the settings (see Log tab)'}")
            self.out.put(("telegram", "\n".join(msgs)))
        elif cmd == "telegram_find":
            cid = find_chat_id(args[0])
            self.out.put(("chat_id", cid))
        elif cmd == "quit":
            self.alive = False


def pct(x, sign=True):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return ""
    return "" if x != x else f"{x * 100:+.1f}%" if sign else f"{x * 100:.1f}%"


def rate(x):
    return pct(x, sign=False)


def money(x):
    return f"${x:,.0f}"


def fmt_params(p):
    """Readable parameters; multi-factor weights of 0 are hidden."""
    return ", ".join(f"{k}={v}" for k, v in p.items() if not (k.startswith("w_") and not v))


class StatCard(ttk.Frame):
    def __init__(self, parent, title):
        super().__init__(parent, padding=(14, 6), style="Card.TFrame")
        ttk.Label(self, text=title.upper(), style="CardTitle.TLabel").pack(anchor="w")
        self.var = tk.StringVar(value="—")
        self.value = ttk.Label(self, textvariable=self.var, style="CardValue.TLabel")
        self.value.pack(anchor="w", pady=(2, 0))
        self.sub = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.sub, style="CardSub.TLabel").pack(anchor="w")

    def set(self, value, sub="", color=None):
        self.var.set(value)
        self.sub.set(sub)
        self.value.configure(foreground=color or "")


class Chart(tk.Canvas):
    """Minimal line chart: strategy vs buy & hold, dashed line at the out-of-sample split."""

    def __init__(self, parent):
        super().__init__(parent, height=120, bg="#1c1c1c", highlightthickness=0)
        self.series = None
        self.bind("<Configure>", lambda e: self.draw())

    def plot(self, series, split=None):
        import pandas as pd
        self.series = series
        self.split = pd.Timestamp(split) if split else None
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if not self.series or w < 50:
            self.create_text(w / 2, h / 2, text="Run a backtest to see the equity curve.", fill=MUTED,
                             font=(FONT, 10))
            return
        pl, pr, pt, pb = 60, 16, 16, 26
        idx = self.series[0][1].index
        import math  # log scale: equal % moves look equal
        lo = math.log(max(min(s.min() for _, s, _ in self.series), 1))
        hi = math.log(max(max(s.max() for _, s, _ in self.series), 1))
        x0, x1 = idx[0].value, idx[-1].value

        def X(t):
            return pl + (t.value - x0) / (x1 - x0) * (w - pl - pr)

        def Y(v):
            return pt + (hi - math.log(max(v, 1))) / (hi - lo or 1) * (h - pt - pb)

        for k in range(5):  # grid + labels
            v = math.exp(lo + (hi - lo) * k / 4)
            y = Y(v)
            self.create_line(pl, y, w - pr, y, fill="#2a2a2a")
            self.create_text(pl - 6, y, text=f"${v / 1000:,.0f}k", anchor="e", fill=MUTED, font=(FONT, 8))
        for year in sorted({d.year for d in idx})[1:]:
            t = idx[idx.year == year][0]
            self.create_text(X(t), h - 12, text=str(year), fill=MUTED, font=(FONT, 8))
        if self.split is not None and idx[0] < self.split < idx[-1]:
            xs = X(self.split)
            self.create_line(xs, pt, xs, h - pb, fill=MUTED, dash=(4, 4))
            self.create_text(xs + 6, pt + 2, text="out-of-sample →", anchor="nw", fill=MUTED, font=(FONT, 8))
        step = max(len(idx) // 600, 1)
        legend_x = pl + 10
        for name, s, color in self.series:
            pts = []
            for t, v in list(s.items())[::step] + [(s.index[-1], s.iloc[-1])]:
                pts += [X(t), Y(v)]
            self.create_line(*pts, fill=color, width=2)
            self.create_rectangle(legend_x, pt + 4, legend_x + 10, pt + 14, fill=color, outline="")
            self.create_text(legend_x + 16, pt + 9, text=name, anchor="w", fill="#d0d0d0", font=(FONT, 9))
            legend_x += 140


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        os.chdir(ROOT)
        migrate_state(Settings().state_dir)
        self.s = load_settings()
        resume_pid = take_resume_flag(self.s.state_dir)  # set when Restart was pressed while auto-trading
        os.makedirs(self.s.state_dir, exist_ok=True)
        self.title("US Auto Trader · moomoo")
        try:  # .ico only works on Windows; elsewhere use the PNG
            if WINDOWS:
                self.iconbitmap(default=os.path.join(ROOT, "assets", "icon.ico"))
            else:
                self._icon = tk.PhotoImage(file=os.path.join(ROOT, "assets", "icon.png"))
                self.iconphoto(True, self._icon)
        except tk.TclError:
            pass
        # fit the screen: up to 1280x900, centred, never taller than the work area
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1280, sw - 60), min(900, sh - 100)
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{max((sh - h) // 2 - 30, 0)}")
        self.minsize(900, 560)
        if sv_ttk:
            sv_ttk.set_theme("dark")
        self._styles()

        self.q = queue.Queue()
        root_log = logging.getLogger()
        root_log.setLevel(logging.INFO)
        root_log.addHandler(QueueLogHandler(self.q))
        fh = logging.FileHandler(os.path.join(self.s.state_dir, "trader.log"), encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root_log.addHandler(fh)
        logging.getLogger("moomoo").setLevel(logging.WARNING)

        self.worker = Worker(self.s, self.q)
        self.worker.start()
        self.auto_on = False
        self.busy_buttons = []
        self.table_kind, self.table_rows = None, []
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(200, self.poll)
        self.after(200, self.tick_clock)
        self.worker.send("connect")
        self.load_orders()
        if resume_pid is not None:
            self._resume(resume_pid, time.time())

    def _resume(self, old_pid, since):
        """After Restart: start auto-trading once the old window's process is gone, so two
        copies never trade at the same time."""
        if self.auto_on:
            return
        if process_running(old_pid):
            if time.time() - since < RESUME_WAIT_S:
                self.card_auto.set("Restarting", "waiting for the old window to finish…", MUTED)
                self.after(1000, lambda: self._resume(old_pid, since))
                return
            log.warning("The old window is still running after %ss: auto-trading NOT resumed", RESUME_WAIT_S)
            Notifier(self.s.telegram_token, self.s.telegram_chat_id, discord_webhook=self.s.discord_webhook).send(
                f"[{self.worker._tag()}] ⚠️ Restart: the old window didn't close, so auto-trading was NOT "
                "resumed. Close the old window and press Start.")
            self.refresh_auto()
            return
        log.info("Restarted: resuming auto-trading")
        self.toggle_auto()

    # ---------- look ----------
    def _styles(self):
        st = ttk.Style(self)
        st.configure("Title.TLabel", font=(FONT, 18, "bold"))
        st.configure("Sub.TLabel", font=(FONT, 10), foreground=MUTED)
        st.configure("CardTitle.TLabel", font=(FONT, 9, "bold"), foreground=MUTED)
        st.configure("CardValue.TLabel", font=(FONT, 17, "bold"))
        st.configure("CardSub.TLabel", font=(FONT, 9), foreground=MUTED)
        st.configure("Hint.TLabel", font=(FONT, 9), foreground=MUTED)
        st.configure("Treeview", rowheight=28, font=(FONT, 10))
        st.configure("Treeview.Heading", font=(FONT, 10, "bold"))
        st.configure("TNotebook.Tab", font=(FONT, 10), padding=(14, 6))
        st.configure("TButton", font=(FONT, 10), padding=(14, 7))
        st.configure("Accent.TButton", font=(FONT, 10, "bold"), padding=(16, 7))

    # ---------- layout ----------
    def _build(self):
        outer = ttk.Frame(self, padding=(20, 16, 20, 12))
        outer.pack(fill="both", expand=True)

        head = ttk.Frame(outer)
        head.pack(fill="x")
        left = ttk.Frame(head)
        left.pack(side="left")
        row = ttk.Frame(left)
        row.pack(anchor="w")
        ttk.Label(row, text="US Auto Trader", style="Title.TLabel").pack(side="left")
        self.mode_pill = tk.Label(row, text="  PAPER  ", font=(FONT, 9, "bold"), fg="white", bg="#238636",
                                  padx=6, pady=2)
        self.mode_pill.pack(side="left", padx=12)
        self.strat_var = tk.StringVar()
        ttk.Label(row, textvariable=self.strat_var, style="Sub.TLabel").pack(side="left")
        self.conn_var = tk.StringVar(value="● Connecting to OpenD…")
        self.conn_label = ttk.Label(left, textvariable=self.conn_var, style="Sub.TLabel")
        self.conn_label.pack(anchor="w", pady=(2, 0))
        right = ttk.Frame(head)
        right.pack(side="right")
        self.clock_var = tk.StringVar()
        ttk.Label(right, textvariable=self.clock_var, font=(FONT, 12, "bold")).pack(anchor="e")
        self.market_var = tk.StringVar()
        self.market_label = ttk.Label(right, textvariable=self.market_var, style="Sub.TLabel")
        self.market_label.pack(anchor="e")
        self.refresh_strategy_label()

        cards = ttk.Frame(outer)
        cards.pack(fill="x", pady=(16, 12))
        self.card_total = StatCard(cards, "Total assets")
        self.card_cash = StatCard(cards, "Cash")
        self.card_inv = StatCard(cards, "Invested")
        self.card_pl = StatCard(cards, "Open P/L")
        self.card_auto = StatCard(cards, "Auto-trading")
        for i, c in enumerate((self.card_total, self.card_cash, self.card_inv, self.card_pl, self.card_auto)):
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))
            cards.columnconfigure(i, weight=1)
        self.card_auto.set("Stopped", "press Start to begin", MUTED)

        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 12))
        self.auto_btn = ttk.Button(bar, text="▶  Start auto-trading", style="Accent.TButton",
                                   command=self.toggle_auto)
        self.auto_btn.pack(side="left")
        self.pause_btn = ttk.Button(bar, text="⏸  Pause orders", command=self.toggle_pause)
        self.pause_btn.pack(side="left", padx=8)
        self.scan_btn = self._busy_button(bar, "🔍  Scan now (preview)", lambda: self.worker.send("dry_run"))
        self.scan_btn.pack(side="left")
        ttk.Button(bar, text="⟳  Refresh", command=lambda: self.worker.send("status")).pack(side="left", padx=8)
        self.env_btn = ttk.Button(bar, text="Switch to LIVE…", command=self.toggle_env)
        self.env_btn.pack(side="right")
        ttk.Button(bar, text="↻  Restart (load updates)", command=self.restart).pack(side="right", padx=8)

        # footer first, at the bottom, so the tabs can never push it off-screen
        foot = ttk.Frame(outer)
        foot.pack(side="bottom", fill="x", pady=(8, 0))
        self.foot_var = tk.StringVar(value=(
            "Trades once per trading day after 09:35 ET using yesterday's completed bars · "
            "checks stop-losses and unfilled orders every minute · Not investment advice."))
        ttk.Label(foot, textvariable=self.foot_var, style="Hint.TLabel").pack(side="left")

        nb = ttk.Notebook(outer)
        nb.pack(fill="both", expand=True)
        self.nb = nb
        self.pos_tree = self._tree(nb, "Positions",
                                   [("code", "Symbol", 80), ("stock_name", "Name", 150), ("qty", "Qty", 65),
                                    ("cost_price", "Avg cost", 85), ("nominal_price", "Price", 85),
                                    ("pl_ratio", "P/L %", 75), ("pl_val", "P/L", 90),
                                    ("market_val", "Value", 100), ("stop", "Stop at", 85),
                                    ("target", "Take profit", 90), ("ext", "Ext. hours", 130),
                                    ("bot", "Program's", 80)],
                                   empty="No positions yet.")
        self.plan_tree = self._tree(nb, "Today's plan",
                                    [("code", "Symbol", 100), ("side", "Side", 60), ("qty", "Qty", 70),
                                     ("ref_price", "Price", 90), ("limit", "Limit", 90), ("status", "Status", 160),
                                     ("reason", "Why", 420)],
                                    empty="Press “Scan now” to preview today's trades.")
        self._build_ranking(nb)
        self.ord_tree = self._tree(nb, "Orders",
                                   [("time", "Time (ET)", 165), ("time_my", "Malaysia time", 130), ("env", "Account", 85), ("code", "Symbol", 90),
                                    ("side", "Side", 60), ("qty", "Qty", 60), ("limit", "Limit", 80),
                                    ("status", "Status", 150), ("reason", "Why", 380)],
                                   empty="No orders yet.")
        self._build_report(nb)
        self._build_research(nb)
        self._build_settings(nb)
        self._build_log(nb)
        self.refresh_pause_btn()

    def _busy_button(self, parent, text, cmd, style="TButton"):
        b = ttk.Button(parent, text=text, style=style)
        b.base_text = text

        def run():
            for x in self.busy_buttons:
                x.state(["disabled"])
            b.config(text="Working…")
            cmd()
        b.config(command=run)
        self.busy_buttons.append(b)
        return b

    def _tree(self, parent, title, cols, empty="", tab=True):
        f = ttk.Frame(parent, padding=8)
        if tab:
            parent.add(f, text=title)
        t = ttk.Treeview(f, columns=[c for c, _, _ in cols], show="headings")
        for c, h, w in cols:
            num = c in ("qty", "cost_price", "nominal_price", "market_val", "pl_ratio", "pl_val", "stop",
                        "ref_price", "limit")
            t.heading(c, text=h if num else f"  {h}", anchor="e" if num else "w")
            t.column(c, width=w, anchor="e" if num else "w", stretch=c in ("reason", "stock_name", "params"))
        t.tag_configure("odd", background="#262626")
        t.tag_configure("up", foreground=GREEN)
        t.tag_configure("down", foreground=RED)
        t.tag_configure("warn", foreground=AMBER)
        t.tag_configure("active", foreground=BLUE)
        sb = ttk.Scrollbar(f, orient="vertical", command=t.yview)
        hb = ttk.Scrollbar(f, orient="horizontal", command=t.xview)  # when columns don't fit
        t.configure(yscrollcommand=sb.set, xscrollcommand=hb.set)
        hb.pack(side="bottom", fill="x")
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        t.cols = [c for c, _, _ in cols]
        t.empty_label = ttk.Label(f, text=empty, style="Sub.TLabel")
        t.empty_label.place(relx=0.5, rely=0.45, anchor="center")
        t.frame = f
        return t

    def _build_ranking(self, nb):
        f = ttk.Frame(nb, padding=(8, 8, 8, 0))
        nb.add(f, text="Ranking")
        self.rank_var = tk.StringVar(value="Press “Scan now” to rank every stock in your pool.")
        ttk.Label(f, textvariable=self.rank_var, font=(FONT, 10)).pack(anchor="w")
        ttk.Label(f, style="Hint.TLabel", text=(
            "All stocks, best score first. ✓ = has a buy signal (for multi-factor: picked at this month's rebalance). "
            "Green = buy / hold · red = sell · amber = has a signal but no free slot or cooling down · "
            "grey = skipped")).pack(anchor="w", pady=(2, 0))
        holder = ttk.Frame(f)
        holder.pack(fill="both", expand=True)
        self.rank_tree = self._tree(holder, "", [("rank", "#", 50), ("code", "Symbol", 100), ("signal", "Signal", 70),
                                                 ("status", "Decision", 200), ("why", "Why", 600)],
                                    empty="No scan yet.", tab=False)
        self.rank_tree.tag_configure("muted", foreground=MUTED)
        self.rank_tree.frame.pack(fill="both", expand=True)

    def _build_research(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Research")
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Label(bar, text="Strategy").pack(side="left")
        self.r_strat = tk.StringVar(value=self.s.strategy)
        ttk.Combobox(bar, textvariable=self.r_strat, values=list(STRATEGIES), state="readonly",
                     width=10).pack(side="left", padx=(6, 14))
        ttk.Label(bar, text="From").pack(side="left")
        self.r_start = tk.StringVar(value=RESEARCH_START)
        ttk.Entry(bar, textvariable=self.r_start, width=11).pack(side="left", padx=(6, 14))
        ttk.Label(bar, text="Test period from").pack(side="left")
        self.r_split = tk.StringVar(value=RESEARCH_SPLIT)
        ttk.Entry(bar, textvariable=self.r_split, width=11).pack(side="left", padx=(6, 14))
        self.bt_btn = self._busy_button(
            bar, "Backtest", lambda: self.worker.send("backtest", self.r_strat.get(), self.r_start.get(),
                                                      self.r_split.get()), "Accent.TButton")
        self.bt_btn.pack(side="left")
        self.cmp_btn = self._busy_button(
            bar, "Compare all", lambda: self.worker.send("compare", self.r_start.get(), self.r_split.get()))
        self.cmp_btn.pack(side="left", padx=8)
        self.opt_btn = self._busy_button(
            bar, "Optimize", lambda: self.worker.send("optimize", self.r_strat.get(), self.r_start.get(),
                                                      self.r_split.get()))
        self.opt_btn.pack(side="left")
        self.use_btn = ttk.Button(bar, text="Use for trading", command=self.use_selected)
        self.use_btn.pack(side="right")

        self.r_summary = tk.StringVar(value=(
            "Parameters are chosen on the period before “Test period from” only; the test period is the honest "
            "check. Ranked by Sharpe (return per unit of risk), not win rate."))
        ttk.Label(f, textvariable=self.r_summary, font=(FONT, 10), wraplength=1000,
                  justify="left").pack(fill="x", pady=(8, 6))
        # Chart / Strategies / By stock as sub-tabs, so each gets the full height even in a small window
        self.r_nb = ttk.Notebook(f)
        self.r_nb.pack(fill="both", expand=True)
        cf = ttk.Frame(self.r_nb, padding=6)
        self.r_nb.add(cf, text="Chart")
        self.chart = Chart(cf)
        self.chart.pack(fill="both", expand=True)
        cols = [("strategy", "Strategy", 80), ("params", "Parameters", 200),
                ("is_cagr", "Train CAGR", 90), ("is_sharpe", "Train Sharpe", 95), ("is_max_drawdown", "Train MaxDD", 95),
                ("oos_cagr", "Test CAGR", 90), ("oos_sharpe", "Test Sharpe", 90), ("oos_max_drawdown", "Test MaxDD", 90),
                ("oos_win_rate", "Test win", 80), ("oos_bench_cagr", "Test B&H", 85), ("beat", "Beat B&H?", 80)]
        self.r_tree = self._tree(self.r_nb, "Strategies", cols, empty="Compare or optimize to see a table here.")
        ttk.Label(self.r_tree.frame, style="Hint.TLabel", text=(
            "Green = made money in the test period · red = lost money · ★ = in use · "
            "Beat B&H? = did it beat simply buying and holding")).pack(side="bottom", anchor="w", before=self.r_tree)
        self.s_tree = self._tree(self.r_nb, "By stock (last backtest)",
                                 [("code", "Symbol", 100), ("trades", "Trades", 65), ("win_rate", "Win rate", 80),
                                  ("strat_return", "Strategy %", 105), ("bh_return", "Stock itself %", 115),
                                  ("pnl", "Total P/L ($)", 115), ("avg_return", "Avg per trade", 105),
                                  ("stops", "Stop-losses", 85), ("open_pnl", "Still open ($)", 105)],
                                 empty="Run a Backtest to see how much each stock made or lost for the strategy.")
        ttk.Label(self.s_tree.frame, style="Hint.TLabel", text=(
            "Strategy % = all of the strategy's trades in this stock compounded · Stock itself % = buying it on "
            "day one and holding · Total P/L = dollars it added to the account")).pack(
            side="bottom", anchor="w", before=self.s_tree)

    def _build_settings(self, nb):
        f = ttk.Frame(nb, padding=20)
        nb.add(f, text="Settings")
        self.set_vars = {}
        for i, (k, (label, _, hint)) in enumerate(EDITABLE.items()):
            ttk.Label(f, text=label, font=(FONT, 10, "bold")).grid(row=i, column=0, sticky="w", pady=5)
            cur = getattr(self.s, k)
            v = tk.StringVar(value=str(int(cur)) if isinstance(cur, bool) else str(cur))
            if k == "strategy":
                w = ttk.Combobox(f, textvariable=v, values=list(STRATEGIES), state="readonly", width=22)
            else:
                w = ttk.Entry(f, textvariable=v, width=24,
                              show="•" if k in ("telegram_token", "discord_webhook") else "")
            w.grid(row=i, column=1, sticky="w", padx=16)
            ttk.Label(f, text=hint, style="Hint.TLabel").grid(row=i, column=2, sticky="w")
            self.set_vars[k] = v
        n = len(EDITABLE)
        btns = ttk.Frame(f)
        btns.grid(row=n, column=1, columnspan=2, sticky="w", padx=16, pady=14)
        ttk.Button(btns, text="Save settings", style="Accent.TButton", command=self.save).pack(side="left")
        ttk.Button(btns, text="Find my chat id", command=self.find_chat).pack(side="left", padx=8)
        ttk.Button(btns, text="Send test alert", command=self.test_alert).pack(side="left")
        self.params_var = tk.StringVar()
        ttk.Label(f, textvariable=self.params_var, style="Hint.TLabel").grid(row=n + 1, column=0, columnspan=3,
                                                                              sticky="w")
        ttk.Label(f, style="Hint.TLabel", justify="left", text=(
            "Changes apply from the next check. Paper / LIVE is switched with the button at the top right; it is "
            "never saved, so the app always opens on paper.\n"
            f"The Telegram token and Discord webhook URL are stored in {ui_settings_path(self.s)} on this computer "
            "(not synced to OneDrive). Anyone with the webhook URL can post to that channel."
        )).grid(row=n + 2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.refresh_params_label()

    def _build_report(self, nb):
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text="Report")
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        self.report_btn = self._busy_button(bar, "Report now", lambda: self.worker.send("report"))
        self.report_btn.pack(side="left")
        ttk.Label(bar, style="Hint.TLabel", text=(
            "  Made automatically 10 minutes after each US close (≈ 05:10 Malaysia time, 04:10 in US summer). "
            "Saved in the reports folder of the data folder (Settings tab) and sent as an alert.")).pack(side="left")
        self.report_text = tk.Text(f, font=(MONO, 10), state="disabled", relief="flat", wrap="none",
                                   bg="#1c1c1c", fg="#d0d0d0", padx=12, pady=10)
        sb = ttk.Scrollbar(f, orient="vertical", command=self.report_text.yview)
        self.report_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y", pady=(8, 0))
        self.report_text.pack(fill="both", expand=True, pady=(8, 0))
        from .report import latest
        self.on_report(latest(self.s.state_dir) or "No report yet. The first one appears after today's close, "
                                                     "or press “Report now”.")

    def on_report(self, text):
        if not text:
            return
        self.report_text.config(state="normal")
        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", text)
        self.report_text.config(state="disabled")

    def _build_log(self, nb):
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text="Log")
        self.log_text = tk.Text(f, font=(MONO, 9), state="disabled", relief="flat",
                                bg="#1c1c1c", fg="#d0d0d0", insertbackground="#d0d0d0", padx=10, pady=8)
        self.log_text.tag_configure("warn", foreground=AMBER)
        self.log_text.tag_configure("err", foreground=RED)
        sb = ttk.Scrollbar(f, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    # ---------- labels ----------
    def refresh_strategy_label(self):
        st = make_strategy(self.s)
        self.strat_var.set(f"Strategy: {st.TITLE} ({fmt_params(st.params)})")

    def refresh_params_label(self):
        lines = [f"{n}: {fmt_params(p)}" for n, p in self.s.params.items() if p]
        self.params_var.set("Tuned parameters in use: " + ("; ".join(lines) if lines else "none (defaults)"))

    # ---------- actions ----------
    def _read_settings(self):
        new = {k: EDITABLE[k][1](self.set_vars[k].get().strip()) for k in EDITABLE}
        if new["strategy"] not in STRATEGIES:
            raise ValueError("Unknown strategy.")
        for k in ("max_position_pct", "max_daily_loss_pct"):
            if not 0 < new[k] <= 1:
                raise ValueError("Fractions must be between 0 and 1 (0.2 means 20%).")
        for k in ("stop_loss_pct", "trailing_stop_pct"):
            if not 0 <= new[k] < 1:
                raise ValueError("Stop-loss and trailing stop must be between 0 and 1 (0 turns them off).")
        if new["take_profit_pct"] < 0:
            raise ValueError("Take-profit can't be negative (0 turns it off).")
        if new["max_positions"] < 1 or new["max_orders_per_day"] < 1:
            raise ValueError("Counts must be at least 1.")
        if new["capital_limit"] < 0:
            raise ValueError("Money for the program can't be negative (0 means the whole account).")
        if new["max_positions"] * new["max_position_pct"] > 1.0001:
            raise ValueError("Max positions × size per position is over 100%: that would need margin.")
        return new

    def _apply(self, new):
        for k, v in new.items():
            setattr(self.s, k, v)
        save_settings(self.s)
        self.worker.send("settings", {**new, "params": self.s.params})
        self.refresh_strategy_label()
        self.refresh_params_label()

    def save(self):
        try:
            new = self._read_settings()
        except ValueError as e:
            messagebox.showerror("Invalid setting", str(e))
            return
        self._apply(new)
        messagebox.showinfo("Saved", "Settings saved. They apply from the next check.")

    def use_selected(self):
        sel = self.r_tree.selection()
        if not sel:
            messagebox.showinfo("Pick a row", "Select a row in the table first (run Compare or Optimize).")
            return
        row = self.table_rows[self.r_tree.index(sel[0])]
        name, params = row["strategy"], row["params"]
        if not messagebox.askyesno("Use for trading",
                                   f"Trade with {STRATEGIES[name].TITLE} ({fmt_params(params)})?\n\n"
                                   "It takes effect from the next daily scan."):
            return
        self.s.params = {**self.s.params, name: dict(params)}
        self.set_vars["strategy"].set(name)
        try:
            new = self._read_settings()
        except ValueError as e:
            messagebox.showerror("Invalid setting", str(e))
            return
        self._apply(new)
        self._fill_research_table(self.table_kind, self.table_rows)

    def find_chat(self):
        tok = self.set_vars["telegram_token"].get().strip()
        if not tok:
            messagebox.showinfo("Telegram", "Paste your bot token first.")
            return
        self.worker.send("telegram_find", tok)

    def test_alert(self):
        tok, cid = self.set_vars["telegram_token"].get(), self.set_vars["telegram_chat_id"].get()
        hook = self.set_vars["discord_webhook"].get()
        if not ((tok.strip() and cid.strip()) or Notifier(discord_webhook=hook).discord_on):
            messagebox.showinfo("Alerts", "Fill in the Telegram token + chat id, or a Discord webhook URL "
                                          "(it starts with https://discord.com/api/webhooks/).")
            return
        self.worker.send("telegram_test", tok, cid, hook)

    def toggle_auto(self):
        self.auto_on = not self.auto_on
        self.worker.send("auto", self.auto_on)
        self.refresh_auto()

    def refresh_auto(self):
        self.auto_btn.config(text="■  Stop auto-trading" if self.auto_on else "▶  Start auto-trading")
        awake = keep_awake(self.auto_on)
        if self.auto_on:
            self.card_auto.set("Running", "checks every minute" + (" · PC kept awake" if awake else ""), GREEN)
        else:
            self.card_auto.set("Stopped", "press Start to begin", MUTED)

    def refresh_pause_btn(self):
        paused = os.path.exists(self.s.kill_switch_file)
        self.pause_btn.config(text="▶  Resume orders" if paused else "⏸  Pause orders")
        if paused and self.auto_on:
            self.card_auto.set("Paused", "orders are blocked", AMBER)

    def toggle_pause(self):
        f = self.s.kill_switch_file
        if os.path.exists(f):
            os.remove(f)
            log.info("Orders resumed")
            self.refresh_auto()
        else:
            open(f, "w").close()
            log.warning("Orders paused: no new orders, stop-losses or re-prices until resumed")
        self.refresh_pause_btn()

    def toggle_env(self):
        if self.s.trd_env == "REAL":
            os.environ.pop("QT_ALLOW_REAL", None)
            self._set_env("SIMULATE")
            return
        ans = simpledialog.askstring(
            "Switch to LIVE trading",
            "LIVE mode sends orders from your REAL account with REAL money.\n"
            "You can lose money. The current strategy, sizes and stop-loss will be used.\n"
            "You also need to unlock trading in OpenD yourself.\n\n"
            "Type LIVE to confirm:",
            parent=self)
        if ans is None:
            return
        if ans.strip() != "LIVE":
            messagebox.showinfo("Not switched", "Still on paper trading.")
            return
        os.environ["QT_ALLOW_REAL"] = "YES"
        self._set_env("REAL")

    def _set_env(self, env):
        self.s.trd_env = env
        self.auto_on = False
        self.refresh_auto()
        real = env == "REAL"
        self.mode_pill.config(text="  LIVE · REAL MONEY  " if real else "  PAPER  ",
                              bg="#da3633" if real else "#238636")
        self.env_btn.config(text="Back to paper" if real else "Switch to LIVE…")
        self.worker.send("env", env)

    # ---------- updates from worker ----------
    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                try:
                    getattr(self, f"on_{kind}")(data)
                except Exception:  # noqa: BLE001  a display bug must never freeze the window
                    log.exception("UI update '%s' failed", kind)
        except queue.Empty:
            pass
        finally:
            self.after(200, self.poll)

    def on_idle(self, _):
        for b in self.busy_buttons:
            b.state(["!disabled"])
            b.config(text=b.base_text)

    def on_scan_progress(self, nt):
        n, t = nt
        self.scan_btn.config(text=f"Scanning {n}/{t}…")
        if n >= t and not self.scan_btn.instate(["disabled"]):  # background (auto) scan: restore label
            self.after(1500, lambda: self.scan_btn.config(text=self.scan_btn.base_text))

    def on_progress(self, text):
        self.opt_btn.config(text=text)

    def on_log(self, item):
        level, line = item
        self.log_text.config(state="normal")
        tag = "err" if level >= logging.ERROR else "warn" if level >= logging.WARNING else ""
        self.log_text.insert("end", line + "\n", tag)
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def on_connected(self, ok):
        self.conn_var.set("● Connected to OpenD" if ok else "● OpenD disconnected, retrying…")
        self.conn_label.configure(foreground=GREEN if ok else RED)

    def on_error(self, msg):
        self.conn_var.set(f"● {msg[:110]}")
        self.conn_label.configure(foreground=RED)

    def on_status(self, d):
        a, pos = d["acc"], d["pos"]
        total, cash, inv = a.get("total_assets", 0), a.get("cash", 0), a.get("market_val", 0)
        self.card_total.set(money(total), "paper account" if self.s.trd_env != "REAL" else "LIVE account")
        self.card_cash.set(money(cash), f"{cash / total * 100:.0f}% of assets" if total else "")
        n = len(pos)
        pending = len(d["book"]["open_orders"])
        self.card_inv.set(money(inv), f"{n}/{self.s.max_positions} positions" +
                          (f" · {pending} order(s) working" if pending else ""))
        pl = float(pos["pl_val"].sum()) if n and "pl_val" in pos else 0.0
        self.card_pl.set(f"{'+' if pl >= 0 else '−'}${abs(pl):,.0f}", "unrealised",
                         GREEN if pl > 0 else RED if pl < 0 else None)
        rows = pos.to_dict("records") if n else []
        for r in rows:
            mine = r["code"] in d["book"].get("owned", {}) or not self.s.manage_only_own
            r["bot"] = "✓ yes" if mine else "yours"
            name, chg = d.get("ext", {}).get(r["code"], ("", None))
            r["ext"] = f"{chg:+.1%} {name}" if chg is not None else ""
            cost = float(r.get("cost_price") or 0)
            if mine and cost > 0:
                peak = max(d["book"].get("peak", {}).get(r["code"], cost), float(r.get("nominal_price") or 0))
                stop, _, target = Engine.exit_levels(cost, peak, self.s)
                r["stop"] = f"{stop:,.2f}" if stop > 0 else "off"
                r["target"] = f"{target:,.2f}" if target != float("inf") else "off"
            else:
                r["stop"] = r["target"] = "—"
        self._fill(self.pos_tree, rows, fmt={"qty": lambda x: f"{int(float(x)):,}",
                                             "pl_ratio": lambda x: f"{float(x):+.2f}%",
                                             "market_val": lambda x: f"{float(x):,.0f}",
                                             "pl_val": lambda x: f"{float(x):+,.0f}"},
                   color=lambda r: "up" if r.get("pl_val", 0) > 0 else "down" if r.get("pl_val", 0) < 0 else "")

    def on_plan(self, data):
        plan, preview = data
        self._fill(self.plan_tree, plan,
                   color=lambda r: "warn" if str(r.get("status", "")).startswith(("BLOCKED", "ERROR"))
                   else "up" if r.get("side") == "BUY" else "down")
        if not plan:
            self.plan_tree.empty_label.config(
                text=f"No buy or sell signals · scanned {datetime.now(ET):%H:%M} ET")
        if preview:
            self.nb.select(1)
            if not plan:
                messagebox.showinfo("Scan finished", "No buy or sell signals today.")

    def on_orders_changed(self, _):
        self.load_orders()

    def on_backtest(self, res):
        strat, r, split = res
        m = r["metrics"]
        self.chart.plot([(f"{strat.NAME} strategy", r["equity"], BLUE),
                         ("buy & hold (equal weight)", r["benchmark"], MUTED)], split=split)
        self.r_summary.set(
            f"{strat.TITLE} ({fmt_params(strat.params)}):  CAGR {pct(m['cagr'])} vs buy & hold {pct(m['bench_cagr'])} · "
            f"max drawdown {pct(m['max_drawdown'])} vs {pct(m['bench_max_drawdown'])} · Sharpe {m['sharpe']} · "
            f"{m['trades']} trades, win rate {rate(m['win_rate'])}, avg win {pct(m['avg_win'])}, "
            f"avg loss {pct(m['avg_loss'])}, {m['stops']} stop-loss exits.")
        bs = r["by_symbol"]
        rows = bs.to_dict("records") if len(bs) else []
        money_fmt = lambda x: f"{float(x):+,.0f}"  # noqa: E731
        self._fill(self.s_tree, rows,
                   fmt={"win_rate": rate, "avg_return": pct, "bh_return": pct, "strat_return": pct, "pnl": money_fmt,
                        "open_pnl": lambda x: money_fmt(x) if x else ""},
                   color=lambda r: "up" if r["pnl"] > 0 else "down" if r["pnl"] < 0 else "")
        self.r_nb.select(0)  # chart; the By stock tab is filled too

    def on_ranking(self, scan):
        if not scan:
            return
        n_sig = sum(1 for r in scan["rows"] if r["signal"])
        st = make_strategy(self.s)
        at = scan.get("at")
        when = f"{scan['time']} ({at.astimezone(MYT):%d %b %H:%M} Malaysia)" if at else scan["time"]
        self.rank_var.set(f"Scan at {when} · {st.TITLE} ({fmt_params(st.params)}) · {len(scan['rows'])} stocks, "
                          f"{n_sig} with a buy signal")
        tags = {"buy": "up", "hold": "up", "sell": "down", "waiting for a slot": "warn",
                "cooling down after stop-loss": "warn", "not enough history": "muted"}
        self._fill(self.rank_tree, scan["rows"], color=lambda r: tags.get(r["status"], ""))

    def on_table(self, data):
        kind, df = data
        self.r_nb.select(1)
        rows = df.to_dict("records")
        self._fill_research_table(kind, rows)
        if kind == "optimize" and rows:
            b = rows[0]
            self.r_summary.set(
                f"Best on the training period: {fmt_params(b['params'])} → test period CAGR {pct(b['oos_cagr'])}, "
                f"Sharpe {b['oos_sharpe']} (buy & hold {pct(b['oos_bench_cagr'])}). Select a row and press "
                f"“Use selected for trading” to adopt it.")
        elif kind == "compare":
            self.r_summary.set("All strategies with their current parameters. Select one and press "
                               "“Use selected for trading”, or Optimize it first.")

    def _fill_research_table(self, kind, rows):
        self.table_kind, self.table_rows = kind, rows
        active = (self.s.strategy, make_strategy(self.s).params)
        shown = [{**r,
                  "strategy": ("★ " if (r["strategy"], r["params"]) == active else "") + r["strategy"],
                  "beat": "✓ yes" if r["oos_cagr"] > r["oos_bench_cagr"] else "✗ no"} for r in rows]
        # green = made money in the test period, red = lost money (★ = strategy in use)
        self._fill(self.r_tree, shown,
                   fmt={"params": fmt_params, **{k: pct for k in ("is_cagr", "is_max_drawdown", "oos_cagr",
                                                                   "oos_max_drawdown", "oos_bench_cagr")},
                        "oos_win_rate": rate},
                   color=lambda r: "up" if r["oos_cagr"] > 0 else "down" if r["oos_cagr"] < 0 else "")

    def on_telegram(self, msg):
        messagebox.showinfo("Alerts", msg)

    def on_chat_id(self, cid):
        if cid:
            self.set_vars["telegram_chat_id"].set(cid)
            messagebox.showinfo("Telegram", f"Found chat id {cid}. Press Save settings, then Send test alert.")
        else:
            messagebox.showinfo("Telegram", "No messages found. Send any message to your bot in Telegram, "
                                            "then try again.")

    def load_orders(self):
        p = os.path.join(self.s.state_dir, "orders.csv")
        rows = []
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                rows = list(csv.DictReader(f))[::-1]
            for r in rows:
                try:
                    r["time_my"] = datetime.fromisoformat(r["time"]).astimezone(MYT).strftime("%m-%d %H:%M")
                except (KeyError, ValueError):
                    r["time_my"] = ""
        self._fill(self.ord_tree, rows,
                   color=lambda r: "warn" if not str(r.get("status", "")).startswith("SENT")
                   else "up" if r.get("side") == "BUY" else "down")

    def _fill(self, tree, rows, fmt=None, color=None):
        fmt = fmt or {}
        tree.delete(*tree.get_children())
        for i, r in enumerate(rows):
            vals = []
            for c in tree.cols:
                v = r.get(c, "")
                try:
                    v = fmt[c](v) if c in fmt else (f"{v:,.2f}" if isinstance(v, float) else v)
                except (TypeError, ValueError):
                    pass
                vals.append(v)
            tags = [t for t in ("odd" if i % 2 else "", color(r) if color else "") if t]
            tree.insert("", "end", values=vals, tags=tags)
        if rows:
            tree.empty_label.place_forget()
        else:
            tree.empty_label.place(relx=0.5, rely=0.45, anchor="center")

    def _foot_text(self, now_et):
        h, m = map(int, self.s.run_after.split(":"))
        t = now_et.replace(hour=h, minute=m, second=0, microsecond=0).astimezone(MYT)
        return (f"Trades once per trading day after {self.s.run_after} ET ({t:%H:%M} Malaysia time) using "
                "yesterday's completed bars · checks stop-losses and unfilled orders every minute · "
                "Not investment advice.")

    def tick_clock(self):
        now = datetime.now(ET)
        is_open = market_hours(now, "09:30")
        my = now.astimezone(MYT)
        self.clock_var.set(f"{my:%a %d %b · %H:%M} Malaysia")
        self.market_var.set(f"New York {now:%a %H:%M} ET · " + ("● Market hours" if is_open else "● Market closed"))
        self.market_label.configure(foreground=GREEN if is_open else MUTED)
        self.foot_var.set(self._foot_text(now))
        self.refresh_pause_btn()
        self.after(15000, self.tick_clock)

    def restart(self):
        """Close and reopen the app so code updates load. Auto-trading picks up where it was
        (paper only: the app always reopens on paper, so a LIVE session is not resumed)."""
        live = self.s.trd_env == "REAL"
        if live and not messagebox.askyesno(
                "Restart", "You are on LIVE. The app reopens on paper and LIVE auto-trading will NOT "
                           "resume by itself. Restart anyway?"):
            return
        resume = self.auto_on and not live
        with open(os.path.join(self.s.state_dir, RESUME_FILE), "w") as f:
            json.dump({"pid": os.getpid(), "time": time.time(), "auto": resume}, f)
        if self.auto_on:
            Notifier(self.s.telegram_token, self.s.telegram_chat_id, discord_webhook=self.s.discord_webhook).send(
                f"[{self.worker._tag()}] ↻ Restarting to load updates" +
                (": auto-trading resumes in a few seconds" if resume else ": auto-trading will NOT resume"),
                block=True)
        import subprocess
        if WINDOWS:
            subprocess.Popen([sys.executable, "-m", "qtrader.app"], cwd=ROOT,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        else:  # own session, so it outlives this process and the Terminal window that started it
            subprocess.Popen([sys.executable, "-m", "qtrader.app"], cwd=ROOT, start_new_session=True)
        self.worker.send("quit")
        self.destroy()

    def on_close(self):
        if self.auto_on and not messagebox.askyesno(
                "Quit", "Auto-trading is running. Closing the window stops it. Quit anyway?"):
            return
        if self.auto_on:  # sent right away (not queued): the process ends in a moment
            Notifier(self.s.telegram_token, self.s.telegram_chat_id, discord_webhook=self.s.discord_webhook).send(
                f"[{self.worker._tag()}] ■ Auto-trading stopped: the app window was closed. "
                "No trades or stop-losses until it is opened and started again.", block=True)
        self.worker.send("quit")
        self.destroy()


RESUME_FILE = "restart.json"


RESUME_WAIT_S = 300  # the old window finishes its current check (a scan can take ~2 min) first


def take_resume_flag(state_dir):
    """Called on start-up. If this start comes from the Restart button (flag under a minute old)
    and auto-trading was on, returns the previous window's process id (0 if unknown); else None.
    The flag is used once and deleted."""
    path = os.path.join(state_dir, RESUME_FILE)
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            flag = json.load(f)
    except (OSError, ValueError):
        flag = {}
    finally:
        os.remove(path)
    if time.time() - flag.get("time", 0) > 60 or not flag.get("auto"):
        return None
    return int(flag.get("pid") or 0)


def process_running(pid):
    """True while that process exists; False when it has exited or it can't be told."""
    if not pid:
        return False
    if not WINDOWS:
        try:
            os.kill(int(pid), 0)        # signal 0: only checks that the process exists
            return True
        except PermissionError:         # exists, but belongs to another user
            return True
        except (OSError, ValueError):
            return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, int(pid))   # SYNCHRONIZE
        if not h:
            return False
        running = k32.WaitForSingleObject(h, 0) != 0        # 0 = it has exited
        k32.CloseHandle(h)
        return running
    except (AttributeError, OSError):
        return False


_caffeinate = None   # macOS: the running `caffeinate` process while auto-trading is on


def keep_awake(on):
    """While auto-trading runs, ask Windows not to sleep when idle (the screen may still turn off).
    Closing the laptop lid or pressing Sleep still sleeps the PC. Windows drops the request
    by itself when the app exits. Returns True if the PC is being kept awake.
    On macOS the same is done by the built-in `caffeinate -i`, tied to this process (-w) so it
    ends with the app even after a crash."""
    global _caffeinate
    if sys.platform == "darwin":
        if on and (_caffeinate is None or _caffeinate.poll() is not None):
            try:
                import subprocess
                _caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except OSError:
                _caffeinate = None
        elif not on and _caffeinate is not None:
            _caffeinate.terminate()
            _caffeinate = None
        return bool(on and _caffeinate is not None)
    try:
        import ctypes
        es_continuous, es_system_required = 0x80000000, 0x00000001
        flags = es_continuous | (es_system_required if on else 0)
        ok = ctypes.windll.kernel32.SetThreadExecutionState(flags) != 0
        return on and ok
    except (AttributeError, OSError):   # not Windows
        return False


def main():
    try:  # sharp text on high-DPI screens; own taskbar icon instead of Python's
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("USAutoTrader.App")
    except Exception:  # noqa: BLE001
        pass
    try:
        App().mainloop()
    except Exception:  # pythonw has no console: leave a trace and tell the user
        import traceback
        state = Settings().state_dir
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "crash.log"), "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        messagebox.showerror("US Auto Trader crashed", traceback.format_exc()[-800:])


if __name__ == "__main__":
    main()
