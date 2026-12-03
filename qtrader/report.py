"""Daily close report: what happened today, and how the account is doing vs SPY.

Written once per trading day, ~10 minutes after the close, by Engine.tick():
  * state/reports/YYYY-MM-DD.txt   the report text (also shown in the app and sent as an alert)
  * state/daily.csv                one row per day, used for "paper vs backtest" tracking
"""
import csv
import logging
import os
from datetime import datetime

log = logging.getLogger(__name__)

HISTORY_FIELDS = ["date", "env", "total_assets", "program_value", "day_pnl", "day_return", "spy_day",
                  "top5_day", "top5", "qqq_day", "cash", "cash_other"]
TOP_N = 5          # "buy the top-scored N" benchmark
WEEK = 5           # trading days in "vs last week"


def _f(r, key):
    """Float from a history row, None when blank or missing (older files lack the newer columns)."""
    v = r.get(key)
    return None if v in ("", None) else float(v)


def _compound(rows, key):
    """Compounded return of a daily-return column; None if any day is missing."""
    vals = [_f(r, key) for r in rows]
    if not vals or any(v is None for v in vals):
        return None
    out = 1.0
    for v in vals:
        out *= 1 + v
    return out - 1


def top_picks(engine, today, n=TOP_N):
    """The n best-scored stocks from today's scan (rank 1 = best), or [] if there was no scan today."""
    scan = getattr(engine, "last_scan", None)
    if not scan or scan["at"].date().isoformat() != today:
        return []
    return [r["code"] for r in scan["rows"] if isinstance(r["rank"], int)][:n]


