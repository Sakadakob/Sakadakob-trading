"""Desk 05 - Market making & microstructure: quoting, spreads, price impact."""
from __future__ import annotations

import math

import numpy as np


def as_reservation_price(mid: float, inventory: float, gamma: float,
                         sigma: float, time_left: float) -> float:
    """Avellaneda-Stoikov (2008) reservation price.

    r = s - q * gamma * sigma^2 * (T - t)
    Long inventory -> quote lower to get rid of it.
    """
    return mid - inventory * gamma * sigma**2 * time_left


def as_optimal_spread(gamma: float, sigma: float, time_left: float, k: float) -> float:
    """Avellaneda-Stoikov total bid-ask spread.

    delta_a + delta_b = gamma sigma^2 (T - t) + (2 / gamma) ln(1 + gamma / k)
    k = how fast order-arrival intensity decays with distance from mid.
    """
    return gamma * sigma**2 * time_left + (2 / gamma) * math.log(1 + gamma / k)


def as_quotes(mid, inventory, gamma, sigma, time_left, k) -> tuple[float, float]:
    """(bid, ask) centred on the reservation price."""
    r = as_reservation_price(mid, inventory, gamma, sigma, time_left)
    half = as_optimal_spread(gamma, sigma, time_left, k) / 2
    return r - half, r + half


def roll_spread(prices) -> float:
    """Roll (1984): effective spread from trade prices alone.

    spread = 2 sqrt(-cov(dP_t, dP_{t-1})). Returns nan if covariance is positive.
    """
    dp = np.diff(np.asarray(prices, float))
    c = np.cov(dp[1:], dp[:-1])[0, 1]
    return float(2 * math.sqrt(-c)) if c < 0 else float("nan")


def kyle_lambda(price_changes, signed_volume) -> float:
    """Kyle (1985) lambda: price move per unit of net order flow (OLS slope).

    dP = lambda * signed_volume + e. Bigger lambda = thinner, more informed market.
    """
    x = np.asarray(signed_volume, float)
    y = np.asarray(price_changes, float)
    x = x - x.mean()
    return float(x @ (y - y.mean()) / (x @ x))


def microprice(bid: float, ask: float, bid_size: float, ask_size: float) -> float:
    """Size-weighted mid: leans toward the side about to be eaten.

    micro = (bid * Q_ask + ask * Q_bid) / (Q_bid + Q_ask)
    """
    return (bid * ask_size + ask * bid_size) / (bid_size + ask_size)


def order_book_imbalance(bid_size: float, ask_size: float) -> float:
    """(Q_bid - Q_ask) / (Q_bid + Q_ask), in [-1, 1]."""
    return (bid_size - ask_size) / (bid_size + ask_size)
