"""Desk 01 - Position sizing: how much to bet."""
from __future__ import annotations

import numpy as np


def kelly_binary(p: float, b: float) -> float:
    """Kelly fraction for a bet that wins `b` per 1 staked with probability `p`.

    f* = p - (1 - p) / b      (Kelly, 1956)
    Negative result = no edge, don't bet.
    """
    if not 0 <= p <= 1 or b <= 0:
        raise ValueError("need 0 <= p <= 1 and b > 0")
    return p - (1 - p) / b


def kelly_continuous(mu: float, r: float, sigma: float) -> float:
    """Kelly leverage for a continuously traded asset (Merton / Thorp).

    f* = (mu - r) / sigma^2
    mu, r, sigma are annualised.
    """
    if sigma <= 0:
        raise ValueError("sigma must be > 0")
    return (mu - r) / sigma**2


def fractional_kelly(full_kelly: float, fraction: float = 0.5) -> float:
    """Half-Kelly keeps ~75% of the growth with ~half the volatility."""
    return full_kelly * fraction


def kelly_growth_rate(f: float, mu: float, r: float, sigma: float) -> float:
    """Expected log-growth at leverage f:  g(f) = r + f(mu - r) - f^2 sigma^2 / 2."""
    return r + f * (mu - r) - 0.5 * f**2 * sigma**2


def vol_target_weight(returns, target_vol: float = 0.10, periods: int = 365,
                      max_leverage: float = 3.0) -> float:
    """Volatility targeting: w = sigma_target / sigma_realised (capped)."""
    r = np.asarray(returns, dtype=float)
    realised = r.std(ddof=1) * np.sqrt(periods)
    if realised == 0:
        return max_leverage
    return float(min(target_vol / realised, max_leverage))
