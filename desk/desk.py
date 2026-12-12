"""Orchestrator + trading desk.

Every minute (read-only toward Binance and the bots):
  - health of the spot agent, the spot breakout (inside the spot agent) and the futures breakout:
    container running, last loop log line, recent errors, Binance reachable
  - combined risk: spot + futures equity vs the floor, today's combined loss vs DAILY_LOSS_PCT, open exposure
  - per-coin conflicts (LONG on one bot, SHORT on another), positions without their stop order
  - turns what the bots did (signals, risk-guard and Claude decisions, entries, exits) into a message feed
  - writes the snapshot to desk_state (key 'snapshot') for the bots' pre-trade gate
  - Telegram alerts when something goes wrong or recovers

The web page (password protected) shows the cards, the feed, the risk bar, a chat with Claude
(read-only answers from the current snapshot) and Stop all / Resume all, which set the same
kill switch that Telegram /stop and /resume set. Nothing here places, cancels or closes orders.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
import requests

import dockerinfo
import gate_logic
from binance_ro import ReadOnly

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s desk %(message)s", stream=sys.stdout)
log = logging.getLogger("desk")

ENV = os.environ.get
DB_URL = ENV("DATABASE_URL")
PASSWORD = ENV("DESK_PASSWORD", "")
PORT = int(ENV("DESK_PORT", "8090"))
MODEL = ENV("DESK_MODEL", "claude-sonnet-5-5")
# combined daily loss limit: DESK_DAILY_LOSS_PCT if set, else the bots' own DAILY_LOSS_PCT
DAILY_LIMIT = float(ENV("DESK_DAILY_LOSS_PCT") or ENV("DAILY_LOSS_PCT") or 3)
SPOT_C = ENV("SPOT_CONTAINER", "agent-hyqhu3p54cp2tiqemsx9jrkn")
FUT_C = ENV("FUT_CONTAINER", "breakout-hyqhu3p54cp2tiqemsx9jrkn")
PAIRS = ["BTCUSDT", "ETHUSDT", "PAXGUSDT"]
BASE = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "PAXGUSDT": "PAXG"}
TG_TOKEN, TG_CHAT = ENV("TELEGRAM_BOT_TOKEN", ""), ENV("TELEGRAM_CHAT_ID", "")
ALERTS = ENV("DESK_ALERTS", "true").lower() == "true"
TICK = 60
SPOT_STALE_S = 300            # spot agent logs every minute
FUT_STALE_S = 4 * 3600 + 1800  # futures bot logs at each 4h candle (until it writes a heartbeat)
UNTRACKED_MIN_USDT = 5.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_messages (
  id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
  sender TEXT NOT NULL, recipient TEXT NOT NULL, text TEXT NOT NULL, reason TEXT, ref TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS desk_messages_at ON desk_messages (at);
CREATE TABLE IF NOT EXISTS desk_state (key TEXT PRIMARY KEY, value JSONB, at TIMESTAMPTZ NOT NULL DEFAULT now());
"""

SNAP = {"snapshot": None}
SNAP_LOCK = threading.Lock()
ASK_LOCK = threading.Lock()


def connect():
    return psycopg.connect(DB_URL, autocommit=True, connect_timeout=10)


def kv_get(conn, key):
    r = conn.execute("SELECT value FROM desk_state WHERE key=%s", (key,)).fetchone()
    return r[0] if r else None


def kv_set(conn, key, value):
    conn.execute("INSERT INTO desk_state (key, value, at) VALUES (%s,%s,now()) ON CONFLICT (key) DO UPDATE "
                 "SET value=EXCLUDED.value, at=now()", (key, json.dumps(value, default=str)))


def say(conn, sender, recipient, text, reason=None, ref=None, at=None):
    conn.execute("INSERT INTO desk_messages (at, sender, recipient, text, reason, ref) VALUES "
                 "(COALESCE(%s, now()),%s,%s,%s,%s,%s) ON CONFLICT (ref) DO NOTHING",
                 (at, sender, recipient, text, reason, ref))


def telegram(text):
    if not (ALERTS and TG_TOKEN and TG_CHAT):
        log.info("[telegram off] %s", text.replace("\n", " | "))
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT, "text": f"[Desk] {text}"[:4000]}, timeout=15)
    except requests.RequestException as e:
        log.warning("telegram send failed: %s", e.__class__.__name__)


def fmt(x, nd=2):
    return "n/a" if x is None else f"{x:,.{nd}f}"


