"""Desk 07 - Statistical arbitrage: pairs, mean reversion, regimes."""
from __future__ import annotations

import math

import numpy as np


def hedge_ratio_ols(y, x) -> tuple[float, float]:
    """Engle-Granger step 1: y = alpha + beta x + e. Returns (alpha, beta)."""
    y, x = np.asarray(y, float), np.asarray(x, float)
    beta, alpha = np.polyfit(x, y, 1)
    return float(alpha), float(beta)


def zscore(series, window: int) -> np.ndarray:
    """Rolling z = (x - mean) / std. First window-1 values are nan."""
    s = np.asarray(series, float)
    out = np.full(len(s), np.nan)
    for i in range(window - 1, len(s)):
        w = s[i - window + 1: i + 1]
        sd = w.std(ddof=1)
        out[i] = (s[i] - w.mean()) / sd if sd > 0 else 0.0
    return out


def ou_half_life(spread) -> float:
    """Half-life of mean reversion for an Ornstein-Uhlenbeck-like spread.

    Regress dS_t = a + b S_{t-1}; half-life = -ln 2 / ln(1 + b). inf if b >= 0.
    """
    s = np.asarray(spread, float)
    b, _ = np.polyfit(s[:-1], np.diff(s), 1)
    if b >= 0:
        return float("inf")
    return float(-math.log(2) / math.log(1 + b))


def hurst_exponent(log_prices, max_lag: int = 100) -> float:
    """Hurst exponent from std of lagged differences: std(x_{t+k} - x_t) ~ k^H.

    H < 0.5 mean-reverting, H ~ 0.5 random walk, H > 0.5 trending.
    """
    x = np.asarray(log_prices, float)
    lags = np.arange(2, max_lag)
    tau = [np.std(x[k:] - x[:-k]) for k in lags]
    return float(np.polyfit(np.log(lags), np.log(tau), 1)[0])


def kalman_hedge_ratio(y, x, delta: float = 1e-4, obs_var: float = 1e-3) -> np.ndarray:
    """Time-varying hedge ratio with a Kalman filter.

    State: [beta, alpha] follows a random walk. Observation: y_t = beta_t x_t + alpha_t + e.
    delta controls how fast beta is allowed to drift. Returns array (n, 2).
    """
    y, x = np.asarray(y, float), np.asarray(x, float)
    n = len(y)
    theta = np.zeros(2)
    P = np.eye(2)
    Q = delta / (1 - delta) * np.eye(2)
    out = np.empty((n, 2))
    for t in range(n):
        P = P + Q
        H = np.array([x[t], 1.0])
        err = y[t] - H @ theta
        S = H @ P @ H + obs_var
        K = P @ H / S
        theta = theta + K * err
        P = P - np.outer(K, H) @ P
        out[t] = theta
    return out


def tsmom_signal(prices, lookback: int = 365, vol_window: int = 60,
                 target_vol: float = 0.40, periods: int = 365) -> float:
    """Time-series momentum (Moskowitz, Ooi & Pedersen, 2012).

    position = sign(past 12m return) * target_vol / sigma_annual
    """
    p = np.asarray(prices, float)
    past = p[-1] / p[-1 - lookback] - 1
    r = np.diff(np.log(p[-vol_window - 1:]))
    sigma = r.std(ddof=1) * math.sqrt(periods)
    return float(np.sign(past) * target_vol / sigma)
