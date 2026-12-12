"""Futures breakout strategy (long + short, Binance USDT-M perpetuals, isolated 2x).

BREAKOUT_FUTURES_LIVE=false (default): PRACTICE. Pretend trades on live Binance prices, recorded in
  breakout_positions (mode 'practice'). No key is read and nothing is sent to Binance.
BREAKOUT_FUTURES_LIVE=true: REAL orders, only if ALL start checks pass on BINANCE_FUTURES_API_KEY:
  futures enabled, withdrawals off, transfers off, IP-restricted, one-way position mode, isolated 2x set
  on every pair, enough USDT. If any check fails it tells the owner and keeps running as practice.
Live safety:
  - every entry gets a STOP_MARKET closePosition stop on Binance (Algo Order API); if the stop cannot be
    placed the position is closed at once and new entries are switched off
  - 25 USDT notional per trade (regime-scaled for longs), max 100 USDT open, 1 position per pair
  - 5 USDT realized daily loss -> no new entries that UTC day; 3 losses in a row -> 12h cooldown
  - drawdown from peak 10% -> pause 7 days; 20% -> no new entries until the owner restarts
  - watchdog every 5 min: any position > 27.5 USDT, leverage > 2x, a pair not on the list, total > 102 USDT,
    or a position without its stop -> new entries OFF (+ re-place a missing stop or close the position)
  - the Telegram /stop kill switch of the spot agent also stops new entries here
  - only these endpoints can be called; withdrawals and transfers are blocked in code
"""
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from urllib.parse import urlencode

import psycopg
import requests

import breakout_rules as br
import gate

for _k in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "ANTHROPIC_API_KEY", "LIVE_TRADING"):
    os.environ.pop(_k, None)  # the spot key is never used here; Coolify passes every variable to every container

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s breakout %(message)s", stream=sys.stdout)
log = logging.getLogger("breakout")

PAIRS = [p.strip().upper() for p in os.environ.get("BREAKOUT_PAIRS", "BTCUSDT,ETHUSDT,PAXGUSDT").split(",") if p.strip()]
ALLOWED = {"BTCUSDT", "ETHUSDT", "PAXGUSDT"}
PRACTICE_START = float(os.environ.get("BREAKOUT_PRACTICE_START_USDT", "500"))
NOTIONAL = 25.0
MAX_TOTAL = 100.0
LEVERAGE = 2
DAILY_LOSS = 5.0
FEE = 0.0005
SLIP = 0.0005
POLL = 60
WATCH_EVERY = 300
FAPI = os.environ.get("BREAKOUT_FAPI_BASE", "https://fapi.binance.com")   # override only for tests
SAPI = os.environ.get("BREAKOUT_SAPI_BASE", "https://api.binance.com")    # override only for tests
SERVER_IP = "149.118.130.178"

SCHEMA = """
CREATE TABLE IF NOT EXISTS breakout_positions (
  id BIGSERIAL PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'practice',
  symbol TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(), signal_candle TIMESTAMPTZ,
  qty DOUBLE PRECISION, notional DOUBLE PRECISION, entry DOUBLE PRECISION,
  stop DOUBLE PRECISION, trail DOUBLE PRECISION, regime TEXT, stop_algo_id BIGINT,
  fees DOUBLE PRECISION DEFAULT 0, funding DOUBLE PRECISION DEFAULT 0, funding_checked_ms BIGINT,
  closed_at TIMESTAMPTZ, exit_price DOUBLE PRECISION, exit_reason TEXT, pnl DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS breakout_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS breakout_events (id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
  kind TEXT NOT NULL, detail JSONB);
"""


def floor_to(x, step):
    step = Decimal(str(step))
    return (Decimal(str(x)) / step).to_integral_value(rounding=ROUND_DOWN) * step


