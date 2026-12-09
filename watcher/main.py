"""Phase 1 market watcher: read-only. Fetches public Binance candles, computes
indicators, stores snapshots and signal labels in Postgres, runs the
crypto-regime-analyzer skill once a day, and optionally notifies Telegram.

There is deliberately NO order code in this service.
"""
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import requests

from indicators import atr, ema, rsi

log = logging.getLogger("watcher")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

PAIRS = [p.strip().upper() for p in os.environ.get("PAIRS", "BTCUSDT,ETHUSDT,PAXGUSDT").split(",") if p.strip()]
INTERVAL = os.environ.get("KLINE_INTERVAL", "15m")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "900"))
DATA_API = os.environ.get("BINANCE_DATA_API", "https://data-api.binance.vision")
DATABASE_URL = os.environ["DATABASE_URL"]
LIVE_TRADING = os.environ.get("LIVE_TRADING", "false").lower() == "true"
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
REGIME_HOUR_UTC = int(os.environ.get("REGIME_HOUR_UTC", "0"))
SKILL_DIR = Path("/app/skills/crypto-regime-analyzer/scripts")

# Risk limits are recorded now and enforced in later phases (no orders in phase 1).
LIMITS = {
    "risk_per_trade_pct": float(os.environ.get("RISK_PER_TRADE_PCT", "1")),
    "max_position_pct": float(os.environ.get("MAX_POSITION_PCT", "10")),
    "daily_loss_pause_pct": float(os.environ.get("DAILY_LOSS_PAUSE_PCT", "3")),
    "max_trades_per_day": int(os.environ.get("MAX_TRADES_PER_DAY", "5")),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL,
  symbol TEXT NOT NULL,
  close DOUBLE PRECISION, ema20 DOUBLE PRECISION, ema50 DOUBLE PRECISION, ema200 DOUBLE PRECISION,
  rsi14 DOUBLE PRECISION, atr14 DOUBLE PRECISION, signal TEXT,
  UNIQUE (ts, symbol)
);
CREATE TABLE IF NOT EXISTS regime (
  id BIGSERIAL PRIMARY KEY,
  run_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  score DOUBLE PRECISION,
  report JSONB
);
"""


def fetch_klines(symbol, limit=300):
    r = requests.get(f"{DATA_API}/api/v3/klines",
                     params={"symbol": symbol, "interval": INTERVAL, "limit": limit}, timeout=20)
    r.raise_for_status()
    rows = r.json()[:-1]  # drop the still-open candle
    return rows


def label(close, e20, e50, e200, r):
    """Descriptive label only; not a trade instruction."""
    if None in (e20, e50, r):
        return "insufficient-data"
    trend = "uptrend" if e20 > e50 else "downtrend"
    if e200 is not None:
        trend += "/above-ema200" if close > e200 else "/below-ema200"
    if r >= 70:
        return f"{trend} rsi-overbought"
    if r <= 30:
        return f"{trend} rsi-oversold"
    return trend


def notify(text):
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT, "text": text}, timeout=15)
    except requests.RequestException as e:
        log.warning("telegram send failed: %s", e.__class__.__name__)


def scan(conn, last_labels):
    for sym in PAIRS:
        try:
            k = fetch_klines(sym)
        except requests.RequestException as e:
            log.error("%s fetch failed: %s", sym, e)
            continue
        ts = datetime.fromtimestamp(k[-1][6] / 1000, tz=timezone.utc)  # close time of last closed candle
        highs = [float(x[2]) for x in k]
        lows = [float(x[3]) for x in k]
        closes = [float(x[4]) for x in k]
        e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
        r, a = rsi(closes), atr(highs, lows, closes)
        sig = label(closes[-1], e20, e50, e200, r)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO snapshots (ts, symbol, close, ema20, ema50, ema200, rsi14, atr14, signal) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (ts, symbol) DO NOTHING",
                (ts, sym, closes[-1], e20, e50, e200, r, a, sig))
        conn.commit()
        log.info("%s close=%.4f rsi=%.1f atr=%.4f %s", sym, closes[-1], r or 0, a or 0, sig)
        if last_labels.get(sym) not in (None, sig):
            notify(f"[watch] {sym} {last_labels[sym]} -> {sig} (close {closes[-1]:.2f}, RSI {r:.1f})")
        last_labels[sym] = sig


def run_regime(conn):
    out = Path("/tmp/regime")
    try:
        subprocess.run([sys.executable, "crypto_regime_analyzer.py", "--output-dir", str(out),
                        "--cache-dir", "/tmp/regime-cache", "--quiet"],
                       cwd=SKILL_DIR, check=True, timeout=600)
        report = json.loads((out / "crypto_regime.json").read_text())
    except Exception as e:  # noqa: BLE001 - log and continue; regime is advisory
        log.error("regime analyzer failed: %s", e)
        return
    score = report.get("composite", {}).get("composite_score") or report.get("composite_score")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO regime (score, report) VALUES (%s, %s)", (score, json.dumps(report)))
    conn.commit()
    log.info("crypto regime score=%s", score)
    notify(f"[daily] crypto regime score: {score}")


def main():
    if LIVE_TRADING:
        log.error("LIVE_TRADING=true is not supported in phase 1 (watch-only). Refusing to start.")
        sys.exit(2)
    log.info("phase-1 watcher starting: pairs=%s interval=%s poll=%ss limits=%s telegram=%s",
             PAIRS, INTERVAL, POLL_SECONDS, LIMITS, bool(TG_TOKEN and TG_CHAT))
    for attempt in range(30):
        try:
            conn = psycopg.connect(DATABASE_URL)
            break
        except psycopg.OperationalError:
            time.sleep(2)
    else:
        sys.exit("database not reachable")
    with conn.cursor() as cur:
        cur.execute(SCHEMA)
    conn.commit()

    last_labels, last_regime_day = {}, None
    with conn.cursor() as cur:
        cur.execute("SELECT max(run_at)::date FROM regime")
        last_regime_day = cur.fetchone()[0]
    while True:
        scan(conn, last_labels)
        now = datetime.now(timezone.utc)
        if last_regime_day != now.date() and now.hour >= REGIME_HOUR_UTC:
            run_regime(conn)
            last_regime_day = now.date()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
