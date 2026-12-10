import json
import time

import psycopg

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
CREATE TABLE IF NOT EXISTS candidates (
  id BIGSERIAL PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  candle_ts TIMESTAMPTZ NOT NULL,
  symbol TEXT NOT NULL,
  mode TEXT NOT NULL,
  price DOUBLE PRECISION, stop DOUBLE PRECISION, target DOUBLE PRECISION, qty DOUBLE PRECISION,
  context JSONB,
  review_decision TEXT, review_confidence TEXT, review_reason TEXT, review_model TEXT,
  guard_ok BOOLEAN, guard_reason TEXT,
  outcome TEXT,
  UNIQUE (candle_ts, symbol, mode)
);
CREATE TABLE IF NOT EXISTS positions (
  id BIGSERIAL PRIMARY KEY,
  mode TEXT NOT NULL,
  symbol TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  candidate_id BIGINT REFERENCES candidates(id),
  qty DOUBLE PRECISION, entry DOUBLE PRECISION, entry_cost DOUBLE PRECISION,
  stop DOUBLE PRECISION, target DOUBLE PRECISION,
  oco_list_id BIGINT,
  closed_at TIMESTAMPTZ, exit_price DOUBLE PRECISION, exit_reason TEXT, pnl_usdt DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS orders (
  id BIGSERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  mode TEXT NOT NULL,
  position_id BIGINT REFERENCES positions(id),
  symbol TEXT NOT NULL, side TEXT NOT NULL, type TEXT NOT NULL,
  qty DOUBLE PRECISION, price DOUBLE PRECISION, stop_price DOUBLE PRECISION,
  status TEXT NOT NULL,
  exchange_response JSONB
);
CREATE TABLE IF NOT EXISTS events (
  id BIGSERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  kind TEXT NOT NULL,
  detail JSONB
);
CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT
);
ALTER TABLE positions ADD COLUMN IF NOT EXISTS strategy TEXT NOT NULL DEFAULT 'pullback';
ALTER TABLE positions ADD COLUMN IF NOT EXISTS trail DOUBLE PRECISION;
"""


def connect(url, attempts=30):
    for _ in range(attempts):
        try:
            return psycopg.connect(url, autocommit=True)
        except psycopg.OperationalError:
            time.sleep(2)
    raise SystemExit("database not reachable")


def init(conn):
    conn.execute(SCHEMA)


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE key=%s", (key,)).fetchone()
    return row[0] if row else default


def set_state(conn, key, value):
    conn.execute("INSERT INTO state (key, value) VALUES (%s,%s) "
                 "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (key, str(value)))


def event(conn, kind, **detail):
    conn.execute("INSERT INTO events (kind, detail) VALUES (%s,%s)", (kind, json.dumps(detail, default=str)))


def kill_switch_on(conn):
    return get_state(conn, "kill_switch", "off") == "on"
