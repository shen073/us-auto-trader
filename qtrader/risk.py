"""Pre-trade risk checks. Every order must pass check() before it is sent."""
import os


class RiskManager:
    def __init__(self, settings):
        self.s = settings

    def kill_switch_on(self) -> bool:
        return os.path.exists(self.s.kill_switch_file)

    def check(self, *, side, qty, price, current_qty, total_assets,
              day_start_assets, orders_today, invested_value=0.0, budget=None, cash=None):
        """Return (ok, reason).
        total_assets: the whole account (used for the daily-loss rule).
        budget: money the program may use (defaults to total_assets); position cap and the
        no-margin rule are measured against it, with invested_value = what the program holds.
        cash: account cash; a buy must not cost more than this."""
        budget = budget or total_assets
        if self.kill_switch_on():
            return False, f"kill switch file '{self.s.kill_switch_file}' exists"
        if qty <= 0 or price <= 0:
            return False, "non-positive qty or price"
        if orders_today >= self.s.max_orders_per_day:
            return False, f"daily order limit {self.s.max_orders_per_day} reached"
        if day_start_assets and day_start_assets > 0:
            loss = 1 - total_assets / day_start_assets
            if loss >= self.s.max_daily_loss_pct and side == "BUY":
                return False, f"daily loss {loss:.2%} >= limit; only sells allowed"
        if side == "SELL" and qty > current_qty:
            return False, "sell qty exceeds position (no shorting)"
        if side == "BUY":
            new_value = (current_qty + qty) * price
            cap = budget * self.s.max_position_pct
            if new_value > cap * 1.01:  # 1% tolerance for price moves
                return False, f"position {new_value:.0f} would exceed cap {cap:.0f}"
            if invested_value + qty * price > budget * 1.01:
                return False, f"would exceed the program's money ({budget:,.0f})"
            if cash is not None and qty * price > cash:
                return False, f"not enough cash ({cash:,.0f}); no margin"
        return True, "ok"