# ------------------------------------------------------------------ collectors
class Collector:
    def __init__(self):
        self.bn = ReadOnly(ENV("BINANCE_API_KEY", ""), ENV("BINANCE_API_SECRET", ""),
                           ENV("BINANCE_FUTURES_API_KEY", ""), ENV("BINANCE_FUTURES_API_SECRET", ""))
        self.mode_cache = {}

    def container(self, name, stale_s, mode_markers):
        out = {"name": name, "running": False, "status": "missing", "heartbeat": None, "stale": True,
               "errors_1h": 0, "modes": {}, "lines": []}
        try:
            info = dockerinfo.inspect(name)
        except Exception as e:  # noqa: BLE001
            out["status"] = f"docker unreadable: {e.__class__.__name__}"
            return out
        if not info:
            return out
        out.update(running=info["running"], status=info["status"], started_at=info["started_at"],
                   restarts=info["restarts"])
        lines = dockerinfo.logs(name, since_s=max(stale_s, 3600) + 600, tail=3000)
        out["lines"] = lines
        times = [t for t in (dockerinfo.line_time(ln) for ln in lines) if t]
        if times:
            out["heartbeat"] = max(times).isoformat()
            out["stale"] = (datetime.now(timezone.utc) - max(times)).total_seconds() > stale_s
        hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        out["errors_1h"] = sum(1 for ln in lines if (" ERROR " in ln or "Traceback" in ln)
                               and (dockerinfo.line_time(ln) or hour_ago) >= hour_ago)
        key = (name, info["started_at"])
        if key not in self.mode_cache:  # read the start banner once per container start
            started = datetime.fromisoformat(info["started_at"][:19]).replace(tzinfo=timezone.utc)
            head = dockerinfo.logs(name, since_s=(datetime.now(timezone.utc) - started).total_seconds() + 5, tail=None)
            modes = {}
            for label, (needle, live_marker) in mode_markers.items():
                for ln in head[:400]:
                    if needle in ln:
                        modes[label] = "LIVE" if live_marker in ln else "PRACTICE"
                        break
            self.mode_cache = {k: v for k, v in self.mode_cache.items() if k[0] != name}
            self.mode_cache[key] = modes
        out["modes"] = self.mode_cache[key]
        return out

    def collect(self, conn):
        now = datetime.now(timezone.utc)
        snap = {"ts": time.time(), "at": now.isoformat(), "errors": []}
        spot_c = self.container(SPOT_C, SPOT_STALE_S, {
            "spot-agent": ("agent starting: mode=", "mode=live"),
            "spot-breakout": ("breakout strategy (spot", "[LIVE]")})
        fut_c = self.container(FUT_C, FUT_STALE_S, {
            "futures-breakout": ("breakout strategy starting: mode=", "mode=live")})
        reach = self.bn.reachable()
        snap["binance"] = reach

        # ---- exchange reads
        prices, bal, spot_orders, fut_acct, fut_pos, algo = {}, None, None, None, [], None
        for what, fn in (("prices", lambda: self.bn.prices(PAIRS)), ("spot_balances", self.bn.spot_balances),
                         ("spot_orders", self.bn.spot_open_orders), ("futures_account", self.bn.futures_account),
                         ("futures_positions", self.bn.futures_positions), ("algo", self.bn.futures_algo_orders)):
            try:
                val = fn()
            except Exception as e:  # noqa: BLE001
                snap["errors"].append(f"{what}: {str(e)[:120]}")
                continue
            if what == "prices":
                prices = val
            elif what == "spot_balances":
                bal = val
            elif what == "spot_orders":
                spot_orders = val
            elif what == "futures_account":
                fut_acct = val
            elif what == "futures_positions":
                fut_pos = val
            else:
                algo = val
        snap["prices"] = prices

        spot_eq = None
        if bal is not None and len(prices) == len(PAIRS):
            spot_eq = bal.get("USDT", 0.0) + sum(bal.get(BASE[s], 0.0) * prices[s] for s in PAIRS)
        fut_eq = (float(fut_acct["totalWalletBalance"]) + float(fut_acct["totalUnrealizedProfit"])) if fut_acct else None

        # ---- database
        kill = conn.execute("SELECT value FROM state WHERE key='kill_switch'").fetchone()
        snap["kill_switch"] = bool(kill and kill[0] == "on")
        start_row = conn.execute("SELECT value FROM state WHERE key='live:start_equity_combined'").fetchone()
        start_comb = float(start_row[0]) if start_row else None
        spot_rows = conn.execute(
            "SELECT id, symbol, strategy, qty, entry, stop, target, oco_list_id, opened_at, entry_cost FROM positions "
            "WHERE mode='live' AND status='open' ORDER BY opened_at").fetchall()
        fut_rows = conn.execute(
            "SELECT id, symbol, side, qty, notional, entry, stop, trail, stop_algo_id, opened_at FROM breakout_positions "
            "WHERE mode='live' AND status='open' ORDER BY opened_at").fetchall()
        day = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
        realized = {
            "spot-agent": float(conn.execute(f"SELECT COALESCE(sum(pnl_usdt),0) FROM positions WHERE mode='live' AND "
                                             f"status='closed' AND strategy<>'breakout' AND closed_at >= {day}").fetchone()[0]),
            "spot-breakout": float(conn.execute(f"SELECT COALESCE(sum(pnl_usdt),0) FROM positions WHERE mode='live' AND "
                                                f"status='closed' AND strategy='breakout' AND closed_at >= {day}").fetchone()[0]),
            "futures-breakout": float(conn.execute(f"SELECT COALESCE(sum(pnl),0) FROM breakout_positions WHERE "
                                                   f"mode='live' AND status='closed' AND closed_at >= {day}").fetchone()[0]),
        }
        trades_today = {
            "spot-agent": conn.execute(f"SELECT count(*) FROM positions WHERE mode='live' AND strategy<>'breakout' "
                                       f"AND opened_at >= {day}").fetchone()[0],
            "spot-breakout": conn.execute(f"SELECT count(*) FROM positions WHERE mode='live' AND strategy='breakout' "
                                          f"AND opened_at >= {day}").fetchone()[0],
            "futures-breakout": conn.execute(f"SELECT count(*) FROM breakout_positions WHERE mode='live' "
                                             f"AND opened_at >= {day}").fetchone()[0],
        }
        fut_halt = conn.execute("SELECT key, value FROM breakout_state WHERE key IN "
                                "('live:halt','live:pause_until','live:cooldown_until')").fetchall()
        hb = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM state WHERE key LIKE 'heartbeat:%'").fetchall()}

        # ---- positions, exposure, protection
        oco_ids = {o.get("orderListId") for o in (spot_orders or []) if o.get("orderListId", -1) != -1}
        algo_ids = {int(a.get("algoId")) for a in (algo or []) if a.get("algoId") is not None}
        positions, exposures, unprotected = [], [], []
        for pid, sym, strat, qty, entry, stop, target, oco, opened, cost in spot_rows:
            bot = "spot-breakout" if strat == "breakout" else "spot-agent"
            px = prices.get(sym)
            prot = None if spot_orders is None else (oco in oco_ids)
            positions.append({"bot": bot, "symbol": sym, "direction": "LONG", "qty": qty, "entry": entry,
                              "stop": stop, "target": target, "price": px, "opened_at": opened.isoformat(),
                              "upnl": (px - entry) * qty if px else None, "protected": prot})
            exposures.append({"bot": bot, "symbol": sym, "direction": "LONG", "notional": qty * (px or entry)})
            if prot is False:
                unprotected.append(f"{bot} {sym} (stop order {oco} not open on Binance)")
        for pid, sym, side, qty, notional, entry, stop, trail, algo_id, opened in fut_rows:
            px = prices.get(sym)
            d = 1 if side == "LONG" else -1
            prot = None if algo is None else (algo_id in algo_ids)
            positions.append({"bot": "futures-breakout", "symbol": sym, "direction": side, "qty": qty, "entry": entry,
                              "stop": stop, "trail": trail, "price": px, "opened_at": opened.isoformat(),
                              "upnl": d * (px - entry) * qty if px else None, "protected": prot})
            exposures.append({"bot": "futures-breakout", "symbol": sym, "direction": side,
                              "notional": qty * (px or entry)})
            if prot is False:
                unprotected.append(f"futures-breakout {sym} {side} (stop {algo_id} not open on Binance)")
        # holdings on Binance that no bot tracks still count for conflicts and exposure
        tracked_spot = {r[1] for r in spot_rows}
        if bal is not None:
            for s in PAIRS:
                v = bal.get(BASE[s], 0.0) * prices.get(s, 0.0)
                if s not in tracked_spot and v >= UNTRACKED_MIN_USDT:
                    exposures.append({"bot": "untracked-spot", "symbol": s, "direction": "LONG", "notional": v})
        tracked_fut = {r[1] for r in fut_rows}
        for p in fut_pos:
            amt = float(p["positionAmt"])
            if p["symbol"] not in tracked_fut:
                exposures.append({"bot": "untracked-futures", "symbol": p["symbol"],
                                  "direction": "LONG" if amt > 0 else "SHORT",
                                  "notional": abs(float(p.get("notional") or amt * float(p["markPrice"])))})
        snap["positions"] = positions
        snap["exposures"] = exposures
        snap["unprotected"] = unprotected
        snap["conflicts"] = [{"symbol": s, "long": lo, "short": sh} for s, lo, sh in gate_logic.conflicts(exposures)]

        # ---- combined risk
        equity = spot_eq + fut_eq if spot_eq is not None and fut_eq is not None else None
        today = str(now.date())
        day_start = kv_get(conn, f"day_start:{today}")
        if day_start is None and equity is not None:
            day_start = equity
            kv_set(conn, f"day_start:{today}", equity)
        risk = gate_logic.Risk(equity=equity, floor=start_comb * 0.9 if start_comb else None,
                               day_start=day_start, daily_limit_pct=DAILY_LIMIT,
                               exposure=sum(e["notional"] for e in exposures))
        snap["risk"] = {"equity": equity, "spot_equity": spot_eq, "futures_equity": fut_eq,
                        "start_equity": start_comb, "floor": risk.floor, "day_start": day_start,
                        "day_loss": risk.day_loss, "day_loss_pct": risk.day_loss_pct,
                        "daily_limit_pct": DAILY_LIMIT, "exposure": risk.exposure,
                        "floor_hit": risk.floor_hit, "floor_near": risk.floor_near,
                        "daily_hit": risk.daily_hit, "daily_near": risk.daily_near,
                        "realized_today": sum(realized.values())}

        # ---- agents (cards)
        def last_line(lines, needle):
            for ln in reversed(lines):
                if needle in ln:
                    return re.sub(r"^\S+ \S+ [A-Z]+ (agent |breakout-spot |breakout )?(live )?", "", ln).strip()[:220]
            return None

        def card(bot, c, mode, last_action, extra=None):
            pos = [p for p in positions if p["bot"] == bot]
            hb_db = hb.get(f"heartbeat:{bot}")
            health = "ok"
            stale = c["stale"]
            if hb_db:  # bots running the gate version write a heartbeat every loop
                try:
                    stale = (now - datetime.fromisoformat(hb_db)).total_seconds() > SPOT_STALE_S
                except ValueError:
                    pass
            if not c["running"]:
                health = "down"
            elif stale:
                health = "stale"
            elif c["errors_1h"]:
                health = "errors"
            d = {"bot": bot, "container": c["name"], "running": c["running"], "status": c["status"],
                 "mode": mode or "unknown", "health": health, "heartbeat": hb_db or c["heartbeat"],
                 "errors_1h": c["errors_1h"], "restarts": c.get("restarts"), "started_at": c.get("started_at"),
                 "positions": pos, "realized_today": realized.get(bot, 0.0), "trades_today": trades_today.get(bot, 0),
                 "upnl": sum(p["upnl"] or 0 for p in pos), "last_action": last_action}
            if extra:
                d.update(extra)
            return d

        last_cand = conn.execute("SELECT created_at, symbol, outcome, COALESCE(review_reason, guard_reason) FROM candidates "
                                 "WHERE mode='live' ORDER BY id DESC LIMIT 1").fetchone()
        spot_last = (f"{last_cand[0]:%m-%d %H:%M} {last_cand[1]} signal -> {last_cand[2]}" if last_cand
                     else last_line(spot_c["lines"], " agent live "))
        halt = {k: v for k, v in fut_halt if v}
        agents = [
            card("spot-agent", spot_c, spot_c["modes"].get("spot-agent"), spot_last,
                 {"watching": last_line(spot_c["lines"], " agent live ")}),
            card("spot-breakout", spot_c, spot_c["modes"].get("spot-breakout"),
                 last_line(spot_c["lines"], "breakout check") or "waiting for the next 4h candle"),
            card("futures-breakout", fut_c, fut_c["modes"].get("futures-breakout"),
                 last_line(fut_c["lines"], " -> ") or last_line(fut_c["lines"], "breakout"),
                 {"blocks": halt}),
        ]
        orch_issues = []
        for a in agents:
            if a["health"] != "ok":
                orch_issues.append(f"{a['bot']} {a['health']}")
        if not all(reach.values()):
            orch_issues.append("Binance unreachable: " + ", ".join(k for k, v in reach.items() if not v))
        if snap["conflicts"]:
            orch_issues.append("conflicts: " + ", ".join(c["symbol"] for c in snap["conflicts"]))
        if unprotected:
            orch_issues.append("unprotected: " + "; ".join(unprotected))
        if equity is None:
            orch_issues.append("combined equity unreadable")
        if risk.floor_hit or risk.daily_hit:
            orch_issues.append("risk limit hit")
        snap["agents"] = [{"bot": "orchestrator", "running": True, "mode": "read-only", "health":
                           "ok" if not orch_issues else "attention", "heartbeat": now.isoformat(),
                           "issues": orch_issues, "positions": [], "realized_today": sum(realized.values()),
                           "upnl": sum(p["upnl"] or 0 for p in positions),
                           "last_action": "checked bots, Binance and combined risk"}] + agents
        snap["_lines"] = {"spot": spot_c["lines"], "futures": fut_c["lines"]}
        return snap