def read_history(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_history(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        w.writerows(rows)


def _pct(x):
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _money(x):
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


def build(engine, now_et):
    """Returns (report text, history row). Reads the account; places no orders."""
    s, br = engine.s, engine.broker
    today = now_et.date().isoformat()
    st = engine._load_state(today)
    book = engine.load_book()
    hist_path = os.path.join(s.state_dir, "daily.csv")
    hist = [r for r in read_history(hist_path) if r["date"] != today and r["env"] == s.trd_env]

    acc = br.account_summary()
    total = float(acc.get("total_assets", 0))
    # "today" runs from the previous recorded close, like SPY/QQQ's day change, so overnight
    # moves are counted; the value at the open is only used when there is no earlier close.
    hist = _close_to_close(hist)
    start = (float(hist[-1]["total_assets"]) if hist else None) or st.get("day_start_assets")
    day_pnl = total - start if start else 0.0
    day_ret = day_pnl / start if start else None
    idx = br.day_changes(["US.SPY", "US.QQQ"])
    spy, qqq = idx.get("US.SPY"), idx.get("US.QQQ")

    tbl = br.positions_table()
    rows = tbl.to_dict("records") if len(tbl) else []
    held = engine.managed(book, {r["code"]: int(r["qty"]) for r in rows})
    lines_pos, prog_value, prog_pl = [], 0.0, 0.0
    for r in rows:
        if r["code"] not in held:
            continue
        qty, cost, price = held[r["code"]], float(r.get("cost_price") or 0), float(r.get("nominal_price") or 0)
        value, pl = qty * price, qty * (price - cost)
        prog_value += value
        prog_pl += pl
        ret = price / cost - 1 if cost else 0.0
        lines_pos.append((pl, f"  {r['code'][3:]:6s} {qty:>6,} @ {cost:,.2f} → {price:,.2f}  {ret:+.1%}  ({_money(pl)})"))
    lines_pos = [t for _, t in sorted(lines_pos, reverse=True)]

    orders = br.todays_orders()
    cash = acc.get("cash")
    cash_line, cash_other = _cash_line(cash, _f(hist[-1], "cash") if hist else None, orders)
    if len(orders) and s.manage_only_own and "remark" in orders:
        orders = orders[orders["remark"] == "qtrader"]
    lines_ord = []
    for o in (orders.to_dict("records") if len(orders) else []):
        side = str(o.get("trd_side", "")).replace("TrdSide.", "")
        dealt, qty = int(o.get("dealt_qty") or 0), int(o.get("qty") or 0)
        fill = f"filled {dealt}/{qty} @ {float(o.get('dealt_avg_price') or 0):,.2f}" if dealt else f"not filled ({o.get('order_status')})"
        lines_ord.append(f"  {side:4s} {o['code'][3:]:6s} {fill}")

    exits, blocked = [], []
    jpath = os.path.join(s.state_dir, "orders.csv")
    if os.path.exists(jpath):
        with open(jpath, encoding="utf-8") as f:
            for j in csv.DictReader(f):
                if not j["time"].startswith(today):
                    continue
                if j["status"].startswith("BLOCKED"):
                    blocked.append(f"  {j['side']} {j['code'][3:]}: {j['status'][9:]}")
                elif j["side"] == "SELL" and j["reason"].split(":")[0] in ("stop-loss", "trailing stop", "take-profit"):
                    exits.append(f"  {j['code'][3:]}: {j['reason']}")

    picks = top_picks(engine, today)
    top5 = None
    if picks:
        ch = br.day_changes(picks)
        vals = [ch[c] for c in picks if ch.get(c) is not None]
        top5 = sum(vals) / len(vals) if vals else None

    record = {"date": today, "env": s.trd_env, "total_assets": round(total, 2),
              "program_value": round(prog_value, 2), "day_pnl": round(day_pnl, 2),
              "day_return": "" if day_ret is None else round(day_ret, 6),
              "spy_day": "" if spy is None else round(spy, 6),
              "qqq_day": "" if qqq is None else round(qqq, 6),
              "top5_day": "" if top5 is None else round(top5, 6), "top5": " ".join(c[3:] for c in picks),
              "cash": "" if cash is None else round(cash, 2),
              "cash_other": "" if cash_other is None else round(cash_other, 2)}
    allrows = hist + [record]
    since = _since_start(allrows)
    bt, strat_cmp = None, {}
    try:
        strat_cmp = strategy_compare(engine, today, since["first"] if since and since["days"] >= 2 else None,
                                     float(allrows[0]["total_assets"]))
        bt = strat_cmp.get("since", {}).get(s.strategy)
    except Exception as e:  # noqa: BLE001  the report must never fail because of this
        log.warning("strategy comparison skipped: %s", e)

    tag = "LIVE" if s.trd_env == "REAL" else "paper"
    out = [f"📊 US Auto Trader · {now_et:%a %d %b %Y} close ({tag})",
           f"Account {_money(total)[1:]} · today {_money(day_pnl)} ({_pct(day_ret)}) · SPY {_pct(spy)} · QQQ {_pct(qqq)}"]
    if cash_line:
        out.append(cash_line)
    out += _comparison_lines(allrows, day_ret, spy, qqq, top5, picks)
    if since:
        out.append(f"\nSince {since['first']}: account {_pct(since['acct'])} · SPY {_pct(since['spy'])} · "
                   f"QQQ {_pct(since['qqq'])} ({since['days']} trading day{'s' if since['days'] != 1 else ''})")
        dd = since["dd"]
        out.append(f"Max drawdown (at closes): account {_pct(dd['acct'])} · SPY {_pct(dd['spy'])} · "
                   f"QQQ {_pct(dd['qqq'])}")
    if bt is not None:
        gap = since["acct"] - bt
        out.append(f"Backtest of the same days: {_pct(bt)} → paper is {abs(gap) * 100:.2f} pts "
                   f"{'ahead of' if gap >= 0 else 'behind'} the backtest")
    out += _strategy_lines(strat_cmp, s.strategy)
    out.append(f"\nProgram positions ({len(lines_pos)}/{s.max_positions}) · value {_money(prog_value)[1:]} · "
               f"open P/L {_money(prog_pl)}")
    out += lines_pos or ["  none"]
    out.append("\nToday's orders")
    out += lines_ord or ["  none"]
    if exits:
        out.append("\nProtective exits")
        out += exits
    if blocked:
        out.append("\nBlocked by risk rules")
        out += blocked
    if not start:
        out.append("\n(Day start unknown: the program wasn't running at the open, so today's P/L is 0.)")
    return "\n".join(out), record


def _close_to_close(rows):
    """Copies of the history rows with each day_return recomputed from the previous row's
    total_assets (close to close). Older reports measured from the open and missed overnight
    moves; the first row has no earlier close and keeps its own value."""
    out, prev = [], None
    for r in rows:
        r = dict(r)
        total = _f(r, "total_assets")
        if prev and total is not None:
            r["day_return"] = round(total / prev - 1, 6)
            r["day_pnl"] = round(total - prev, 2)
        prev = total
        out.append(r)
    return out


def _cents(x):
    x = round(x, 2)    # no "−$0.00" from float noise
    return f"{'+' if x >= 0 else '−'}${abs(x):,.2f}"


def _cash_line(cash, prev_cash, orders):
    """'Cash $X · today: −$Y from trades, +$Z not from trades (dividends, fees, ...)'.
    Trades = today's fills on the whole account (buys take cash, sells bring it in), at fill
    price; whatever else moved the cash (dividends, commissions, interest) is the remainder.
    Returns (line, remainder); the remainder is None when it can't be worked out."""
    if cash is None:
        return None, None
    line = f"Cash ${cash:,.2f}"
    if prev_cash is None:
        return line + " (the daily cash change shows from the next report)", None
    trades = 0.0
    for o in (orders.to_dict("records") if len(orders) else []):
        side = str(o.get("trd_side", "")).replace("TrdSide.", "")
        amount = int(o.get("dealt_qty") or 0) * float(o.get("dealt_avg_price") or 0)
        trades += amount if side.startswith("SELL") else -amount
    other = cash - prev_cash - trades
    line += f" · today {_cents(cash - prev_cash)}: {_cents(trades)} from trades"
    if abs(other) >= 0.01:
        line += f", {_cents(other)} not from trades (dividends, fees, interest)"
    return line, other


def _comparison_lines(allrows, day_ret, spy, qqq, top5, picks):
    """Today / yesterday / last-5-days table: account vs SPY vs 'buy today's top 5 by score'."""
    yest = allrows[-2] if len(allrows) >= 2 else None
    week = allrows[-WEEK:] if len(allrows) >= WEEK else None
    cols = ["Today", "Yesterday", f"Last {WEEK} days"]
    rows = [("Account", day_ret, _f(yest, "day_return") if yest else None,
             _compound(week, "day_return") if week else None),
            ("SPY", spy, _f(yest, "spy_day") if yest else None, _compound(week, "spy_day") if week else None),
            ("QQQ", qqq, _f(yest, "qqq_day") if yest else None, _compound(week, "qqq_day") if week else None),
            (f"Top {TOP_N} by score", top5, _f(yest, "top5_day") if yest else None,
             _compound(week, "top5_day") if week else None)]
    out = [f"\n{'Comparison':16s}" + "".join(f"{c:>14s}" for c in cols)]
    for name, *vals in rows:
        out.append(f"{name:16s}" + "".join(f"{_pct(v):>14s}" for v in vals))
    now = float(allrows[-1]["total_assets"])
    parts = []
    if yest:
        parts.append(f"vs yesterday {_money(now - float(yest['total_assets']))}")
    if len(allrows) > WEEK:
        prev = allrows[-WEEK - 1]
        parts.append(f"vs last week ({prev['date']}) {_money(now - float(prev['total_assets']))}")
    if parts:
        out.append("Account " + " · ".join(parts))
    if len(allrows) < WEEK:
        out.append(f"(last {WEEK} days fills in after {WEEK} reports; {len(allrows)} so far)")
    if picks:
        out.append(f"Top {TOP_N} by score today: {' '.join(c[3:] for c in picks)} "
                   f"(equal weight, close-to-close, no costs)")
    else:
        out.append(f"(Top {TOP_N}: no scan today, so no picks to compare)")
    return out


def _strategy_lines(cmp, current):
    """Backtest of every strategy over the last month and over the paper period."""
    if not cmp or all(v is None for v in cmp.get("month", {}).values()):
        return []
    from .strategy import STRATEGIES
    has_since = bool(cmp.get("since"))
    head = f"{'Strategy (backtest)':24s}{'Last month':>12s}" + (f"{'Since start':>13s}" if has_since else "")
    out = ["\n" + head]
    for name, ret in sorted(cmp["month"].items(), key=lambda kv: -(kv[1] if kv[1] is not None else -9)):
        line = f"{STRATEGIES[name].TITLE + (' ← yours' if name == current else ''):24s}{_pct(ret):>12s}"
        if has_since:
            line += f"{_pct(cmp['since'].get(name)):>13s}"
        out.append(line)
    out.append(f"(each strategy with its saved settings, same stocks/stops/costs; month from {cmp['month_from']})")
    return out


def _bt_inputs(engine):
    """Bars (cache refreshed if older than an hour) and earnings dates for the backtests."""
    from .data import BarStore
    s = engine.s
    data = BarStore(engine.broker, os.path.join(s.state_dir, "bars"), max_age_hours=1).get_many(
        engine.universe(), on_skip=log.info)
    earnings = None
    if s.earnings_block_days:
        from .earnings import EarningsStore
        earnings = EarningsStore(engine.broker, os.path.join(s.state_dir, "earnings")).history_many(list(data))
    return data, earnings


def strategy_compare(engine, today, since_first, start_cash):
    """{'month': {strategy: return}, 'since': {...}, 'month_from': date}. 'since' covers the
    paper period and is only filled when it is at least 2 days long (since_first not None)."""
    from datetime import date, timedelta
    from .strategy import STRATEGIES, make_strategy
    data, earnings = _bt_inputs(engine)
    month_from = (date.fromisoformat(today) - timedelta(days=30)).isoformat()
    out = {"month": {}, "since": {}, "month_from": month_from}
    for name in STRATEGIES:
        strat = make_strategy(name, (engine.s.params or {}).get(name, {}))
        windows = [("month", month_from)] + ([("since", since_first)] if since_first else [])
        for key, start in windows:
            try:
                out[key][name] = _run(engine, data, earnings, strat, start, today, start_cash)
            except Exception as e:  # noqa: BLE001  one failed run must not hide the others
                log.warning("backtest %s %s skipped: %s", name, key, e)
                out[key][name] = None
    return out


def backtest_same_period(engine, first_date, today, start_cash):
    """Return of the backtest with the current settings over [first_date, today], starting flat
    with the same money. Compared with the paper account it shows how realistic the backtest is
    (fills, slippage, timing). Uses the bar cache, refreshed if older than an hour."""
    from .strategy import make_strategy
    data, earnings = _bt_inputs(engine)
    return _run(engine, data, earnings, make_strategy(engine.s), first_date, today, start_cash)


def _run(engine, data, earnings, strategy, start, end, start_cash):
    from .backtest import simulate
    s = engine.s
    res = simulate(data, strategy, cash=start_cash, start=start, end=end,
                   earnings=earnings, earnings_block_days=s.earnings_block_days,
                   max_positions=s.max_positions, position_pct=s.max_position_pct,
                   stop_loss_pct=s.stop_loss_pct, take_profit_pct=s.take_profit_pct,
                   trailing_stop_pct=s.trailing_stop_pct, gap_skip_down=s.gap_skip_down,
                   gap_skip_up=s.gap_skip_up, gap_exit_pct=s.gap_exit_pct, commission=s.commission_per_order,
                   slippage_pct=s.slippage_pct)
    eq = res["equity"]
    return float(eq.iloc[-1] / start_cash - 1)


def _since_start(rows):
    """Cumulative return and max drawdown (worst fall from a previous high, measured at daily
    closes) of the account, SPY and QQQ over the recorded days. A blank day counts as 0%."""
    if len(rows) < 1:
        return None
    out = {"first": rows[0]["date"], "days": len(rows), "dd": {}}
    for name, key in (("acct", "day_return"), ("spy", "spy_day"), ("qqq", "qqq_day")):
        level, peak, dd = 1.0, 1.0, 0.0
        for r in rows:
            level *= 1 + (_f(r, key) or 0.0)
            peak = max(peak, level)
            dd = min(dd, level / peak - 1)
        out[name], out["dd"][name] = level - 1, dd
    return out


def save(engine, now_et, text, record):
    s = engine.s
    hist_path = os.path.join(s.state_dir, "daily.csv")
    rows = [r for r in read_history(hist_path) if not (r["date"] == record["date"] and r["env"] == record["env"])]
    write_history(hist_path, sorted(rows + [record], key=lambda r: (r["env"], r["date"])))
    rdir = os.path.join(s.state_dir, "reports")
    os.makedirs(rdir, exist_ok=True)
    path = os.path.join(rdir, f"{record['date']}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + f"\n\n(generated {datetime.now(now_et.tzinfo):%Y-%m-%d %H:%M %Z})\n")
    return path


# ---------------- weekly report ----------------
def build_weekly(engine, now_et):
    """Week summary (Mon..today), built after the daily report on the week's last trading day.
    Reads daily.csv / orders.csv, current positions and a few daily bars; places no orders."""
    from datetime import date, timedelta
    s = engine.s
    today = date.fromisoformat(now_et.date().isoformat())
    monday = (today - timedelta(days=today.weekday())).isoformat()
    hist = _close_to_close([r for r in read_history(os.path.join(s.state_dir, "daily.csv"))
                            if r["env"] == s.trd_env])
    week = [r for r in hist if monday <= r["date"] <= today.isoformat()]
    before = [r for r in hist if r["date"] < monday]
    tag = "LIVE" if s.trd_env == "REAL" else "paper"
    out = [f"🗓️ US Auto Trader · week of {monday} ({tag})"]
    if not week:
        return "\n".join(out + ["No daily reports this week, nothing to summarise."])

    end_total = float(week[-1]["total_assets"])
    if before:
        start_total = float(before[-1]["total_assets"])
    else:
        start_total = float(week[0]["total_assets"]) - (_f(week[0], "day_pnl") or 0.0)
    acct = _compound(week, "day_return")
    out.append(f"Account {_money(end_total)[1:]} · week {_money(end_total - start_total)} ({_pct(acct)}) · "
               f"SPY {_pct(_compound(week, 'spy_day'))} · QQQ {_pct(_compound(week, 'qqq_day'))} · "
               f"Top {TOP_N} by score {_pct(_compound(week, 'top5_day'))}")
    dd = _since_start(week)["dd"]
    out.append(f"Max drawdown this week (at closes): account {_pct(dd['acct'])} · SPY {_pct(dd['spy'])} · "
               f"QQQ {_pct(dd['qqq'])}")

    out.append(f"\n{'Day':16s}" + "".join(f"{c:>12s}" for c in ("Account", "SPY", "QQQ", f"Top {TOP_N}")))
    for r in week:
        d = date.fromisoformat(r["date"])
        out.append(f"{d:%a %d %b}".ljust(16) + "".join(
            f"{_pct(_f(r, k)):>12s}" for k in ("day_return", "spy_day", "qqq_day", "top5_day")))

    others = [_f(r, "cash_other") for r in week]
    known = [v for v in others if v is not None]
    if known:
        missing = len(others) - len(known)
        out.append(f"\nCash not from trades (dividends, fees, interest): {_cents(sum(known))}"
                   + (f" ({missing} day{'s' if missing != 1 else ''} without data)" if missing else ""))
    else:
        out.append("\nCash not from trades: n/a (needs two daily reports in a row that record cash)")

    trades, bought = [], set()
    jpath = os.path.join(s.state_dir, "orders.csv")
    if os.path.exists(jpath):
        with open(jpath, encoding="utf-8") as f:
            for j in csv.DictReader(f):
                if not (monday <= j["time"][:10] <= today.isoformat()) or j["status"].startswith("BLOCKED"):
                    continue
                if j["side"] == "BUY":
                    bought.add(j["code"])
                trades.append(f"  {j['time'][5:10]} {j['side']:4s} {j['code'][3:]:6s} {int(float(j['qty'])):>6,}  "
                              f"{j['reason']}")
    out.append(f"\nOrders this week ({len(trades)})")
    out += trades or ["  none"]

    out += _weekly_holdings(engine, monday, bought)

    try:
        cmp = strategy_compare(engine, today.isoformat(), monday, start_total)
        lines = _strategy_lines({"month": cmp["since"], "month_from": monday}, s.strategy)
        if lines:
            lines[0] = lines[0].replace("Last month", " This week")
            lines[-1] = f"(each strategy with its saved settings, same stocks/stops/costs, from {monday})"
        out += lines
    except Exception as e:  # noqa: BLE001  the weekly report must not fail because of this
        log.warning("weekly strategy comparison skipped: %s", e)
    return "\n".join(out)


def _weekly_holdings(engine, monday, bought):
    """Each program position's move this week: from last week's close, or from the buy price
    if it was bought this week. Best first."""
    from datetime import date, timedelta
    br = engine.broker
    tbl = br.positions_table()
    rows = tbl.to_dict("records") if len(tbl) else []
    held = engine.managed(engine.load_book(), {r["code"]: int(r["qty"]) for r in rows})
    start = (date.fromisoformat(monday) - timedelta(days=10)).isoformat()
    lines = []
    for r in rows:
        code = r["code"]
        if code not in held:
            continue
        price, cost = float(r.get("nominal_price") or 0), float(r.get("cost_price") or 0)
        ref, label = None, "since last week"
        if code in bought:
            ref, label = cost, "since bought"
        else:
            try:
                bars = br.daily_bars(code, start=start)
                prev = bars[bars.index < monday]["close"]
                ref = float(prev.iloc[-1]) if len(prev) else None
            except Exception as e:  # noqa: BLE001
                log.warning("weekly: no bars for %s: %s", code, e)
        if not ref:
            lines.append((-9.0, f"  {code[3:]:6s} {held[code]:>6,}  n/a"))
            continue
        ret = price / ref - 1
        lines.append((ret, f"  {code[3:]:6s} {held[code]:>6,}  {ref:,.2f} → {price:,.2f}  {ret:+.1%}  "
                           f"({_money(held[code] * (price - ref))}, {label})"))
    out = [f"\nPositions this week ({len(lines)})"]
    out += [t for _, t in sorted(lines, reverse=True)] or ["  none"]
    return out


def save_weekly(engine, now_et, text):
    wdir = os.path.join(engine.s.state_dir, "reports", "weekly")
    os.makedirs(wdir, exist_ok=True)
    path = os.path.join(wdir, f"{now_et.date().isoformat()}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + f"\n\n(generated {datetime.now(now_et.tzinfo):%Y-%m-%d %H:%M %Z})\n")
    return path


def latest(state_dir):
    rdir = os.path.join(state_dir, "reports")
    if not os.path.isdir(rdir):
        return None
    files = sorted(f for f in os.listdir(rdir) if f.endswith(".txt"))
    if not files:
        return None
    with open(os.path.join(rdir, files[-1]), encoding="utf-8") as f:
        return f.read()
