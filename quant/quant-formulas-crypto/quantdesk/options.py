"""Desk 02 - Options: pricing, greeks, implied volatility."""
from __future__ import annotations

import math

from scipy.optimize import brentq
from scipy.stats import norm


def _d1_d2(S, K, T, r, sigma, q=0.0):
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    return d1, d1 - sigma * math.sqrt(T)


def bs_price(S: float, K: float, T: float, r: float, sigma: float,
             kind: str = "call", q: float = 0.0) -> float:
    """Black-Scholes-Merton (1973) price of a European option.

    C = S e^{-qT} N(d1) - K e^{-rT} N(d2)
    P = K e^{-rT} N(-d2) - S e^{-qT} N(-d1)
    """
    if T <= 0:
        return max(S - K, 0.0) if kind == "call" else max(K - S, 0.0)
    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    if kind == "call":
        return S * math.exp(-q * T) * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    if kind == "put":
        return K * math.exp(-r * T) * norm.cdf(-d2) - S * math.exp(-q * T) * norm.cdf(-d1)
    raise ValueError("kind must be 'call' or 'put'")


def bs_greeks(S, K, T, r, sigma, kind="call", q=0.0) -> dict:
    """Delta, gamma, vega (per 1.00 vol), theta (per year), rho."""
    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    pdf, sqT = norm.pdf(d1), math.sqrt(T)
    dq, dr = math.exp(-q * T), math.exp(-r * T)
    gamma = dq * pdf / (S * sigma * sqT)
    vega = S * dq * pdf * sqT
    if kind == "call":
        delta = dq * norm.cdf(d1)
        theta = -S * dq * pdf * sigma / (2 * sqT) - r * K * dr * norm.cdf(d2) + q * S * dq * norm.cdf(d1)
        rho = K * T * dr * norm.cdf(d2)
    else:
        delta = dq * (norm.cdf(d1) - 1)
        theta = -S * dq * pdf * sigma / (2 * sqT) + r * K * dr * norm.cdf(-d2) - q * S * dq * norm.cdf(-d1)
        rho = -K * T * dr * norm.cdf(-d2)
    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}


def implied_vol(price: float, S, K, T, r, kind="call", q=0.0,
                lo: float = 1e-6, hi: float = 5.0) -> float:
    """Invert Black-Scholes: find sigma such that bs_price(sigma) = price."""
    return brentq(lambda s: bs_price(S, K, T, r, s, kind, q) - price, lo, hi, xtol=1e-10)


def binomial_crr(S, K, T, r, sigma, steps=500, kind="put", american=True) -> float:
    """Cox-Ross-Rubinstein (1979) tree. Handles early exercise.

    u = e^{sigma sqrt(dt)}, d = 1/u, p = (e^{r dt} - d) / (u - d)
    """
    dt = T / steps
    u = math.exp(sigma * math.sqrt(dt))
    d = 1 / u
    disc = math.exp(-r * dt)
    p = (math.exp(r * dt) - d) / (u - d)
    payoff = (lambda s: max(s - K, 0.0)) if kind == "call" else (lambda s: max(K - s, 0.0))
    values = [payoff(S * u**j * d**(steps - j)) for j in range(steps + 1)]
    for i in range(steps - 1, -1, -1):
        for j in range(i + 1):
            cont = disc * (p * values[j + 1] + (1 - p) * values[j])
            values[j] = max(cont, payoff(S * u**j * d**(i - j))) if american else cont
    return values[0]


def put_call_parity_gap(call, put, S, K, T, r, q=0.0) -> float:
    """C - P - (S e^{-qT} - K e^{-rT}). Non-zero = mispricing (before costs)."""
    return call - put - (S * math.exp(-q * T) - K * math.exp(-r * T))