# ------------------------------------------------------------------ feed from what the bots did
BOT_NAME = {"spot-agent": "Spot agent", "spot-breakout": "Spot breakout", "futures-breakout": "Futures breakout"}


def harvest(conn, snap):
    since = "now() - interval '3 days'"
    for (cid, at, sym, price, stop, target, qty, guard_ok, guard_reason, dec, conf, reason, outcome,
         rule) in conn.execute(
            f"SELECT id, created_at, symbol, price, stop, target, qty, guard_ok, guard_reason, review_decision, "
            f"review_confidence, review_reason, outcome, context->>'rule' FROM candidates WHERE mode='live' "
            f"AND created_at > {since} ORDER BY id").fetchall():
        say(conn, "Spot agent", "Risk guard", f"{sym} long signal ({rule or 'pullback'}): entry {price:g}, stop {stop:g}, "
            f"target {target:g}. OK to trade?", ref=f"c:{cid}:ask", at=at)
        if guard_ok is False:
            say(conn, "Risk guard", "Spot agent", f"{sym}: blocked", reason=guard_reason, ref=f"c:{cid}:guard", at=at)
        elif guard_ok:
            say(conn, "Risk guard", "Spot agent", f"{sym}: within limits, size {qty:g}", ref=f"c:{cid}:guard", at=at)
        if dec:
            say(conn, "Spot agent", "Claude reviewer", f"Please review {sym} long at {price:g} (stop {stop:g})",
                ref=f"c:{cid}:rq", at=at)
            say(conn, "Claude reviewer", "Spot agent", f"{sym}: {dec.upper()}" + (f" ({conf})" if conf else ""),
                reason=reason, ref=f"c:{cid}:rv", at=at)
        if outcome in ("entered", "error"):
            say(conn, "Spot agent", "Binance", f"BUY {qty:g} {sym} at market, stop/target OCO"
                if outcome == "entered" else f"{sym} entry FAILED", ref=f"c:{cid}:ex", at=at)
    for pid, sym, strat, qty, entry, stop, opened, status, closed, exit_px, why, pnl in conn.execute(
            f"SELECT id, symbol, strategy, qty, entry, stop, opened_at, status, closed_at, exit_price, exit_reason, pnl_usdt "
            f"FROM positions WHERE mode='live' AND (opened_at > {since} OR closed_at > {since})").fetchall():
        who = "Spot breakout" if strat == "breakout" else "Spot agent"
        if strat == "breakout":
            say(conn, who, "Binance", f"BUY {qty:g} {sym} @ {entry:g}, stop {stop:g}", ref=f"p:{pid}:open", at=opened)
        if status == "closed":
            say(conn, who, "Desk", f"{sym} closed @ {exit_px or 0:g}, P&L {pnl or 0:+.2f} USDT", reason=why,
                ref=f"p:{pid}:close", at=closed)
    for eid, at, kind, d in conn.execute(
            f"SELECT id, at, kind, detail FROM breakout_events WHERE at > {since} AND detail->>'mode'='live' "
            f"ORDER BY id").fetchall():
        sym, side = d.get("symbol", ""), d.get("side", "")
        text = {"open": f"OPEN {side} {sym} @ {d.get('entry')}, stop {d.get('stop')}",
                "close": f"CLOSE {side} {sym} @ {d.get('exit')}, P&L {float(d.get('pnl') or 0):+.2f} USDT",
                "skip": f"{side} {sym} signal skipped", "halt": "new entries OFF"}.get(kind, kind)
        say(conn, "Futures breakout", "Binance" if kind in ("open", "close") else "Desk", text,
            reason=d.get("reason"), ref=f"be:{eid}", at=at)
    for eid, at, kind, d in conn.execute(
            f"SELECT id, at, kind, detail FROM events WHERE at > {since} AND kind <> 'dry_entry' ORDER BY id").fetchall():
        if kind == "kill_switch":
            via = d.get("via", "?")
            sender = {"telegram": "Sakada (Telegram)", "desk": "Sakada (desk)", "watchdog": "Spot watchdog"}.get(via, via)
            say(conn, sender, "All bots", "STOP new entries" if d.get("value") == "on" else "RESUME new entries",
                reason=d.get("reason"), ref=f"ev:{eid}", at=at)
        else:
            sender = "Spot breakout" if kind.startswith("breakout") else "Spot agent"
            say(conn, sender, "Desk", f"{kind.replace('_', ' ')} {d.get('symbol', '')}".strip(),
                reason=(d.get("error") or "")[:300], ref=f"ev:{eid}", at=at)
    for ln in snap["_lines"]["spot"]:
        if "breakout check" in ln and (t := dockerinfo.line_time(ln)):
            body = ln.split("breakout-spot ", 1)[-1]
            say(conn, "Spot breakout", "Desk", body.split(" breakout check ")[0].replace("live ", "") + " 4h candle: "
                + body.split(" breakout check ", 1)[-1], ref="log:" + hashlib.sha1(ln.encode()).hexdigest()[:20], at=t)
    for ln in snap["_lines"]["futures"]:
        if " UP40=" in ln and (t := dockerinfo.line_time(ln)):
            body = ln.split(" breakout ", 1)[-1].replace("live ", "", 1)
            say(conn, "Futures breakout", "Desk", "4h candle " + body,
                ref="log:" + hashlib.sha1(ln.encode()).hexdigest()[:20], at=t)


