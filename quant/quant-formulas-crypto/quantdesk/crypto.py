"""Crypto helpers: Binance data, 24/7 annualisation, and trade-list stats for bots.

Everything here is read-only analysis. Nothing in this package places, changes or
cancels orders, and nothing needs an API key.
"""
from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request

import numpy as np

from . import risk, sizing

# Crypto trades 24/7/365, so a year has 365 daily bars, not 252.
_MINUTES = {"m": 1, "h": 60, "d": 1440, "w": 10080}


def periods_for(interval: str) -> int:
    """Bars per year for a Binance interval string: '1d' -> 365, '4h' -> 2190, '15m' -> 35040."""
    unit = interval[-1]
    if unit not in _MINUTES or not interval[:-1].isdigit():
        raise ValueError(f"unknown interval {interval!r} (use e.g. 15m, 1h, 4h, 1d, 1w)")
    return int(round(365 * 1440 / (int(interval[:-1]) * _MINUTES[unit])))


def binance_klines(symbol: str, interval: str = "4h", limit: int = 1000,
                   futures: bool = False, timeout: float = 15.0) -> dict:
    """Public Binance candles (no key). Returns dict of numpy arrays:
    open_time (ms), open, high, low, close, volume. The last bar may still be open.

    futures=True uses USD-M futures prices (fapi), else spot.
    """
    base = "https://fapi.binance.com/fapi/v1/klines" if futures else \
        "https://api.binance.com/api/v3/klines"
    q = urllib.parse.urlencode({"symbol": symbol.upper(), "interval": interval,
                                "limit": min(int(limit), 1500 if futures else 1000)})
    with urllib.request.urlopen(f"{base}?{q}", timeout=timeout) as resp:
        rows = json.load(resp)
    return parse_klines(rows)


def parse_klines(rows) -> dict:
    """Turn Binance kline rows into numpy arrays (split out so it can be tested offline)."""
    a = np.array([[float(x) for x in r[:6]] for r in rows])
    return {"open_time": a[:, 0].astype(np.int64), "open": a[:, 1], "high": a[:, 2],
            "low": a[:, 3], "close": a[:, 4], "volume": a[:, 5]}


def log_returns(close) -> np.ndarray:
    """Per-bar log returns."""
    c = np.asarray(close, float)
    return np.diff(np.log(c))


def trade_stats(pnls, fee_per_trade: float = 0.0, n_trials: int = 1,
                sr_variance: float | None = None) -> dict:
    """Stats for a bot's closed trades (one PnL per trade, in USDT or in R).

    Gives win rate, payoff b = avg win / avg loss, profit factor, expectancy,
    binary Kelly and half-Kelly, and the probability the per-trade edge is real
    (PSR vs 0; deflated if n_trials > 1). fee_per_trade is subtracted first.
    Fewer than ~30 trades: treat every number as a rough guess.
    """
    x = np.asarray(pnls, float) - fee_per_trade
    n = len(x)
    if n == 0:
        raise ValueError("no trades")
    wins, losses = x[x > 0], x[x <= 0]
    p = len(wins) / n
    avg_w = wins.mean() if len(wins) else 0.0
    avg_l = -losses.mean() if len(losses) else 0.0
    b = avg_w / avg_l if avg_l > 0 else math.inf
    out = {"trades": n, "win_rate": p, "avg_win": avg_w, "avg_loss": avg_l,
           "payoff_b": b,
           "profit_factor": wins.sum() / -losses.sum() if losses.sum() < 0 else math.inf,
           "expectancy": x.mean(), "total": x.sum()}
    if math.isfinite(b) and b > 0:
        k = sizing.kelly_binary(p, b)
        out["kelly"] = k
        out["half_kelly"] = sizing.fractional_kelly(k)
    if n >= 3 and x.std(ddof=1) > 0:
        if n_trials > 1:
            v = sr_variance if sr_variance is not None else 1.0 / n
            out["prob_edge_real"] = risk.deflated_sharpe(x, n_trials, v)
        else:
            out["prob_edge_real"] = risk.probabilistic_sharpe(x)
    out["enough_trades"] = n >= 30
    return out


def vol_scaled_notional(base_notional: float, close, interval: str = "4h",
                        target_vol: float = 0.60, lookback: int = 60,
                        min_notional: float = 5.0, max_scale: float = 1.5) -> dict:
    """Suggest a trade size that shrinks when the market is wild (vol targeting).

    notional = base * min(target_vol / realised_vol, max_scale), using EWMA vol of the
    last `lookback` bars annualised for 24/7 trading. Returns the suggestion and
    whether it falls below the exchange minimum. Analysis only: it does not change
    any bot's size.
    """
    r = log_returns(close)[-lookback:]
    ann = float(risk.ewma_vol(r)[-1] * math.sqrt(periods_for(interval)))
    scale = min(target_vol / ann, max_scale) if ann > 0 else max_scale
    sug = base_notional * scale
    return {"realised_vol_annual": ann, "scale": scale, "suggested_notional": sug,
            "below_min_notional": sug < min_notional}
