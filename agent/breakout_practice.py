"""Practice (pretend-money) bot for the 4h breakout strategy.

NO REAL ORDERS. This process has no API keys and no order code: it only reads public Binance
market data, records pretend futures trades in Postgres (tables paper_*), and sends Telegram
messages marked [PRACTICE] breakout. It runs beside the live spot agent and shares nothing with it but
the database server and the Telegram bot (send only; the live agent owns the commands).

Rules (4h Donchian 40/20 breakout), on closed 4h candles, BTCUSDT / ETHUSDT / PAXGUSDT:
  entry   LONG if close(c) > UP40, SHORT if close(c) < DN40 (40 candles before c); first tick after close
  stop    3 x ATR14 from entry (checked on 1m data between candles)
  exit    LONG: close < max since entry of (close - 4 x ATR14), or close < DN20; SHORT mirrors;
          7-day limit; no take-profit
  size    25 USDT notional at 2x (12.50 margin), max 100 USDT open, 1 position per pair
  guards  5 USDT realized daily loss -> no new entries that UTC day; 3 losses in a row -> 12h cooldown;
          BTC regime sizes longs (risk-on 1x, choppy 0.5x, correction 0.25x, risk-off none; shorts 25 USDT);
          drawdown from peak 10% -> pause 7 days, 20% -> stop opening for good
  costs   0.05% taker fee per side, 0.05% slippage, real Binance USDT-M funding rates every 8h
Prices are Binance spot prices (close to the perpetual price; small differences are expected).
"""
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import psycopg
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s breakout %(message)s", stream=sys.stdout)
log = logging.getLogger("paper")

for _k in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "ANTHROPIC_API_KEY", "LIVE_TRADING"):
    os.environ.pop(_k, None)  # never needed here; Coolify passes every variable to every container