# ------------------------------------------------------------------ alerts (on change only)
def alerts(conn, snap):
    active = {}
    for a in snap["agents"][1:]:
        if a["health"] in ("down", "stale"):
            active[f"health:{a['bot']}"] = f"{BOT_NAME[a['bot']]} is {a['health'].upper()} ({a['status']}, last log {a['heartbeat']})"
        if a["mode"] == "PRACTICE":
            active[f"mode:{a['bot']}"] = f"{BOT_NAME[a['bot']]} is running as PRACTICE, not LIVE"
    for k, v in snap["binance"].items():
        if not v:
            active[f"binance:{k}"] = f"Binance {k} API not reachable"
    r = snap["risk"]
    if r["equity"] is None:
        active["equity"] = "combined spot+futures equity cannot be read"
    if r["floor_hit"]:
        active["floor"] = f"combined equity {fmt(r['equity'])} is AT/BELOW the floor {fmt(r['floor'])} USDT"
    elif r["floor_near"]:
        active["floor"] = f"combined equity {fmt(r['equity'])} is near the floor {fmt(r['floor'])} USDT"
    if r["daily_hit"]:
        active["daily"] = f"combined daily loss {fmt(r['day_loss_pct'])}% hit the {r['daily_limit_pct']:g}% limit"
    elif r["daily_near"]:
        active["daily"] = f"combined daily loss {fmt(r['day_loss_pct'])}% is near the {r['daily_limit_pct']:g}% limit"
    for c in snap["conflicts"]:
        active[f"conflict:{c['symbol']}"] = (f"CONFLICT on {c['symbol']}: LONG by {', '.join(c['long'])} vs SHORT by "
                                            f"{', '.join(c['short'])}")
    for u in snap["unprotected"]:
        active[f"unprot:{u.split(' (')[0]}"] = f"position without its stop order on Binance: {u}"
    before = kv_get(conn, "alerts_active") or {}
    for k, text in active.items():
        if before.get(k) != text and k not in before:
            telegram(f"ALERT: {text}")
            say(conn, "Orchestrator", "Sakada", f"ALERT: {text}", ref=f"alert:{k}:{int(time.time())}")
    for k, text in before.items():
        if k not in active:
            telegram(f"OK again: {text}")
            say(conn, "Orchestrator", "Sakada", f"Resolved: {text}", ref=f"ok:{k}:{int(time.time())}")
    kv_set(conn, "alerts_active", active)


