"""Text for /status and the daily report."""
import db
import risk


def _mode_line(cfg):
    return "LIVE (real orders)" if cfg.live else "DRY-RUN (no real orders)"


def status(conn, cfg):
    mode = cfg.mode
    lines = [f"Mode: {_mode_line(cfg)}",
             f"Kill switch: {'ON' if db.kill_switch_on(conn) else 'off'}",
             f"Pairs: {', '.join(cfg.pairs)}",
             f"Limits ({cfg.limits_source}): risk {cfg.risk_pct}%/trade, max position {cfg.max_position_pct}%, "
             f"daily loss {cfg.daily_loss_pct}%, max {cfg.max_trades_per_day} trades/day",
             f"Today: {risk.trades_today(conn, mode)} trades, realized {risk.realized_today(conn, mode):+.2f} USDT"]
    rows = conn.execute("SELECT symbol, qty, entry, stop, target, opened_at FROM positions "
                        "WHERE mode=%s AND status='open' ORDER BY opened_at", (mode,)).fetchall()
    if rows:
        lines.append("Open positions:")
        for s, q, e, st, t, at in rows:
            lines.append(f"  {s} qty {q:g} @ {e:g}  stop {st:g}  target {t:g}  (since {at:%m-%d %H:%M} UTC)")
    else:
        lines.append("Open positions: none")
    snap = conn.execute("SELECT DISTINCT ON (symbol) symbol, close, rsi14, signal FROM snapshots "
                        "ORDER BY symbol, ts DESC").fetchall()
    for s, c, r, sig in snap:
        lines.append(f"  {s}: {c:g}  RSI {r or 0:.0f}  {sig}")
    return "\n".join(lines)


def daily(conn, cfg):
    mode = cfg.mode
    closed = conn.execute("SELECT count(*), COALESCE(sum(pnl_usdt),0), count(*) FILTER (WHERE pnl_usdt>0) "
                          "FROM positions WHERE mode=%s AND status='closed' AND closed_at > now() - interval '24 hours'",
                          (mode,)).fetchone()
    cands = conn.execute("SELECT count(*), count(*) FILTER (WHERE review_decision='approve'), "
                         "count(*) FILTER (WHERE review_decision='reject'), count(*) FILTER (WHERE guard_ok=false) "
                         "FROM candidates WHERE mode=%s AND created_at > now() - interval '24 hours'",
                         (mode,)).fetchone()
    opened = conn.execute("SELECT count(*) FROM positions WHERE mode=%s AND opened_at > now() - interval '24 hours'",
                          (mode,)).fetchone()[0]
    reg = conn.execute("SELECT round(score::numeric,1)::text || ' ' || COALESCE(report->'composite'->>'zone','') "
                       "FROM regime ORDER BY run_at DESC LIMIT 1").fetchone()
    lines = [f"Daily report - {_mode_line(cfg)}",
             f"Last 24h: {cands[0]} signals, {cands[3]} blocked by risk guard, {cands[1]} approved / "
             f"{cands[2]} rejected by Claude, {opened} entries",
             f"Closed: {closed[0]} trades ({closed[2]} winners), P&L {float(closed[1]):+.2f} USDT",
             f"Crypto regime score: {reg[0] if reg else 'n/a'}"]
    lines.append(status(conn, cfg).split("\n", 1)[1])
    return "\n".join(lines)
