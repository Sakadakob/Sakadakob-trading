"""Desk 04 - Volatility: measure it and forecast it."""
from __future__ import annotations

import math

import numpy as np


def parkinson_vol(high, low, periods: int = 365) -> float:
    """Parkinson (1980) range estimator: sigma^2 = mean(ln(H/L)^2) / (4 ln 2).

    About 5x more efficient than close-to-close on the same number of days.
    """
    hl = np.log(np.asarray(high, float) / np.asarray(low, float))
    return float(math.sqrt(periods * np.mean(hl**2) / (4 * math.log(2))))


def garman_klass_vol(open_, high, low, close, periods: int = 365) -> float:
    """Garman-Klass (1980): 0.5 ln(H/L)^2 - (2 ln2 - 1) ln(C/O)^2."""
    o, h, l, c = (np.asarray(x, float) for x in (open_, high, low, close))
    v = 0.5 * np.log(h / l) ** 2 - (2 * math.log(2) - 1) * np.log(c / o) ** 2
    return float(math.sqrt(periods * v.mean()))


def garch11_filter(returns, omega: float, alpha: float, beta: float) -> np.ndarray:
    """GARCH(1,1) (Bollerslev, 1986): sigma^2_t = w + a r^2_{t-1} + b sigma^2_{t-1}.

    Returns the conditional variance path; last element is the 1-step forecast.
    """
    if alpha + beta >= 1:
        raise ValueError("need alpha + beta < 1 (stationary)")
    r = np.asarray(returns, float)
    var = np.empty(len(r) + 1)
    var[0] = omega / (1 - alpha - beta)
    for t in range(len(r)):
        var[t + 1] = omega + alpha * r[t] ** 2 + beta * var[t]
    return var


def garch11_forecast(next_var: float, omega: float, alpha: float, beta: float,
                     horizon: int) -> np.ndarray:
    """h-step variance forecasts: V_L + (a + b)^(h-1) (sigma^2_{t+1} - V_L)."""
    vl = omega / (1 - alpha - beta)
    h = np.arange(1, horizon + 1)
    return vl + (alpha + beta) ** (h - 1) * (next_var - vl)


def variance_risk_premium(implied_vol: float, realised_vol: float) -> float:
    """VRP = implied^2 - realised^2. Positive on average: option sellers get paid."""
    return implied_vol**2 - realised_vol**2