def daily_summary(conn, snap):
    now = datetime.now(timezone.utc)
    today = str(now.date())
    if now.hour < 1 or kv_get(conn, "summary_day") == today:
        return
    kv_set(conn, "summary_day", today)
    yday = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
    spot = conn.execute(f"SELECT count(*), COALESCE(sum(pnl_usdt),0) FROM positions WHERE mode='live' AND status='closed' "
                        f"AND closed_at >= {yday} - interval '1 day' AND closed_at < {yday}").fetchone()
    fut = conn.execute(f"SELECT count(*), COALESCE(sum(pnl),0) FROM breakout_positions WHERE mode='live' AND "
                       f"status='closed' AND closed_at >= {yday} - interval '1 day' AND closed_at < {yday}").fetchone()
    r = snap["risk"]
    lines = [f"Combined daily summary (yesterday, UTC)",
             f"Spot (agent + breakout): {spot[0]} closed, {float(spot[1]):+.2f} USDT",
             f"Futures breakout: {fut[0]} closed, {float(fut[1]):+.2f} USDT",
             f"Equity now {fmt(r['equity'])} USDT (spot {fmt(r['spot_equity'])}, futures {fmt(r['futures_equity'])}), "
             f"floor {fmt(r['floor'])}",
             f"Open: {len(snap['positions'])} positions, exposure {fmt(r['exposure'])} USDT"]
    telegram("\n".join(lines))
    say(conn, "Orchestrator", "Sakada", lines[0], reason="; ".join(lines[1:]), ref=f"summary:{today}")