# ---------------------------------------------------------------- Binance futures client (allow-list)
ALLOWED_CALLS = {
    ("GET", "/sapi/v1/account/apiRestrictions"), ("GET", "/fapi/v1/positionSide/dual"),
    ("POST", "/fapi/v1/marginType"), ("POST", "/fapi/v1/leverage"), ("GET", "/fapi/v2/balance"),
    ("GET", "/fapi/v2/positionRisk"), ("GET", "/fapi/v2/account"),
    ("POST", "/fapi/v1/order"), ("POST", "/fapi/v1/algoOrder"), ("GET", "/fapi/v1/algoOrder"),
    ("DELETE", "/fapi/v1/algoOrder"), ("DELETE", "/fapi/v1/algoOpenOrders"),
    ("GET", "/fapi/v1/userTrades"), ("GET", "/fapi/v1/income"),
}


class BinanceError(RuntimeError):
    def __init__(self, status, code, msg):
        super().__init__(f"{status} code={code} {msg}")
        self.code = code


class Futures:
    def __init__(self, key, secret):
        self.key, self.secret = key, secret.encode()

    def call(self, method, path, **params):
        if (method, path) not in ALLOWED_CALLS:
            raise PermissionError(f"blocked endpoint {method} {path}")
        base = SAPI if path.startswith("/sapi/") else FAPI
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 5000
        q = urlencode({k: v for k, v in params.items() if v is not None})
        sig = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        r = requests.request(method, f"{base}{path}?{q}&signature={sig}", headers={"X-MBX-APIKEY": self.key},
                             timeout=20)
        if r.status_code >= 400:
            try:
                j = r.json()
            except ValueError:
                j = {}
            raise BinanceError(r.status_code, j.get("code"), j.get("msg") or r.text[:200])
        return r.json()


def exchange_filters():
    r = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=20)
    r.raise_for_status()
    out = {}
    for s in r.json()["symbols"]:
        if s["symbol"] in PAIRS:
            f = {x["filterType"]: x for x in s["filters"]}
            out[s["symbol"]] = {"step": f["MARKET_LOT_SIZE"]["stepSize"], "min_qty": float(f["MARKET_LOT_SIZE"]["minQty"]),
                                "tick": f["PRICE_FILTER"]["tickSize"],
                                "min_notional": float(f.get("MIN_NOTIONAL", {}).get("notional", 5)),
                                "status": s["status"]}
    return out


class Telegram:
    def __init__(self):
        tok, self.chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        self.base = f"https://api.telegram.org/bot{tok}" if tok and self.chat else None
        self.label = "[PRACTICE] breakout"

    def send(self, text):
        text = f"{self.label}: {text}"
        log.info("telegram: %s", text.replace("\n", " | "))
        if not self.base:
            return
        for _ in range(3):
            try:
                requests.post(f"{self.base}/sendMessage", json={"chat_id": self.chat, "text": text[:4000]}, timeout=15)
                return
            except requests.RequestException as e:
                log.warning("telegram send failed: %s", e.__class__.__name__)
                time.sleep(3)


