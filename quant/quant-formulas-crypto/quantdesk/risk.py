"""Desk 03 - Risk: how bad can it get, and is the Sharpe real."""
from __future__ import annotations

import numpy as np
from scipy.stats import kurtosis, norm, skew

EULER_GAMMA = 0.5772156649015329


def sharpe(returns, rf: float = 0.0, periods: int = 365) -> float:
    """Annualised Sharpe ratio: sqrt(periods) * mean(r - rf) / std(r - rf)."""
    ex = np.asarray(returns, dtype=float) - rf / periods
    return float(np.sqrt(periods) * ex.mean() / ex.std(ddof=1))


def sortino(returns, target: float = 0.0, periods: int = 365) -> float:
    """Like Sharpe, but only downside deviation is punished."""
    r = np.asarray(returns, dtype=float) - target
    downside = np.sqrt(np.mean(np.minimum(r, 0.0) ** 2))
    return float(np.sqrt(periods) * r.mean() / downside)


def max_drawdown(returns) -> float:
    """Worst peak-to-trough loss of the compounded equity curve (negative number)."""
    equity = np.cumprod(1 + np.asarray(returns, dtype=float))
    peak = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    return float((equity / peak - 1).min())


def calmar(returns, periods: int = 365) -> float:
    """CAGR / |max drawdown|."""
    r = np.asarray(returns, dtype=float)
    cagr = np.prod(1 + r) ** (periods / len(r)) - 1
    return float(cagr / abs(max_drawdown(r)))


def var_historical(returns, alpha: float = 0.05) -> float:
    """Historical VaR: loss not exceeded with prob 1 - alpha (positive number)."""
    return float(-np.quantile(np.asarray(returns, dtype=float), alpha))


def var_parametric(returns, alpha: float = 0.05) -> float:
    """Gaussian VaR: -(mu + sigma * z_alpha)."""
    r = np.asarray(returns, dtype=float)
    return float(-(r.mean() + r.std(ddof=1) * norm.ppf(alpha)))


def cvar(returns, alpha: float = 0.05) -> float:
    """Expected shortfall: average loss in the worst alpha tail."""
    r = np.asarray(returns, dtype=float)
    q = np.quantile(r, alpha)
    return float(-r[r <= q].mean())


def ewma_vol(returns, lam: float = 0.94) -> np.ndarray:
    """RiskMetrics (1996): sigma^2_t = lam sigma^2_{t-1} + (1 - lam) r^2_{t-1}."""
    r = np.asarray(returns, dtype=float)
    var = np.empty_like(r)
    var[0] = r[: min(20, len(r))].var()
    for t in range(1, len(r)):
        var[t] = lam * var[t - 1] + (1 - lam) * r[t - 1] ** 2
    return np.sqrt(var)


def probabilistic_sharpe(returns, sr_benchmark: float = 0.0) -> float:
    """PSR (Bailey & Lopez de Prado, 2012): P(true SR > benchmark SR).

    PSR = Phi( (SR - SR*) sqrt(n - 1) / sqrt(1 - g3 SR + (g4 - 1)/4 SR^2) )
    SR and SR* are per-period (not annualised). g3 = skew, g4 = kurtosis.
    """
    r = np.asarray(returns, dtype=float)
    n = len(r)
    sr = r.mean() / r.std(ddof=1)
    g3, g4 = skew(r), kurtosis(r, fisher=False)
    denom = np.sqrt(1 - g3 * sr + (g4 - 1) / 4 * sr**2)
    return float(norm.cdf((sr - sr_benchmark) * np.sqrt(n - 1) / denom))


def expected_max_sharpe(n_trials: int, sr_variance: float) -> float:
    """Expected best Sharpe out of N tries when the true Sharpe is zero.

    E[max SR] ~ sqrt(V) * ((1 - g) Phi^-1(1 - 1/N) + g Phi^-1(1 - 1/(N e)))
    """
    if n_trials < 2:
        return 0.0
    return float(np.sqrt(sr_variance) * (
        (1 - EULER_GAMMA) * norm.ppf(1 - 1 / n_trials)
        + EULER_GAMMA * norm.ppf(1 - 1 / (n_trials * np.e))))


def deflated_sharpe(returns, n_trials: int, sr_variance: float) -> float:
    """DSR (Bailey & Lopez de Prado, 2014): PSR against the best-of-N luck benchmark.

    Use it when you tested many strategies and kept the best one.
    `sr_variance` = variance of per-period Sharpe ratios across the trials.
    """
    return probabilistic_sharpe(returns, expected_max_sharpe(n_trials, sr_variance))