def loop():
    col = Collector()
    conn = None
    while True:
        t0 = time.time()
        try:
            if conn is None or conn.closed:
                conn = connect()
                conn.execute(SCHEMA)
            snap = col.collect(conn)
            harvest(conn, snap)
            pub = {k: v for k, v in snap.items() if k != "_lines"}
            gate = {k: pub[k] for k in ("ts", "at", "kill_switch", "risk", "exposures", "conflicts")}
            kv_set(conn, "snapshot", gate)  # what the bots' pre-trade gate reads
            with SNAP_LOCK:
                SNAP["snapshot"] = pub
            alerts(conn, pub)
            daily_summary(conn, pub)
        except Exception:  # noqa: BLE001
            log.exception("orchestrator cycle failed")
            try:
                conn and conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = None
        time.sleep(max(5, TICK - (time.time() - t0)))


# ------------------------------------------------------------------ chat (Claude, read-only)
ASK_SYSTEM = """You are the orchestrator of Sakada's trading desk: three live Binance bots (spot agent on 15m candles
with a Claude reviewer, spot breakout long-only 4h, futures breakout long+short 4h at 2x isolated) plus you, who
watch health and combined risk. Answer Sakada's question using ONLY the JSON state and recent messages given.
You are read-only: you cannot place, close or change trades, limits or settings, and must not claim to. If the data
does not answer the question, say so. Be short and plain, suitable for a phone. Plain text only: no markdown, no asterisks, no headings. Amounts are USDT. Times are UTC."""