# ---------------------------------------------------------------- runner
class Breakout:
    def __init__(self):
        self.conn = self.connect()
        self.conn.execute(SCHEMA)
        self.migrate_practice_rows()
        self.tg = Telegram()
        self.fx = None
        self.filters = {}
        self.mode = "practice"
        if os.environ.get("BREAKOUT_FUTURES_LIVE", "false").strip().lower() == "true":
            problems = self.live_checks()
            if problems:
                msg = "LIVE futures refused, still PRACTICE: " + "; ".join(problems)
                log.error(msg)
                self.tg.send(msg)
                self.fx = None
            else:
                self.mode = "live"
                self.tg.label = "[LIVE] breakout"

    @staticmethod
    def connect():
        for _ in range(30):
            try:
                return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
            except psycopg.OperationalError:
                time.sleep(2)
        sys.exit("database not reachable")

    def migrate_practice_rows(self):
        """Carry over pretend trades from the first practice version (tables paper_*), once."""
        exists = self.conn.execute("SELECT to_regclass('paper_positions')").fetchone()[0]
        if exists and self.st("migrated_paper") != "1":
            self.conn.execute("INSERT INTO breakout_positions (mode, symbol, side, status, opened_at, signal_candle, qty, "
                              "notional, entry, stop, trail, regime, fees, funding, funding_checked_ms, closed_at, "
                              "exit_price, exit_reason, pnl) SELECT 'practice', symbol, side, status, opened_at, "
                              "signal_candle, qty, notional, entry, stop, trail, regime, fees, funding, "
                              "funding_checked_ms, closed_at, exit_price, exit_reason, pnl FROM paper_positions")
            for k, v in self.conn.execute("SELECT key, value FROM paper_state").fetchall():
                self.set_st(k if k.startswith("candle:") else f"practice:{k}", v)
            self.set_st("migrated_paper", "1")

    # ---- state helpers (keys prefixed by mode where it matters)
    def st(self, key, default=None):
        row = self.conn.execute("SELECT value FROM breakout_state WHERE key=%s", (key,)).fetchone()
        return row[0] if row else default

    def set_st(self, key, value):
        self.conn.execute("INSERT INTO breakout_state (key,value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE "
                          "SET value=EXCLUDED.value", (key, str(value)))

    def mst(self, key, default=None):
        return self.st(f"{self.mode}:{key}", default)

    def set_mst(self, key, value):
        self.set_st(f"{self.mode}:{key}", value)

    def event(self, kind, **detail):
        self.conn.execute("INSERT INTO breakout_events (kind, detail) VALUES (%s,%s)",
                          (kind, json.dumps({"mode": self.mode, **detail}, default=str)))

    # ---- live start checks
    def live_checks(self):
        key = os.environ.get("BINANCE_FUTURES_API_KEY", "").strip()
        secret = os.environ.get("BINANCE_FUTURES_API_SECRET", "").strip()
        if not key or not secret:
            return ["BINANCE_FUTURES_API_KEY / BINANCE_FUTURES_API_SECRET are not set"]
        fx = Futures(key, secret)
        problems = []
        try:
            r = fx.call("GET", "/sapi/v1/account/apiRestrictions")
        except Exception as e:  # noqa: BLE001
            return [f"could not read the key's permissions ({e}). Is the key restricted to {SERVER_IP}?"]
        if r.get("enableWithdrawals"):
            problems.append("withdrawals are enabled on the key - turn them off")
        if not r.get("ipRestrict"):
            problems.append(f"the key is not IP-restricted - restrict it to {SERVER_IP}")
        if not r.get("enableFutures"):
            problems.append("futures trading is not enabled on the key")
        for flag in ("enableInternalTransfer", "permitsUniversalTransfer"):
            if r.get(flag):
                problems.append(f"{flag} is on - turn it off")
        if problems:
            return problems
        try:
            if fx.call("GET", "/fapi/v1/positionSide/dual").get("dualSidePosition"):
                return ["the futures account is in Hedge mode - switch it to One-way mode in Binance futures settings"]
            self.filters = exchange_filters()
            for sym in PAIRS:
                if self.filters.get(sym, {}).get("status") != "TRADING":
                    return [f"{sym} perpetual is not trading"]
                try:
                    fx.call("POST", "/fapi/v1/marginType", symbol=sym, marginType="ISOLATED")
                except BinanceError as e:
                    if e.code != -4046:  # -4046 = already isolated
                        return [f"could not set {sym} to isolated margin ({e})"]
                lev = fx.call("POST", "/fapi/v1/leverage", symbol=sym, leverage=LEVERAGE)
                if int(lev.get("leverage", 0)) != LEVERAGE:
                    return [f"could not set {sym} leverage to {LEVERAGE}x"]
            usdt = next((b for b in fx.call("GET", "/fapi/v2/balance") if b["asset"] == "USDT"), None)
            avail = float(usdt["availableBalance"]) if usdt else 0.0
            if avail < NOTIONAL / LEVERAGE:
                return [f"only {avail:.2f} USDT available in the futures wallet (needs at least {NOTIONAL / LEVERAGE:g})"]
        except Exception as e:  # noqa: BLE001
            return [f"futures account check failed: {e}"]
        self.fx = fx
        return []

    # ---- accounting
    def open_positions(self, sym=None):
        cols = ("id", "symbol", "side", "qty", "notional", "entry", "stop", "trail", "fees", "funding",
                "funding_checked_ms", "opened_at", "stop_algo_id")
        q = f"SELECT {','.join(cols)} FROM breakout_positions WHERE status='open' AND mode=%s"
        args = [self.mode]
        if sym:
            q += " AND symbol=%s"
            args.append(sym)
        return [dict(zip(cols, r)) for r in self.conn.execute(q, args).fetchall()]

    def realized(self):
        return float(self.conn.execute("SELECT COALESCE(sum(pnl),0) FROM breakout_positions WHERE status='closed' "
                                       "AND mode=%s", (self.mode,)).fetchone()[0])

    def equity(self):
        if self.mode == "live":
            a = self.fx.call("GET", "/fapi/v2/account")
            return float(a["totalWalletBalance"]) + float(a["totalUnrealizedProfit"])
        eq = PRACTICE_START + self.realized()
        for p in self.open_positions():
            d = 1 if p["side"] == "LONG" else -1
            eq += d * p["qty"] * (br.price(p["symbol"]) - p["entry"]) - p["fees"] - p["funding"]
        return eq

    def entries_blocked(self):
        now = datetime.now(timezone.utc)
        if self.conn.execute("SELECT to_regclass('state')").fetchone()[0] and \
                self.conn.execute("SELECT value FROM state WHERE key='kill_switch'").fetchone() == ("on",):
            return "kill switch is on (/stop) - send /resume to allow entries"
        if self.mst("halt"):
            return f"new entries switched off: {self.mst('halt')}"
        pause = self.mst("pause_until")
        if pause and now < datetime.fromisoformat(pause):
            return f"drawdown pause until {pause[:16]} UTC"
        day_loss = -float(self.conn.execute(
            "SELECT COALESCE(sum(pnl),0) FROM breakout_positions WHERE status='closed' AND pnl < 0 AND mode=%s "
            "AND closed_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'", (self.mode,)).fetchone()[0])
        if day_loss >= DAILY_LOSS:
            return f"daily loss limit ({day_loss:.2f} USDT)"
        cool = self.mst("cooldown_until")
        if cool and now < datetime.fromisoformat(cool):
            return f"3 losses in a row - cooldown until {cool[:16]} UTC"
        return None

    def halt(self, why):
        if self.mst("halt") != why:
            self.set_mst("halt", why)
            self.event("halt", reason=why)
            self.tg.send(f"WATCHDOG: new entries OFF - {why}\nCheck Binance futures. Restart the service to reset.")

    # ---- entries and exits
    def enter(self, sym, side, lv, regime):
        why = self.entries_blocked()
        n = NOTIONAL * (br.LONG_MULT[regime] if side == "LONG" else 1.0)
        if not why and n <= 0:
            why = f"BTC regime {regime}: no new longs"
        if not why and sum(p["notional"] for p in self.open_positions()) + n > MAX_TOTAL + 1e-9:
            why = f"total open would exceed {MAX_TOTAL:g} USDT"
        if why:
            self.event("skip", symbol=sym, side=side, reason=why)
            self.tg.send(f"{side} signal on {sym} skipped: {why}")
            return
        if self.mode == "live":
            ok, why = gate.request(self.conn, "futures-breakout", sym, side, alert=self.tg.send)
            if not ok:
                self.event("skip", symbol=sym, side=side, reason=f"orchestrator: {why}")
                self.tg.send(f"{side} signal on {sym} BLOCKED by orchestrator: {why}")
                return
        px = br.price(sym)
        d = 1 if side == "LONG" else -1
        if self.mode == "practice":
            entry = px * (1 + SLIP * d)
            qty = n / entry
            stop = entry - d * br.STOP_ATR * lv["atr"]
            self.conn.execute(
                "INSERT INTO breakout_positions (mode, symbol, side, qty, notional, entry, stop, regime, fees, "
                "funding_checked_ms, signal_candle) VALUES ('practice',%s,%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s))",
                (sym, side, qty, n, entry, stop, regime, n * FEE, int(time.time() * 1000), lv["ts"] / 1000))
        else:
            f = self.filters[sym]
            qty = float(floor_to(n / px, f["step"]))
            if qty < f["min_qty"] or qty * px < f["min_notional"]:
                self.tg.send(f"{side} signal on {sym} skipped: {n:g} USDT is below the Binance futures minimum "
                             f"({f['min_notional']:g} USDT)")
                return
            order = self.fx.call("POST", "/fapi/v1/order", symbol=sym, side="BUY" if d == 1 else "SELL",
                                 type="MARKET", quantity=format(Decimal(str(qty)).normalize(), "f"),
                                 newOrderRespType="RESULT")
            qty = float(order["executedQty"])
            entry = float(order["avgPrice"])
            if qty <= 0:
                self.tg.send(f"{side} {sym} market order not filled ({order.get('status')})")
                return
            stop = float(floor_to(entry - d * br.STOP_ATR * lv["atr"], f["tick"]))
            try:
                algo = self.fx.call("POST", "/fapi/v1/algoOrder", algoType="CONDITIONAL", symbol=sym,
                                    side="SELL" if d == 1 else "BUY", type="STOP_MARKET", closePosition="true",
                                    triggerPrice=format(Decimal(str(stop)).normalize(), "f"), workingType="MARK_PRICE")
                algo_id = int(algo["algoId"])
            except Exception as e:  # noqa: BLE001 - never keep a position without a stop
                self.close_market(sym, side, qty)
                self.halt(f"stop for {sym} could not be placed ({e}); position closed")
                return
            self.conn.execute(
                "INSERT INTO breakout_positions (mode, symbol, side, qty, notional, entry, stop, regime, fees, "
                "funding_checked_ms, signal_candle, stop_algo_id) VALUES ('live',%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "to_timestamp(%s),%s)",
                (sym, side, qty, qty * entry, entry, stop, regime, qty * entry * FEE, int(time.time() * 1000),
                 lv["ts"] / 1000, algo_id))
        self.event("open", symbol=sym, side=side, entry=entry, stop=stop, qty=qty)
        verb = "OPENED" if self.mode == "live" else "would open (pretend)"
        self.tg.send(f"{verb} {side} {sym} {qty * entry:.2f} USDT at 2x @ {br.fmt(entry)}\n"
                     f"stop {br.fmt(stop)} ({abs(entry - stop) / entry * 100:.1f}% away, max loss "
                     f"~{qty * abs(entry - stop):.2f} USDT). BTC regime: {regime}")

    def close_market(self, sym, side, qty):
        return self.fx.call("POST", "/fapi/v1/order", symbol=sym, side="SELL" if side == "LONG" else "BUY",
                            type="MARKET", quantity=format(Decimal(str(qty)).normalize(), "f"), reduceOnly="true",
                            newOrderRespType="RESULT")

    def live_pnl(self, p):
        start = int(p["opened_at"].timestamp() * 1000) - 1000
        trades = self.fx.call("GET", "/fapi/v1/userTrades", symbol=p["symbol"], startTime=start, limit=100)
        realized = sum(float(t["realizedPnl"]) for t in trades)
        fees = sum(float(t["commission"]) for t in trades if t.get("commissionAsset", "USDT") == "USDT")
        income = self.fx.call("GET", "/fapi/v1/income", symbol=p["symbol"], incomeType="FUNDING_FEE",
                              startTime=start, limit=100)
        funding = sum(float(i["income"]) for i in income)
        closes = [t for t in trades if t["side"] == ("SELL" if p["side"] == "LONG" else "BUY")]
        px = (sum(float(t["price"]) * float(t["qty"]) for t in closes) / sum(float(t["qty"]) for t in closes)
              if closes else None)
        return realized - fees + funding, fees, -funding, px

    def record_close(self, p, px, reason, pnl, fees, funding):
        self.conn.execute("UPDATE breakout_positions SET status='closed', closed_at=now(), exit_price=%s, "
                          "exit_reason=%s, fees=%s, funding=%s, pnl=%s WHERE id=%s",
                          (px, reason, fees, funding, pnl, p["id"]))
        self.event("close", symbol=p["symbol"], side=p["side"], exit=px, reason=reason, pnl=pnl)
        if pnl < 0:
            streak = int(self.mst("loss_streak", "0")) + 1
            if streak >= 3:
                until = datetime.now(timezone.utc) + timedelta(hours=12)
                self.set_mst("cooldown_until", until.isoformat())
                streak = 0
                self.tg.send(f"3 losses in a row - no new entries until {until:%Y-%m-%d %H:%M} UTC")
            self.set_mst("loss_streak", streak)
        else:
            self.set_mst("loss_streak", 0)
        verb = "CLOSED" if self.mode == "live" else "closed (pretend)"
        self.tg.send(f"{verb} {p['side']} {p['symbol']} @ {br.fmt(px or 0)} ({reason})\n"
                     f"P&L {pnl:+.2f} USDT (fees {fees:.2f}, funding {funding:+.2f})\n"
                     f"Total since start: {self.realized():+.2f} USDT")

    def exit_now(self, p, reason):
        if self.mode == "practice":
            d = 1 if p["side"] == "LONG" else -1
            px = br.price(p["symbol"]) * (1 - SLIP * d)
            fees = p["fees"] + p["qty"] * px * FEE
            pnl = d * p["qty"] * (px - p["entry"]) - fees - p["funding"]
            self.record_close(p, px, reason, pnl, fees, p["funding"])
            return
        try:
            self.fx.call("DELETE", "/fapi/v1/algoOrder", algoId=p["stop_algo_id"])
        except BinanceError as e:
            log.warning("cancel stop %s: %s", p["stop_algo_id"], e)
        amt = self.position_amt(p["symbol"])
        if amt != 0:
            self.close_market(p["symbol"], p["side"], abs(amt))
        time.sleep(1)
        pnl, fees, funding, px = self.live_pnl(p)
        self.record_close(p, px, reason, pnl, fees, funding)

    def position_amt(self, sym):
        rows = self.fx.call("GET", "/fapi/v2/positionRisk", symbol=sym)
        return sum(float(r["positionAmt"]) for r in rows)

    # ---- between candles
    def practice_stop_and_funding(self, p):
        now_ms = int(time.time() * 1000)
        start = p["funding_checked_ms"] or now_ms
        try:
            rows = requests.get(f"{FAPI}/fapi/v1/fundingRate", params={"symbol": p["symbol"], "startTime": start + 1,
                                "endTime": now_ms, "limit": 10}, timeout=20).json()
            d = 1 if p["side"] == "LONG" else -1
            add = sum(d * float(r["fundingRate"]) * p["qty"] * float(r.get("markPrice") or p["entry"]) for r in rows)
            if rows:
                last = max(int(r["fundingTime"]) for r in rows)
                self.conn.execute("UPDATE breakout_positions SET funding=funding+%s, funding_checked_ms=%s WHERE id=%s",
                                  (add, last, p["id"]))
                p["funding"] += add
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            log.warning("funding fetch failed %s: %s", p["symbol"], e)
        since = int(self.st(f"stop_checked:{p['id']}", "0")) or int(p["opened_at"].timestamp() * 1000)
        rows = [r for r in br.klines(p["symbol"], "1m", 30) if r[0] >= since]
        if not rows:
            return
        self.set_st(f"stop_checked:{p['id']}", rows[-1][5] + 1)
        hit = (min(r[3] for r in rows) <= p["stop"]) if p["side"] == "LONG" else (max(r[2] for r in rows) >= p["stop"])
        if hit:
            d = 1 if p["side"] == "LONG" else -1
            px = p["stop"] * (1 - SLIP * d)
            fees = p["fees"] + p["qty"] * px * FEE
            pnl = d * p["qty"] * (px - p["entry"]) - fees - p["funding"]
            self.record_close(p, px, "stop 3xATR", pnl, fees, p["funding"])

    def live_stop_check(self, p):
        if self.position_amt(p["symbol"]) == 0:
            try:
                self.fx.call("DELETE", "/fapi/v1/algoOpenOrders", symbol=p["symbol"])
            except BinanceError:
                pass
            pnl, fees, funding, px = self.live_pnl(p)
            self.record_close(p, px, "stop on Binance", pnl, fees, funding)

    # ---- watchdog (live)
    def watchdog(self):
        rows = self.fx.call("GET", "/fapi/v2/positionRisk")
        total = 0.0
        for r in rows:
            amt = float(r["positionAmt"])
            if amt == 0:
                continue
            notional = abs(float(r.get("notional") or amt * float(r["markPrice"])))
            total += notional
            if r["symbol"] not in PAIRS:
                self.halt(f"unexpected futures position on {r['symbol']}")
            if notional > NOTIONAL * 1.10:
                self.halt(f"{r['symbol']} position is {notional:.2f} USDT (limit {NOTIONAL * 1.1:.2f})")
            if float(r.get("leverage", LEVERAGE)) > LEVERAGE:
                self.halt(f"{r['symbol']} leverage is {r.get('leverage')}x (limit {LEVERAGE}x)")
        if total > MAX_TOTAL * 1.02:
            self.halt(f"total open {total:.2f} USDT (limit {MAX_TOTAL * 1.02:.0f})")
        for p in self.open_positions():
            ok = False
            try:
                a = self.fx.call("GET", "/fapi/v1/algoOrder", algoId=p["stop_algo_id"])
                ok = a.get("algoStatus") == "NEW"
            except BinanceError:
                pass
            if ok or self.position_amt(p["symbol"]) == 0:
                continue
            d = 1 if p["side"] == "LONG" else -1
            try:
                algo = self.fx.call("POST", "/fapi/v1/algoOrder", algoType="CONDITIONAL", symbol=p["symbol"],
                                    side="SELL" if d == 1 else "BUY", type="STOP_MARKET", closePosition="true",
                                    triggerPrice=format(Decimal(str(p["stop"])).normalize(), "f"), workingType="MARK_PRICE")
                self.conn.execute("UPDATE breakout_positions SET stop_algo_id=%s WHERE id=%s", (int(algo["algoId"]), p["id"]))
                self.halt(f"{p['symbol']} stop was missing - placed it again")
            except Exception as e:  # noqa: BLE001
                self.close_market(p["symbol"], p["side"], abs(self.position_amt(p["symbol"])))
                self.halt(f"{p['symbol']} had no stop and a new one failed ({e}) - position closed")

    def drawdown(self):
        eq = self.equity()
        peak = max(float(self.mst("peak_equity", eq)), eq)
        self.set_mst("peak_equity", peak)
        dd = (peak - eq) / peak if peak > 0 else 0
        if dd >= 0.20:
            self.halt(f"drawdown {dd * 100:.1f}% from peak (20% shutdown)")
        elif dd >= 0.10:
            pause = self.mst("pause_until")
            if not pause or datetime.now(timezone.utc) >= datetime.fromisoformat(pause):
                until = datetime.now(timezone.utc) + timedelta(days=7)
                self.set_mst("pause_until", until.isoformat())
                self.tg.send(f"drawdown {dd * 100:.1f}% from peak - new entries paused 7 days")
        return eq

    def report(self):
        n, tot, wins = self.conn.execute("SELECT count(*), COALESCE(sum(pnl),0), count(*) FILTER (WHERE pnl>0) "
                                         "FROM breakout_positions WHERE status='closed' AND mode=%s",
                                         (self.mode,)).fetchone()
        lines = [f"{'Live' if self.mode == 'live' else 'Practice'} report: closed trades {n} ({wins} winners), "
                 f"total {tot:+.2f} USDT" + (f", practice equity {self.equity():.2f}" if self.mode == "practice" else "")]
        for p in self.open_positions():
            px = br.price(p["symbol"])
            d = 1 if p["side"] == "LONG" else -1
            lines.append(f"Open: {p['side']} {p['symbol']} @ {br.fmt(p['entry'])}, stop {br.fmt(p['stop'])}, "
                         f"now {br.fmt(px)} ({d * p['qty'] * (px - p['entry']):+.2f})")
        if len(lines) == 1:
            lines.append("Open: none")
        return "\n".join(lines)

    def run(self):
        log.info("breakout strategy starting: mode=%s pairs=%s (futures, long+short, 4h)", self.mode, PAIRS)
        regime, regime_at, last_watch = "unknown", 0.0, 0.0
        sent_start = False
        while True:
            if self.mode == "live":
                gate.heartbeat(self.conn, "futures-breakout")
            try:
                if time.time() - regime_at > 3600:
                    regime, regime_at = br.btc_regime(), time.time()
                for sym in PAIRS:
                    for p in self.open_positions(sym):
                        if self.mode == "live":
                            self.live_stop_check(p)
                        else:
                            self.practice_stop_and_funding(p)
                    k = br.klines(sym, "4h", 100)
                    last = str(k[-1][0])
                    seen = self.st(f"candle:{sym}")
                    if seen != last:
                        self.set_st(f"candle:{sym}", last)
                        if seen is not None:
                            self.on_candle(sym, k, regime)
                self.drawdown()
                if self.mode == "live" and time.time() - last_watch >= WATCH_EVERY:
                    last_watch = time.time()
                    self.watchdog()
                if not sent_start:
                    sent_start = True
                    what = "REAL futures orders" if self.mode == "live" else "pretend trades only, no real orders"
                    self.tg.send(f"started ({what}): BTC, ETH, PAXG on 4h candles, long and short, 25 USDT at 2x per "
                                 f"trade. BTC regime now: {regime}.\n" + self.report())
                today = datetime.now(timezone.utc)
                if self.st("report_day") is None:
                    self.set_st("report_day", str(today.date()))
                if today.hour >= 1 and self.st("report_day") != str(today.date()):
                    self.set_st("report_day", str(today.date()))
                    self.tg.send(self.report())
            except requests.RequestException as e:
                log.warning("market data error: %s", e.__class__.__name__)
            except Exception:  # noqa: BLE001
                log.exception("loop error")
            time.sleep(POLL)

    def on_candle(self, sym, k, regime):
        lv = br.levels(k)
        pos = self.open_positions(sym)
        if pos:
            p = pos[0]
            trail = br.update_trail(p["side"], p["trail"], lv)
            self.conn.execute("UPDATE breakout_positions SET trail=%s WHERE id=%s", (trail, p["id"]))
            why = br.exit_reason(p["side"], trail, lv, (datetime.now(timezone.utc) - p["opened_at"]).total_seconds())
            log.info("%s %s holding %s trail=%s -> %s", self.mode, sym, p["side"], br.fmt(trail), why or "hold")
            if why:
                self.exit_now(p, why)
            return
        side = br.entry_side(lv)
        log.info("%s %s close=%s UP40=%s DN40=%s ATR=%s regime=%s -> %s", self.mode, sym, br.fmt(lv["close"]),
                 br.fmt(lv["up40"]), br.fmt(lv["dn40"]), br.fmt(lv["atr"]), regime, side or "hold")
        if side:
            self.enter(sym, side, lv, regime)


if __name__ == "__main__":
    bad = [p for p in PAIRS if p not in ALLOWED]
    if bad:
        sys.exit(f"pairs not allowed: {bad}")
    Breakout().run()
