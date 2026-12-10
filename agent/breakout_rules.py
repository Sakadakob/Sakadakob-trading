"""4h breakout strategy rules, shared by the spot and futures breakout runners.

On CLOSED 4h candles (c = the last closed one):
  UP40/DN40 = highest high / lowest low of the 40 candles before c; UP20/DN20 the same over 20; ATR14 Wilder.
  entry  LONG if close(c) > UP40, SHORT if close(c) < DN40 (futures only)
  stop   3 x ATR14 from entry
  exit   LONG: close < max since entry of (close - 4 x ATR14), or close < DN20; SHORT mirrors; 7-day limit
BTC regime (previous daily close vs daily EMA50/EMA200) sizes longs:
  risk-on 1x, choppy 0.5x, correction 0.25x, risk-off no new longs; shorts are always full size.
"""
import time

import requests

SPOT_DATA = "https://data-api.binance.vision"
LONG_MULT = {"risk-on": 1.0, "choppy": 0.5, "correction": 0.25, "risk-off": 0.0, "unknown": 0.0}
STOP_ATR = 3.0
TRAIL_ATR = 4.0
MAX_DAYS = 7


def klines(symbol, interval, limit, base=SPOT_DATA):
    """Closed candles only: [open_ms, open, high, low, close, close_ms]."""
    r = requests.get(f"{base}/api/v3/klines", params={"symbol": symbol, "interval": interval, "limit": limit},
                     timeout=20)
    r.raise_for_status()
    now = int(time.time() * 1000)
    return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), int(x[6])] for x in r.json()
            if int(x[6]) < now]


def price(symbol, base=SPOT_DATA):
    r = requests.get(f"{base}/api/v3/ticker/price", params={"symbol": symbol}, timeout=15)
    r.raise_for_status()
    return float(r.json()["price"])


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
    d = klines("BTCUSDT", "1d", 260)
    c = [r[4] for r in d]
    e50, e200 = ema(c, 50)[-1], ema(c, 200)[-1]
    if e50 is None or e200 is None:
        return "unknown"
    last = c[-1]
    if last > e200:
        return "risk-on" if last > e50 > e200 else "choppy"
    return "correction" if e50 > e200 else "risk-off"


def levels(k):
    """Indicators on the last closed candle of k (needs >= 42 candles)."""
    prior40, prior20 = k[-41:-1], k[-21:-1]
    return {"ts": k[-1][0], "close": k[-1][4], "atr": atr(k)[-1],
            "up40": max(r[2] for r in prior40), "dn40": min(r[3] for r in prior40),
            "up20": max(r[2] for r in prior20), "dn20": min(r[3] for r in prior20)}


def entry_side(lv, shorts=True):
    if lv["close"] > lv["up40"]:
        return "LONG"
    if shorts and lv["close"] < lv["dn40"]:
        return "SHORT"
    return None


def update_trail(side, trail, lv):
    lvl = lv["close"] - (TRAIL_ATR * lv["atr"] if side == "LONG" else -TRAIL_ATR * lv["atr"])
    if trail is None:
        return lvl
    return max(trail, lvl) if side == "LONG" else min(trail, lvl)


def exit_reason(side, trail, lv, age_seconds):
    c = lv["close"]
    if side == "LONG":
        if c < trail:
            return "trailing 4xATR"
        if c < lv["dn20"]:
            return "below 20-candle low"
    else:
        if c > trail:
            return "trailing 4xATR"
        if c > lv["up20"]:
            return "above 20-candle high"
    if age_seconds >= MAX_DAYS * 86400:
        return "7-day limit"
    return None


def fmt(x):
    return f"{x:,.2f}" if x >= 100 else f"{x:.4f}"