def ask_claude(question):
    import anthropic
    key = ENV("ANTHROPIC_API_KEY", "")
    if not key:
        return "Claude is not configured (no ANTHROPIC_API_KEY)."
    with SNAP_LOCK:
        snap = SNAP["snapshot"]
    with connect() as conn:
        msgs = conn.execute("SELECT at, sender, recipient, text, reason FROM desk_messages ORDER BY id DESC LIMIT 60").fetchall()
    feed = [f"{m[0]:%m-%d %H:%M} {m[1]} -> {m[2]}: {m[3]}" + (f" ({m[4]})" if m[4] else "") for m in reversed(msgs)]
    client = anthropic.Anthropic(api_key=key, max_retries=2, timeout=90)
    try:
        resp = client.messages.create(
            model=MODEL, max_tokens=1500, system=ASK_SYSTEM,
            messages=[{"role": "user", "content": "STATE:\n" + json.dumps(snap, default=str)[:60000]
                       + "\n\nRECENT MESSAGES:\n" + "\n".join(feed) + "\n\nQUESTION: " + question}])
    except anthropic.APIError as e:
        return f"Claude could not answer right now ({e.__class__.__name__})."
    return next((b.text for b in resp.content if b.type == "text"), "(no answer)")


# ------------------------------------------------------------------ web
PAGE = (Path(__file__).parent / "index.html").read_bytes()


