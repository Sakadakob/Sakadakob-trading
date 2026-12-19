"""Desk 06 - Execution: trade big without moving the price against yourself."""
from __future__ import annotations

import math

import numpy as np


def almgren_chriss_trajectory(shares: float, n_slices: int, horizon: float,
                              sigma: float, eta: float, risk_aversion: float) -> np.ndarray:
    """Almgren-Chriss (2000) optimal liquidation path (continuous-time form).

    x(t) = X sinh(kappa (T - t)) / sinh(kappa T),   kappa = sqrt(lambda sigma^2 / eta)
    eta = temporary impact coefficient. risk_aversion -> 0 gives a straight line (TWAP).
    Returns holdings at t_0..t_N (N + 1 points, starts at X, ends at 0).
    """
    t = np.linspace(0, horizon, n_slices + 1)
    kappa = math.sqrt(risk_aversion * sigma**2 / eta)
    if kappa * horizon < 1e-8:
        return shares * (1 - t / horizon)
    return shares * np.sinh(kappa * (horizon - t)) / math.sinh(kappa * horizon)


def sqrt_impact(order_size: float, daily_volume: float, daily_vol: float,
                y: float = 1.0) -> float:
    """Square-root law of market impact: I = Y * sigma_daily * sqrt(Q / V).

    Y is ~1 empirically (Torre 1997; Bouchaud et al.). Returns impact as a fraction of price.
    """
    return y * daily_vol * math.sqrt(order_size / daily_volume)


def vwap(prices, volumes) -> float:
    """Volume-weighted average price."""
    p, v = np.asarray(prices, float), np.asarray(volumes, float)
    return float(p @ v / v.sum())


def implementation_shortfall_bps(decision_price: float, fill_prices, fill_sizes,
                                 side: int = 1) -> float:
    """Perold (1988) shortfall in basis points. side = +1 buy, -1 sell.

    Positive = you paid more (buy) or received less (sell) than the decision price.
    """
    avg = vwap(fill_prices, fill_sizes)
    return float(side * (avg - decision_price) / decision_price * 1e4)
