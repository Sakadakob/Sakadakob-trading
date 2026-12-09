"""Risk guard: every check must pass before an order (real or simulated)."""
from datetime import datetime, timezone

from binance import floor_to
from config import ALLOWED_PAIRS
from db import get_state, kill_switch_on, set_state


def today_utc():
    return datetime.now(timezone.utc).date()


def realized_today(conn, mode):
    row = conn.execute("SELECT COALESCE(sum(pnl_usdt),0) FROM positions WHERE mode=%s AND status='closed' "
                       "AND closed_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'",
                       (mode,)).fetchone()
    return float(row[0])


def trades_today(conn, mode):
    row = conn.execute("SELECT count(*) FROM positions WHERE mode=%s "
                       "AND opened_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'",
                       (mode,)).fetchone()
    return int(row[0])


def day_start_equity(conn, mode, current_equity):
    key = f"{mode}:equity_at_day_start:{today_utc()}"
    val = get_state(conn, key)
    if val is None:
        set_state(conn, key, current_equity)
        return current_equity
    return float(val)


def pre_check(conn, cfg, symbol, equity):
    """Checks that do not depend on size. Returns (ok, reason)."""
    mode = cfg.mode
    if kill_switch_on(conn):
        return False, "kill switch is on (/stop)"
    if symbol not in ALLOWED_PAIRS or symbol not in cfg.pairs:
        return False, f"{symbol} not whitelisted"
    if conn.execute("SELECT 1 FROM positions WHERE mode=%s AND symbol=%s AND status='open'",
                    (mode, symbol)).fetchone():
        return False, f"already holding an open {symbol} position"
    n = trades_today(conn, mode)
    if n >= cfg.max_trades_per_day:
        return False, f"max trades per day reached ({n}/{cfg.max_trades_per_day})"
    start = day_start_equity(conn, mode, equity)
    pnl = realized_today(conn, mode)
    if start > 0 and pnl <= -start * cfg.daily_loss_pct / 100:
        return False, f"daily loss limit hit ({pnl:.2f} USDT, limit {cfg.daily_loss_pct}% of {start:.2f})"
    return True, "ok"


def size(cfg, filters, entry, stop, equity, free_quote):
    """Quantity from risk-per-trade, capped by max position and free balance,
    rounded to exchange filters. Returns (qty or None, reason)."""
    per_unit = entry - stop
    if per_unit <= 0:
        return None, "stop is not below entry"
    qty = equity * cfg.risk_pct / 100 / per_unit
    qty = min(qty, equity * cfg.max_position_pct / 100 / entry, free_quote * 0.98 / entry)
    q = floor_to(qty, filters["step"])
    if q <= 0 or q < filters["min_qty"]:
        return None, f"size {qty:.8f} below exchange minimum quantity {filters['min_qty']}"
    if q * floor_to(entry, filters["tick"]) < filters["min_notional"]:
        return None, f"order value below exchange minimum {filters['min_notional']} USDT"
    return q, "ok"
