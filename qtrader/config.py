"""Settings. Everything can be overridden by environment variables (prefix QT_)."""
import os
import sys
from dataclasses import dataclass, field


def _env(name, default):
    return os.environ.get(f"QT_{name}", default)


def default_state_dir():
    """Per-user data folder, outside OneDrive/iCloud (syncing files that change every minute can
    lock them mid-write): %LOCALAPPDATA% on Windows, ~/Library/Application Support on macOS."""
    if os.environ.get("LOCALAPPDATA"):
        return os.path.join(os.environ["LOCALAPPDATA"], "USAutoTrader", "state")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "USAutoTrader", "state")
    return "state"


@dataclass
class Settings:
    # --- universe & strategy ---
    # Scan the US stocks in this moomoo watchlist group; set QT_WATCHLIST="" to use QT_SYMBOLS instead.
    watchlist: str = _env("WATCHLIST", "US")
    symbols: list = field(default_factory=lambda: _env("SYMBOLS", "US.AAPL,US.MSFT,US.SPY").split(","))
    universe_file: str = _env("UNIVERSE_FILE", "universe.txt")  # extra codes scanned on top of the watchlist
    # best 2017-23 Sharpe (with 5 x 20% and a 25% trailing stop); see README
    strategy: str = _env("STRATEGY", "mom")   # rsi | sma | mom | breakout | multi (see strategy.py)
    params: dict = field(default_factory=dict)  # {"rsi": {"entry": 5, ...}}; empty = defaults
    max_positions: int = int(_env("MAX_POSITIONS", 5))

    # --- moomoo OpenD ---
    host: str = _env("HOST", "127.0.0.1")
    port: int = int(_env("PORT", 11111))
    security_firm: str = _env("SECURITY_FIRM", "FUTUMY")  # moomoo Malaysia
    # SIMULATE = paper account. REAL also requires QT_ALLOW_REAL=YES (see broker.py).
    trd_env: str = _env("TRD_ENV", "SIMULATE").upper()

    # --- risk ---
    max_position_pct: float = float(_env("MAX_POSITION_PCT", 0.20))   # per symbol, of the budget
    # Only buy/sell/stop positions the program itself bought; never touch your own holdings.
    manage_only_own: bool = _env("MANAGE_ONLY_OWN", "1") not in ("0", "false", "False")
    # Money the program may use, in USD. 0 = the whole account's total assets.
    capital_limit: float = float(_env("CAPITAL_LIMIT", 0))
    max_daily_loss_pct: float = float(_env("MAX_DAILY_LOSS_PCT", 0.03))
    max_orders_per_day: int = int(_env("MAX_ORDERS_PER_DAY", 10))
    limit_buffer_pct: float = float(_env("LIMIT_BUFFER_PCT", 0.002))  # limit price = last ± 0.2%
    stop_loss_pct: float = float(_env("STOP_LOSS_PCT", 0.08))  # sell if price < cost × (1 - 8%); 0 = off
    take_profit_pct: float = float(_env("TAKE_PROFIT_PCT", 0))  # sell if price ≥ cost × (1 + x); 0 = off
    trailing_stop_pct: float = float(_env("TRAILING_STOP_PCT", 0.25))  # sell if price ≤ peak × (1 - x); 0 = off
    # don't open a position if the company reports within this many trading days (today included); 0 = off
    earnings_block_days: int = int(_env("EARNINGS_BLOCK_DAYS", 0))
    # opening gap = today's open vs yesterday's close (after-hours + pre-market news); 0 = off
    gap_skip_down: float = float(_env("GAP_SKIP_DOWN", 0))  # don't buy if it opens ≥ x lower, e.g. 0.05
    gap_skip_up: float = float(_env("GAP_SKIP_UP", 0))      # don't buy if it opens ≥ x higher, e.g. 0.08
    gap_exit_pct: float = float(_env("GAP_EXIT_PCT", 0))    # sell a holding that opens ≥ x lower, e.g. 0.06
    # alert (no trading) when a holding moves ≥ x in pre-market / after-hours / overnight; 0 = off
    ext_alert_pct: float = float(_env("EXT_ALERT_PCT", 0.05))

    # --- order management ---
    order_timeout_min: int = int(_env("ORDER_TIMEOUT_MIN", 5))  # unfilled after this -> cancel & re-price
    max_reprices: int = int(_env("MAX_REPRICES", 3))

    # --- notifications (Telegram); empty = off ---
    telegram_token: str = _env("TELEGRAM_TOKEN", "")
    telegram_chat_id: str = _env("TELEGRAM_CHAT_ID", "")
    discord_webhook: str = _env("DISCORD_WEBHOOK", "")  # Discord channel webhook URL; empty = off

    # --- scheduling (US/Eastern) ---
    # trade once per day after this time, using yesterday's completed bar
    # (matches the backtest: signal at t's close, fill at t+1's open)
    run_after: str = _env("RUN_AFTER", "09:35")
    poll_seconds: int = int(_env("POLL_SECONDS", 60))

    # --- files ---
    state_dir: str = _env("STATE_DIR", default_state_dir())
    kill_switch_file: str = _env("KILL_SWITCH", "STOP")  # create this file to halt all trading

    # --- backtest costs ---
    commission_per_order: float = float(_env("COMMISSION", 1.0))
    slippage_pct: float = float(_env("SLIPPAGE_PCT", 0.0005))
