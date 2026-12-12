"""Pre-trade gate: every bot asks the orchestrator before opening a NEW entry.
Exits and stop-losses never call this. The orchestrator (trading desk) writes its latest view to
desk_state.snapshot every minute; the decision rules live in gate_logic.py (shared with the desk).
Fail-closed: no snapshot, a stale one, or any error here means no new entry, plus a Telegram alert."""
import json
import logging
import time

import gate_logic

log = logging.getLogger("gate")
DDL = """CREATE TABLE IF NOT EXISTS desk_messages (
  id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
  sender TEXT NOT NULL, recipient TEXT NOT NULL, text TEXT NOT NULL, reason TEXT, ref TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS desk_state (key TEXT PRIMARY KEY, value JSONB, at TIMESTAMPTZ NOT NULL DEFAULT now());"""
NAMES = {"spot-agent": "Spot agent", "spot-breakout": "Spot breakout", "futures-breakout": "Futures breakout"}
ALERT_EVERY_S = 1800
_last_alert = {}


def _say(conn, sender, recipient, text, reason=None):
    try:
        conn.execute("INSERT INTO desk_messages (sender, recipient, text, reason) VALUES (%s,%s,%s,%s)",
                     (sender, recipient, text, reason))
    except Exception as e:  # noqa: BLE001 - logging must never turn a block into an approve
        log.warning("could not log gate message: %s", e)


def request(conn, bot, symbol, direction, alert=None, now=None):
    """Returns (approved: bool, reason). alert(text) is called (rate-limited) when the gate is fail-closed."""
    now = now or time.time()
    who = NAMES.get(bot, bot)
    try:
        conn.execute(DDL)
        row = conn.execute("SELECT value FROM desk_state WHERE key='snapshot'").fetchone()
        snap = row[0] if row else None
        if isinstance(snap, str):
            snap = json.loads(snap)
        decision, reason = gate_logic.decide({"bot": bot, "symbol": symbol, "direction": direction}, snap, now)
    except Exception as e:  # noqa: BLE001
        decision, reason = "block", f"gate error ({e.__class__.__name__}) - no new entries (fail-closed)"
    _say(conn, who, "Orchestrator", f"Request: open {direction} {symbol}?")
    _say(conn, "Orchestrator", who, f"{decision.upper()} {direction} {symbol}", reason)
    log.info("gate %s %s %s -> %s (%s)", bot, direction, symbol, decision, reason)
    if decision != "approve" and alert and "fail-closed" in reason:
        if now - _last_alert.get(bot, 0) > ALERT_EVERY_S:
            _last_alert[bot] = now
            alert(f"GATE: {who} wanted {direction} {symbol} but the orchestrator is not answering: {reason}")
    return decision == "approve", reason


def heartbeat(conn, bot):
    try:
        conn.execute("INSERT INTO state (key, value) VALUES (%s, now()::text) ON CONFLICT (key) DO UPDATE "
                     "SET value=EXCLUDED.value", (f"heartbeat:{bot}",))
    except Exception as e:  # noqa: BLE001
        log.warning("heartbeat write failed: %s", e)


def desk_status(conn):
    """Short combined view for Telegram /status, from the orchestrator snapshot."""
    try:
        row = conn.execute("SELECT value, at FROM desk_state WHERE key='snapshot'").fetchone()
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return "Orchestrator: no data (desk not running?)"
    s, at = row
    r = s.get("risk") or {}
    eq = r.get("equity")
    lines = [f"Orchestrator ({at:%H:%M} UTC): equity {eq:.2f} USDT, floor {r.get('floor') or 0:.2f}" if eq is not None
             else "Orchestrator: combined equity unreadable",
             f"Combined loss today {r.get('day_loss_pct') or 0:.2f}% (limit {r.get('daily_limit_pct')}%), "
             f"exposure {r.get('exposure') or 0:.2f} USDT"]
    by = {}
    for e in s.get("exposures") or []:
        by.setdefault(e["bot"], []).append(f"{e['direction']} {e['symbol']}")
    for bot in ("spot-agent", "spot-breakout", "futures-breakout"):
        lines.append(f"{NAMES[bot]}: {', '.join(by.get(bot, [])) or 'no positions'}")
    if s.get("conflicts"):
        lines.append("CONFLICTS: " + ", ".join(c["symbol"] for c in s["conflicts"]))
    return "\n".join(lines)
