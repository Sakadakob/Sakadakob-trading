"""Signal rules (spot, long-only).

Entry candidate: trend-following pullback reclaim on a closed candle.
  - close above EMA200 and EMA20 above EMA50 (uptrend)
  - previous close at/below EMA20, current close back above EMA20 (pullback reclaimed)
  - RSI14 between 40 and 68 (not overbought)
Stop   = entry - STOP_ATR_MULT * ATR14
Target = entry + TARGET_R * (entry - stop)
A candidate is only a proposal: Claude review and the risk guard decide.
"""
from indicators import atr, ema, rsi


def compute(klines):
    highs = [float(x[2]) for x in klines]
    lows = [float(x[3]) for x in klines]
    closes = [float(x[4]) for x in klines]
    return {
        "highs": highs, "lows": lows, "closes": closes,
        "close": closes[-1], "prev_close": closes[-2],
        "ema20": ema(closes, 20), "ema50": ema(closes, 50), "ema200": ema(closes, 200),
        "prev_ema20": ema(closes[:-1], 20),
        "rsi14": rsi(closes), "atr14": atr(highs, lows, closes),
    }


def label(ind):
    """Descriptive label stored with each snapshot."""
    c, e20, e50, e200, r = ind["close"], ind["ema20"], ind["ema50"], ind["ema200"], ind["rsi14"]
    if None in (e20, e50, r):
        return "insufficient-data"
    trend = "uptrend" if e20 > e50 else "downtrend"
    if e200 is not None:
        trend += "/above-ema200" if c > e200 else "/below-ema200"
    if r >= 70:
        return f"{trend} rsi-overbought"
    if r <= 30:
        return f"{trend} rsi-oversold"
    return trend


def long_candidate(ind, stop_atr_mult, target_r):
    needed = ("ema20", "ema50", "ema200", "prev_ema20", "rsi14", "atr14")
    if any(ind[k] is None for k in needed) or ind["atr14"] <= 0:
        return None
    c = ind["close"]
    ok = (c > ind["ema200"] and ind["ema20"] > ind["ema50"]
          and ind["prev_close"] <= ind["prev_ema20"] and c > ind["ema20"]
          and 40 <= ind["rsi14"] <= 68)
    if not ok:
        return None
    stop = c - stop_atr_mult * ind["atr14"]
    if stop <= 0:
        return None
    return {"entry": c, "stop": stop, "target": c + target_r * (c - stop), "rule": "uptrend-pullback-reclaim"}
