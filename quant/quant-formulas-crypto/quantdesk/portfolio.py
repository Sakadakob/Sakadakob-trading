"""Desk 08 - Portfolio construction: from signals to weights."""
from __future__ import annotations

import numpy as np
from scipy.optimize import minimize


def min_variance(cov) -> np.ndarray:
    """Global minimum variance: w = S^-1 1 / (1' S^-1 1). Fully invested, shorts allowed."""
    S = np.asarray(cov, float)
    w = np.linalg.solve(S, np.ones(len(S)))
    return w / w.sum()


def max_sharpe(mu, cov, rf: float = 0.0, long_only: bool = False) -> np.ndarray:
    """Tangency portfolio (Markowitz 1952 / Tobin 1958): w ~ S^-1 (mu - rf).

    Crypto fix: the upstream version divided by sum(w), which flips every sign when
    sum(w) < 0 (e.g. most assets have negative expected excess return) and goes long
    the losers. We divide by |sum(w)| so direction is kept. long_only=True (spot
    accounts can't short) solves the constrained problem numerically instead.
    """
    S = np.asarray(cov, float)
    ex = np.asarray(mu, float) - rf
    if long_only:
        if np.all(ex <= 0):
            return np.zeros(len(ex))  # nothing beats cash: hold nothing
        n = len(ex)
        res = minimize(lambda w: -(w @ ex) / np.sqrt(w @ S @ w), x0=np.full(n, 1 / n),
                       bounds=[(0, 1)] * n, method="SLSQP",
                       constraints=[{"type": "eq", "fun": lambda w: w.sum() - 1}])
        w = np.clip(res.x, 0, None)
        return w / w.sum()
    w = np.linalg.solve(S, ex)
    tot = w.sum()
    if abs(tot) < 1e-12:
        raise ValueError("tangency weights sum to ~0: no fully-invested max-Sharpe portfolio")
    return w / abs(tot)


def risk_contributions(w, cov) -> np.ndarray:
    """Share of portfolio variance from each asset: w_i (S w)_i / w' S w."""
    w, S = np.asarray(w, float), np.asarray(cov, float)
    m = S @ w
    return w * m / (w @ m)


def risk_parity(cov, budget=None) -> np.ndarray:
    """Equal (or budgeted) risk contribution, long-only (Maillard, Roncalli, Teiletche 2010).

    Solves min 0.5 y'Sy - sum b_i ln y_i, then w = y / sum(y).
    """
    S = np.asarray(cov, float)
    n = len(S)
    b = np.full(n, 1 / n) if budget is None else np.asarray(budget, float)
    res = minimize(lambda y: 0.5 * y @ S @ y - b @ np.log(y),
                   x0=np.full(n, 1 / n), jac=lambda y: S @ y - b / y,
                   bounds=[(1e-10, None)] * n, method="L-BFGS-B",
                   options={"ftol": 1e-14, "gtol": 1e-12})
    return res.x / res.x.sum()


def black_litterman(cov, market_weights, P, Q, omega=None, delta: float = 2.5,
                    tau: float = 0.05) -> np.ndarray:
    """Black-Litterman (1992) posterior expected returns.

    pi = delta S w_mkt  (what the market implies)
    mu = [(tS)^-1 + P' W^-1 P]^-1 [(tS)^-1 pi + P' W^-1 Q]
    P = view matrix (k x n), Q = view returns (k). omega defaults to diag(P tS P').
    """
    S = np.asarray(cov, float)
    P = np.atleast_2d(np.asarray(P, float))
    Q = np.asarray(Q, float)
    pi = delta * S @ np.asarray(market_weights, float)
    tS = tau * S
    if omega is None:
        omega = np.diag(np.diag(P @ tS @ P.T))
    inv_tS = np.linalg.inv(tS)
    inv_om = np.linalg.inv(omega)
    A = inv_tS + P.T @ inv_om @ P
    return np.linalg.solve(A, inv_tS @ pi + P.T @ inv_om @ Q)


def implied_returns(cov, market_weights, delta: float = 2.5) -> np.ndarray:
    """Reverse optimisation: pi = delta S w_mkt."""
    return delta * np.asarray(cov, float) @ np.asarray(market_weights, float)