SPOT = "https://data-api.binance.vision"
FUT = "https://fapi.binance.com"
PAIRS = [p.strip() for p in os.environ.get("PAPER_PAIRS", "BTCUSDT,ETHUSDT,PAXGUSDT").split(",") if p.strip()]
START_EQUITY = float(os.environ.get("PAPER_START_USDT", "500"))
NOTIONAL = 25.0
MAX_TOTAL = 100.0
LEVERAGE = 2
DAILY_LOSS_USDT = 5.0
FEE = 0.0005
SLIP = 0.0005
POLL = 60
H4 = 4 * 3600 * 1000
LONG_MULT = {"risk-on": 1.0, "choppy": 0.5, "correction": 0.25, "risk-off": 0.0, "unknown": 0.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_positions (
  id BIGSERIAL PRIMARY KEY,
  symbol TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(), signal_candle TIMESTAMPTZ,
  qty DOUBLE PRECISION, notional DOUBLE PRECISION, entry DOUBLE PRECISION,
  stop DOUBLE PRECISION, trail DOUBLE PRECISION, regime TEXT,
  fees DOUBLE PRECISION DEFAULT 0, funding DOUBLE PRECISION DEFAULT 0, funding_checked_ms BIGINT,
  closed_at TIMESTAMPTZ, exit_price DOUBLE PRECISION, exit_reason TEXT, pnl DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS paper_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS paper_events (id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
  kind TEXT NOT NULL, detail JSONB);
"""


# ---------------------------------------------------------------- helpers
def get(url, params):
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def klines(symbol, interval, limit):
    rows = get(f"{SPOT}/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": limit})
    now = int(time.time() * 1000)
    return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), int(x[6])] for x in rows if int(x[6]) < now]


def price(symbol):
    return float(get(f"{SPOT}/api/v3/ticker/price", {"symbol": symbol})["price"])


def ema(values, n):
    out = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    out[n - 1] = e
    for i in range(n, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def atr(rows, n=14):
    h, l, c = [r[2] for r in rows], [r[3] for r in rows], [r[4] for r in rows]
    trs = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    out = [None] * len(c)
    if len(trs) < n:
        return out
    a = sum(trs[:n]) / n
    out[n - 1] = a
    for i in range(n, len(trs)):
        a = (a * (n - 1) + trs[i]) / n
        out[i] = a
    return out


def btc_regime():
    d = klines("BTCUSDT", "1d", 260)  # completed daily candles only
    c = [r[4] for r in d]
    e50, e200 = ema(c, 50)[-1], ema(c, 200)[-1]
    if e50 is None or e200 is None:
        return "unknown"
    last = c[-1]
    if last > e200:
        return "risk-on" if last > e50 > e200 else "choppy"
    return "correction" if e50 > e200 else "risk-off"


def fmt(x):
    return f"{x:,.2f}" if x >= 100 else f"{x:.4f}"


class Telegram:
    def __init__(self):
        tok, self.chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        self.base = f"https://api.telegram.org/bot{tok}" if tok and self.chat else None

    def send(self, text):
        text = "[PRACTICE] breakout: " + text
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


# ---------------------------------------------------------------- the paper trader
class Paper:
    def __init__(self):
        self.conn = self.connect()
        self.conn.execute(SCHEMA)
        self.tg = Telegram()

    @staticmethod
    def connect():
        for _ in range(30):
            try:
                return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
            except psycopg.OperationalError:
                time.sleep(2)
        sys.exit("database not reachable")

    def state(self, key, default=None):
        row = self.conn.execute("SELECT value FROM paper_state WHERE key=%s", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key, value):
        self.conn.execute("INSERT INTO paper_state (key,value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE "
                          "SET value=EXCLUDED.value", (key, str(value)))

    def event(self, kind, **detail):
        self.conn.execute("INSERT INTO paper_events (kind, detail) VALUES (%s,%s)", (kind, json.dumps(detail, default=str)))

    # ---- accounting
    def realized(self):
        return float(self.conn.execute("SELECT COALESCE(sum(pnl),0) FROM paper_positions WHERE status='closed'")
                     .fetchone()[0])

    def open_positions(self):
        cols = ("id", "symbol", "side", "qty", "notional", "entry", "stop", "trail", "fees", "funding",
                "funding_checked_ms", "opened_at", "signal_candle")
        rows = self.conn.execute(f"SELECT {','.join(cols)} FROM paper_positions WHERE status='open'").fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def equity(self, prices=None):
        eq = START_EQUITY + self.realized()
        for p in self.open_positions():
            px = (prices or {}).get(p["symbol"]) or price(p["symbol"])
            d = 1 if p["side"] == "LONG" else -1
            eq += d * p["qty"] * (px - p["entry"]) - p["fees"] - p["funding"]
        return eq

    def gates(self, side, sym, regime):
        """(ok, notional, reason) for a new entry."""
        now = datetime.now(timezone.utc)
        if self.state("shutdown") == "1":
            return False, 0, "drawdown shutdown (20%)"
        pause = self.state("pause_until")
        if pause and now < datetime.fromisoformat(pause):
            return False, 0, f"drawdown pause until {pause[:16]} UTC"
        day_loss = -float(self.conn.execute(
            "SELECT COALESCE(sum(pnl),0) FROM paper_positions WHERE status='closed' AND pnl < 0 "
            "AND closed_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'").fetchone()[0])
        if day_loss >= DAILY_LOSS_USDT:
            return False, 0, f"daily loss limit ({day_loss:.2f} USDT)"
        cool = self.state("cooldown_until")
        if cool and now < datetime.fromisoformat(cool):
            return False, 0, f"3 losses in a row - cooldown until {cool[:16]} UTC"
        n = NOTIONAL
        if side == "LONG":
            n = NOTIONAL * LONG_MULT[regime]
            if n <= 0:
                return False, 0, f"BTC regime {regime}: no new longs"
        total = sum(p["notional"] for p in self.open_positions())
        if total + n > MAX_TOTAL + 1e-9:
            return False, 0, f"total open notional would exceed {MAX_TOTAL:g} USDT"
        return True, n, f"ok ({regime})"

    # ---- trading actions (pretend only)
    def open(self, sym, side, px, a, candle_ts, regime, notional):
        d = 1 if side == "LONG" else -1
        entry = px * (1 + SLIP * d)
        qty = notional / entry
        stop = entry - d * 3 * a
        fee = notional * FEE
        self.conn.execute(
            "INSERT INTO paper_positions (symbol, side, qty, notional, entry, stop, trail, regime, fees, "
            "funding_checked_ms, signal_candle) VALUES (%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s)",
            (sym, side, qty, notional, entry, stop, regime, fee, int(time.time() * 1000), candle_ts))
        self.event("open", symbol=sym, side=side, entry=entry, stop=stop, notional=notional)
        self.tg.send(f"{side} {sym} {notional:g} USDT at 2x @ {fmt(entry)}\nstop {fmt(stop)} "
                     f"({abs(entry - stop) / entry * 100:.1f}% away, max loss ~{qty * abs(entry - stop):.2f} USDT)\n"
                     f"BTC regime: {regime}")

    def close(self, p, px, reason, at_stop=False):
        d = 1 if p["side"] == "LONG" else -1
        exit_px = px * (1 - SLIP * d)
        fee = p["qty"] * exit_px * FEE
        fees = p["fees"] + fee
        pnl = d * p["qty"] * (exit_px - p["entry"]) - fees - p["funding"]
        self.conn.execute("UPDATE paper_positions SET status='closed', closed_at=now(), exit_price=%s, exit_reason=%s, "
                          "fees=%s, pnl=%s WHERE id=%s", (exit_px, reason, fees, pnl, p["id"]))
        self.event("close", symbol=p["symbol"], side=p["side"], exit=exit_px, reason=reason, pnl=pnl)
        # loss streak -> 12h cooldown
        if pnl < 0:
            streak = int(self.state("loss_streak", "0")) + 1
            if streak >= 3:
                until = datetime.now(timezone.utc) + timedelta(hours=12)
                self.set_state("cooldown_until", until.isoformat())
                streak = 0
                self.tg.send(f"3 losses in a row - no new pretend entries until {until:%Y-%m-%d %H:%M} UTC")
            self.set_state("loss_streak", streak)
        else:
            self.set_state("loss_streak", 0)
        tot = self.realized()
        self.tg.send(f"CLOSED {p['side']} {p['symbol']} @ {fmt(exit_px)} ({reason})\n"
                     f"P&L {pnl:+.2f} USDT (fees {fees:.2f}, funding {p['funding']:+.2f})\n"
                     f"Paper total since start: {tot:+.2f} USDT")

    def apply_funding(self, p):
        now_ms = int(time.time() * 1000)
        start = p["funding_checked_ms"] or now_ms
        try:
            rows = get(f"{FUT}/fapi/v1/fundingRate", {"symbol": p["symbol"], "startTime": start + 1,
                                                      "endTime": now_ms, "limit": 10})
        except requests.RequestException as e:
            log.warning("funding fetch failed %s: %s", p["symbol"], e.__class__.__name__)
            return
        d = 1 if p["side"] == "LONG" else -1
        add = sum(d * float(r["fundingRate"]) * p["qty"] * float(r.get("markPrice") or p["entry"]) for r in rows)
        last = max([int(r["fundingTime"]) for r in rows], default=start)
        if rows:
            self.conn.execute("UPDATE paper_positions SET funding=funding+%s, funding_checked_ms=%s WHERE id=%s",
                              (add, last, p["id"]))
            p["funding"] += add

    # ---- per-pair work
    def check_stop(self, p):
        """Hard stop between candles, from 1m highs/lows since the position was opened or last checked."""
        since = int(self.state(f"stop_checked:{p['id']}", "0")) or int(p["opened_at"].timestamp() * 1000)
        rows = [r for r in klines(p["symbol"], "1m", 30) if r[0] >= since]
        if not rows:
            return False
        self.set_state(f"stop_checked:{p['id']}", rows[-1][5] + 1)
        if p["side"] == "LONG" and min(r[3] for r in rows) <= p["stop"]:
            self.close(p, p["stop"], "stop 3xATR", at_stop=True)
            return True
        if p["side"] == "SHORT" and max(r[2] for r in rows) >= p["stop"]:
            self.close(p, p["stop"], "stop 3xATR", at_stop=True)
            return True
        return False

    def on_candle(self, sym, k, regime):
        """Called once on the first tick after a new 4h candle closes."""
        c = k[-1]
        a = atr(k)[-1]
        prior = k[-41:-1]
        up40, dn40 = max(r[2] for r in prior), min(r[3] for r in prior)
        up20, dn20 = max(r[2] for r in k[-21:-1]), min(r[3] for r in k[-21:-1])
        close = c[4]
        ts = datetime.fromtimestamp(c[0] / 1000, timezone.utc)
        pos = [p for p in self.open_positions() if p["symbol"] == sym]
        px = price(sym)
        if pos:
            p = pos[0]
            d = 1 if p["side"] == "LONG" else -1
            lvl = close - d * 4 * a
            trail = lvl if p["trail"] is None else (max(p["trail"], lvl) if d == 1 else min(p["trail"], lvl))
            self.conn.execute("UPDATE paper_positions SET trail=%s WHERE id=%s", (trail, p["id"]))
            age = datetime.now(timezone.utc) - p["opened_at"]
            reason = None
            if d == 1 and close < trail:
                reason = "trailing 4xATR"
            elif d == 1 and close < dn20:
                reason = "below 20-candle low"
            elif d == -1 and close > trail:
                reason = "trailing 4xATR"
            elif d == -1 and close > up20:
                reason = "above 20-candle high"
            elif age >= timedelta(days=7):
                reason = "7-day limit"
            if reason:
                self.close(p, px, reason)
            log.info("%s candle %s close=%s holding %s trail=%s -> %s", sym, ts, fmt(close), p["side"], fmt(trail),
                     reason or "hold")
            return
        side = "LONG" if close > up40 else "SHORT" if close < dn40 else None
        log.info("%s candle %s close=%s UP40=%s DN40=%s ATR=%s regime=%s -> %s", sym, ts, fmt(close), fmt(up40),
                 fmt(dn40), fmt(a), regime, side or "hold")
        if side:
            ok, n, why = self.gates(side, sym, regime)
            if ok:
                self.open(sym, side, px, a, ts, regime, n)
            else:
                self.event("skip", symbol=sym, side=side, reason=why)
                self.tg.send(f"{side} signal on {sym} skipped: {why}")

    def drawdown(self, eq):
        peak = max(float(self.state("peak_equity", START_EQUITY)), eq)
        self.set_state("peak_equity", peak)
        dd = (peak - eq) / peak
        if dd >= 0.20 and self.state("shutdown") != "1":
            self.set_state("shutdown", "1")
            self.tg.send(f"drawdown {dd * 100:.1f}% from peak - SHUTDOWN, no more pretend entries")
        elif dd >= 0.10:
            pause = self.state("pause_until")
            if not pause or datetime.now(timezone.utc) >= datetime.fromisoformat(pause):
                until = datetime.now(timezone.utc) + timedelta(days=7)
                self.set_state("pause_until", until.isoformat())
                self.tg.send(f"drawdown {dd * 100:.1f}% from peak - entries paused 7 days")

    def report(self):
        rows = self.conn.execute("SELECT count(*), COALESCE(sum(pnl),0), count(*) FILTER (WHERE pnl>0) "
                                 "FROM paper_positions WHERE status='closed'").fetchone()
        prices = {s: price(s) for s in PAIRS}
        eq = self.equity(prices)
        lines = [f"Breakout practice report (pretend money, start {START_EQUITY:g} USDT)",
                 f"Equity {eq:.2f} USDT ({eq - START_EQUITY:+.2f}) | closed trades {rows[0]} "
                 f"({rows[2]} winners), realized {rows[1]:+.2f}"]
        for p in self.open_positions():
            d = 1 if p["side"] == "LONG" else -1
            upnl = d * p["qty"] * (prices[p["symbol"]] - p["entry"])
            lines.append(f"Open: {p['side']} {p['symbol']} @ {fmt(p['entry'])}, stop {fmt(p['stop'])}, "
                         f"now {fmt(prices[p['symbol']])} ({upnl:+.2f})")
        if len(lines) == 2:
            lines.append("Open: none")
        return "\n".join(lines)

    def run(self):
        log.info("breakout practice bot starting: pairs=%s start=%s USDT, NO real orders (no keys, no order code)",
                 PAIRS, START_EQUITY)
        first = self.state("started_at") is None
        if first:
            self.set_state("started_at", datetime.now(timezone.utc).isoformat())
        regime, regime_at = "unknown", 0
        startup_msg_sent = False
        while True:
            try:
                if time.time() - regime_at > 3600:
                    regime, regime_at = btc_regime(), time.time()
                for sym in PAIRS:
                    for p in [p for p in self.open_positions() if p["symbol"] == sym]:
                        self.apply_funding(p)
                        self.check_stop(p)
                    k = klines(sym, "4h", 100)
                    last = str(k[-1][0])
                    seen = self.state(f"candle:{sym}")
                    if seen is None:
                        # start: do not act on a candle that closed before we were running
                        self.set_state(f"candle:{sym}", last)
                    elif last != seen:
                        self.set_state(f"candle:{sym}", last)
                        self.on_candle(sym, k, regime)
                self.drawdown(self.equity())
                if not startup_msg_sent:
                    startup_msg_sent = True
                    self.tg.send("practice bot started on Binance prices: BTC, ETH, PAXG on 4h candles, long and short, "
                                 f"25 USDT at 2x per pretend trade. NO real orders. BTC regime now: {regime}.\n"
                                 + self.report())
                today = datetime.now(timezone.utc)
                if self.state("report_day") is None:
                    self.set_state("report_day", str(today.date()))  # startup message already has the report
                if today.hour >= 1 and self.state("report_day") != str(today.date()):
                    self.set_state("report_day", str(today.date()))
                    self.tg.send(self.report())
            except requests.RequestException as e:
                log.warning("market data error: %s", e.__class__.__name__)
            except Exception:  # noqa: BLE001 - keep running, log it
                log.exception("paper loop error")
            time.sleep(POLL)


if __name__ == "__main__":
    Paper().run()