def set_kill(on, who="desk"):
    with connect() as conn:
        conn.execute("INSERT INTO state (key, value) VALUES ('kill_switch', %s) ON CONFLICT (key) DO UPDATE "
                     "SET value=EXCLUDED.value", ("on" if on else "off",))
        conn.execute("INSERT INTO events (kind, detail) VALUES ('kill_switch', %s)",
                     (json.dumps({"value": "on" if on else "off", "via": who}),))
    telegram("STOP ALL from the desk: no new entries on all three bots. Open positions keep their stop-loss orders."
             if on else "RESUME ALL from the desk: new entries allowed again (all risk limits still apply).")


TOKEN_DAYS = 7


def make_token():
    exp = str(int(time.time()) + TOKEN_DAYS * 86400)
    return exp + "." + hmac.new(PASSWORD.encode(), b"desk-token:" + exp.encode(), hashlib.sha256).hexdigest()


def check_token(tok):
    exp, _, sig = (tok or "").partition(".")
    if not exp.isdigit() or int(exp) < time.time() or not PASSWORD:
        return False
    good = hmac.new(PASSWORD.encode(), b"desk-token:" + exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good)


class Handler(BaseHTTPRequestHandler):
    server_version = "desk"

    def log_message(self, fmt_, *args):
        log.info("http %s %s", self.address_string(), fmt_ % args)

    def _auth(self):
        """API calls carry X-Desk-Token (from POST /api/login). A header, not a cookie, so it also works in
        embedded browsers/webviews, and a cross-site page cannot trigger Stop/Resume."""
        if check_token(self.headers.get("X-Desk-Token", "")):
            return True
        self._send(401, {"error": "login required"})
        return False

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            with SNAP_LOCK:
                s = SNAP["snapshot"]
            return self._send(200 if s and time.time() - s["ts"] < 300 else 503, {"ok": bool(s)})
        if self.path in ("/", "/index.html") or self.path.startswith("/?"):
            return self._send(200, PAGE, "text/html; charset=utf-8")  # static shell, no data in it
        if not self._auth():
            return
        if self.path == "/api/state":
            with SNAP_LOCK:
                return self._send(200, SNAP["snapshot"] or {})
        if self.path.startswith("/api/messages"):
            after = 0
            if "after=" in self.path:
                try:
                    after = int(self.path.split("after=")[1].split("&")[0])
                except ValueError:
                    pass
            with connect() as conn:
                if after:
                    rows = conn.execute("SELECT id, at, sender, recipient, text, reason FROM desk_messages "
                                        "WHERE id > %s ORDER BY id LIMIT 300", (after,)).fetchall()
                else:
                    rows = list(reversed(conn.execute(
                        "SELECT id, at, sender, recipient, text, reason FROM desk_messages "
                        "ORDER BY at DESC, id DESC LIMIT 200").fetchall()))
            return self._send(200, [dict(zip(("id", "at", "from", "to", "text", "reason"), r)) for r in rows])
        self._send(404, {"error": "not found"})

    def do_POST(self):
        n = min(int(self.headers.get("Content-Length") or 0), 8000)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        if self.path == "/api/login":
            pw = str(body.get("password", ""))
            if PASSWORD and hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                log.info("login ok from %s", self.address_string())
                return self._send(200, {"token": make_token()})
            time.sleep(1.5)
            log.warning("login FAILED from %s", self.address_string())
            return self._send(401, {"error": "wrong password"})
        if not self._auth():
            return
        if self.path == "/api/ask":
            q = str(body.get("q", "")).strip()[:1000]
            if not q:
                return self._send(400, {"error": "empty question"})
            if not ASK_LOCK.acquire(timeout=1):
                return self._send(429, {"error": "busy, try again in a moment"})
            try:
                with connect() as conn:
                    say(conn, "Sakada", "Orchestrator", q)
                ans = ask_claude(q)
                with connect() as conn:
                    say(conn, "Orchestrator", "Sakada", ans, reason=f"answered by Claude ({MODEL}), read-only")
            finally:
                ASK_LOCK.release()
            return self._send(200, {"answer": ans})
        if self.path in ("/api/stop", "/api/resume"):
            on = self.path == "/api/stop"
            set_kill(on)
            return self._send(200, {"kill_switch": "on" if on else "off"})
        self._send(404, {"error": "not found"})


def main():
    if len(PASSWORD) < 16:
        sys.exit("DESK_PASSWORD must be set (16+ characters)")
    with connect() as conn:
        conn.execute(SCHEMA)
    threading.Thread(target=loop, name="orchestrator", daemon=True).start()
    log.info("trading desk on :%s (model %s, alerts %s)", PORT, MODEL, ALERTS)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
