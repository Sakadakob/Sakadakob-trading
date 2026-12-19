import math

import numpy as np
import pytest

from quantdesk import (execution as ex, market_making as mm, options as op, portfolio as pf,
                       risk as rk, sizing as sz, stat_arb as sa, volatility as vo)

rng = np.random.default_rng(7)


# ---------- sizing ----------
def test_kelly_binary_coin():
    assert sz.kelly_binary(0.6, 1) == pytest.approx(0.2)


def test_kelly_binary_no_edge_is_negative():
    assert sz.kelly_binary(0.4, 1) < 0


def test_kelly_continuous():
    assert sz.kelly_continuous(0.10, 0.02, 0.20) == pytest.approx(2.0)


def test_kelly_maximises_growth():
    f = sz.kelly_continuous(0.10, 0.02, 0.20)
    g = sz.kelly_growth_rate(f, 0.10, 0.02, 0.20)
    assert g > sz.kelly_growth_rate(f * 0.9, 0.10, 0.02, 0.20)
    assert g > sz.kelly_growth_rate(f * 1.1, 0.10, 0.02, 0.20)


def test_half_kelly_keeps_75pct_of_excess_growth():
    f = sz.kelly_continuous(0.10, 0.02, 0.20)
    full = sz.kelly_growth_rate(f, 0.10, 0.02, 0.20) - 0.02
    half = sz.kelly_growth_rate(sz.fractional_kelly(f), 0.10, 0.02, 0.20) - 0.02
    assert half / full == pytest.approx(0.75)


def test_vol_target():
    r = rng.normal(0, 0.20 / math.sqrt(365), 5000)
    assert sz.vol_target_weight(r, 0.10) == pytest.approx(0.5, rel=0.05)


# ---------- options ----------
def test_bs_textbook_call():
    assert op.bs_price(100, 100, 1, 0.05, 0.2) == pytest.approx(10.4506, abs=1e-4)


def test_put_call_parity_holds():
    c = op.bs_price(100, 95, 0.5, 0.03, 0.25, "call")
    p = op.bs_price(100, 95, 0.5, 0.03, 0.25, "put")
    assert op.put_call_parity_gap(c, p, 100, 95, 0.5, 0.03) == pytest.approx(0, abs=1e-10)


def test_implied_vol_roundtrip():
    price = op.bs_price(100, 110, 0.75, 0.02, 0.31, "put")
    assert op.implied_vol(price, 100, 110, 0.75, 0.02, "put") == pytest.approx(0.31, abs=1e-8)


def test_greeks_match_finite_differences():
    g = op.bs_greeks(100, 100, 1, 0.05, 0.2)
    h = 1e-4
    d = (op.bs_price(100 + h, 100, 1, 0.05, 0.2) - op.bs_price(100 - h, 100, 1, 0.05, 0.2)) / (2 * h)
    v = (op.bs_price(100, 100, 1, 0.05, 0.2 + h) - op.bs_price(100, 100, 1, 0.05, 0.2 - h)) / (2 * h)
    assert g["delta"] == pytest.approx(d, abs=1e-6)
    assert g["vega"] == pytest.approx(v, abs=1e-4)


def test_binomial_converges_to_bs():
    tree = op.binomial_crr(100, 100, 1, 0.05, 0.2, steps=800, kind="call", american=False)
    assert tree == pytest.approx(op.bs_price(100, 100, 1, 0.05, 0.2), abs=0.02)


def test_american_put_worth_more_than_european():
    am = op.binomial_crr(100, 110, 1, 0.08, 0.2, steps=400, kind="put", american=True)
    eu = op.bs_price(100, 110, 1, 0.08, 0.2, "put")
    assert am > eu


# ---------- risk ----------
def test_max_drawdown_simple():
    assert rk.max_drawdown([0.10, -0.50, 0.20]) == pytest.approx(-0.5)


def test_sharpe_of_known_series():
    r = rng.normal(0.001, 0.01, 200_000)
    assert rk.sharpe(r) == pytest.approx(0.1 * math.sqrt(365), rel=0.05)


def test_var_and_cvar_gaussian():
    r = rng.normal(0, 0.01, 200_000)
    assert rk.var_historical(r, 0.05) == pytest.approx(0.01645, rel=0.02)
    assert rk.var_parametric(r, 0.05) == pytest.approx(0.01645, rel=0.02)
    assert rk.cvar(r, 0.05) == pytest.approx(0.02063, rel=0.02)
    assert rk.cvar(r) > rk.var_historical(r)


def test_sortino_above_sharpe_for_positive_drift():
    r = rng.normal(0.001, 0.01, 10_000)
    assert rk.sortino(r) > rk.sharpe(r)


def test_psr_half_when_benchmark_equals_sharpe():
    r = rng.normal(0.001, 0.01, 1000)
    sr = r.mean() / r.std(ddof=1)
    assert rk.probabilistic_sharpe(r, sr) == pytest.approx(0.5)


def test_deflated_sharpe_punishes_many_trials():
    r = rng.normal(0.0008, 0.01, 750)
    one = rk.deflated_sharpe(r, 1, 0.002)
    many = rk.deflated_sharpe(r, 1000, 0.002)
    assert many < one


def test_ewma_tracks_vol():
    r = rng.normal(0, 0.02, 3000)
    assert rk.ewma_vol(r)[-500:].mean() == pytest.approx(0.02, rel=0.1)


# ---------- volatility ----------
def _ohlc(n=4000, sigma=0.2):
    s = sigma / math.sqrt(365)
    o, h, l, c = [], [], [], []
    for _ in range(n):
        path = np.cumsum(rng.normal(0, s / math.sqrt(390), 390))
        o.append(1.0); c.append(math.exp(path[-1]))
        h.append(math.exp(max(0, path.max()))); l.append(math.exp(min(0, path.min())))
    return map(np.array, (o, h, l, c))


def test_range_estimators_recover_vol():
    o, h, l, c = _ohlc()
    assert vo.parkinson_vol(h, l) == pytest.approx(0.2, rel=0.08)
    assert vo.garman_klass_vol(o, h, l, c) == pytest.approx(0.2, rel=0.08)


def test_garch_forecast_reverts_to_long_run():
    w, a, b = 1e-6, 0.08, 0.9
    f = vo.garch11_forecast(4e-4, w, a, b, 2000)
    assert f[0] == pytest.approx(4e-4)
    assert f[-1] == pytest.approx(w / (1 - a - b), rel=1e-6)


def test_garch_filter_shape():
    r = rng.normal(0, 0.01, 100)
    assert len(vo.garch11_filter(r, 1e-6, 0.05, 0.9)) == 101


# ---------- market making ----------
def test_as_flat_inventory_quotes_around_mid():
    bid, ask = mm.as_quotes(100, 0, 0.1, 2, 1, 1.5)
    assert (bid + ask) / 2 == pytest.approx(100)


def test_as_long_inventory_skews_down():
    assert mm.as_reservation_price(100, 10, 0.1, 2, 1) < 100


def test_roll_recovers_spread():
    true = rng.normal(0, 0.01, 100_000).cumsum() + 100
    trades = true + 0.05 * rng.choice([-1, 1], len(true))
    assert mm.roll_spread(trades) == pytest.approx(0.10, rel=0.1)


def test_kyle_lambda_recovers_slope():
    q = rng.normal(0, 1000, 20_000)
    dp = 2e-4 * q + rng.normal(0, 0.05, len(q))
    assert mm.kyle_lambda(dp, q) == pytest.approx(2e-4, rel=0.05)


def test_microprice_leans_to_thin_side():
    assert mm.microprice(99, 101, 900, 100) > 100


# ---------- execution ----------
def test_almgren_chriss_endpoints_and_frontloading():
    x = ex.almgren_chriss_trajectory(1e6, 10, 1.0, 0.3, 1e-6, 1e-5)
    assert x[0] == pytest.approx(1e6) and x[-1] == pytest.approx(0, abs=1e-6)
    assert np.all(np.diff(x) < 0)
    assert x[5] < 5e5  # risk-averse trader sells faster than TWAP


def test_almgren_chriss_zero_risk_aversion_is_twap():
    x = ex.almgren_chriss_trajectory(1000, 4, 1.0, 0.3, 1e-6, 0.0)
    assert np.allclose(x, [1000, 750, 500, 250, 0])


def test_sqrt_impact():
    assert ex.sqrt_impact(1e5, 1e7, 0.02) == pytest.approx(0.002)


def test_shortfall():
    assert ex.implementation_shortfall_bps(100, [100.1, 100.3], [1, 1]) == pytest.approx(20)


# ---------- stat arb ----------
def _ou(n=20_000, theta=0.05, sigma=1.0):
    s = np.zeros(n)
    for t in range(1, n):
        s[t] = s[t - 1] - theta * s[t - 1] + sigma * rng.normal()
    return s


def test_half_life_of_ou():
    assert sa.ou_half_life(_ou()) == pytest.approx(-math.log(2) / math.log(0.95), rel=0.1)


def test_hurst_random_walk_vs_mean_reverting():
    rw = rng.normal(0, 1, 20_000).cumsum()
    assert sa.hurst_exponent(rw) == pytest.approx(0.5, abs=0.07)
    assert sa.hurst_exponent(_ou(theta=0.2)) < 0.3


def test_ols_hedge_ratio():
    x = rng.normal(0, 1, 5000).cumsum() + 100
    y = 3 + 1.7 * x + rng.normal(0, 0.5, len(x))
    a, b = sa.hedge_ratio_ols(y, x)
    assert b == pytest.approx(1.7, abs=0.01)


def test_kalman_finds_constant_beta():
    x = rng.normal(0, 1, 3000).cumsum() + 50
    y = 1.3 * x + rng.normal(0, 0.1, len(x))
    assert sa.kalman_hedge_ratio(y, x)[-1, 0] == pytest.approx(1.3, abs=0.05)


def test_zscore_last_point():
    z = sa.zscore([1, 1, 1, 1, 5], 5)
    assert np.isnan(z[0]) and z[-1] > 1.5


def test_tsmom_sign():
    up = np.exp(np.cumsum(rng.normal(0.002, 0.01, 400)))
    assert sa.tsmom_signal(up) > 0
    assert sa.tsmom_signal(1 / up) < 0


# ---------- portfolio ----------
COV = np.array([[0.04, 0.006, 0.002], [0.006, 0.09, 0.009], [0.002, 0.009, 0.0225]])


def test_min_variance_beats_equal_weight():
    w = pf.min_variance(COV)
    eq = np.full(3, 1 / 3)
    assert w.sum() == pytest.approx(1)
    assert w @ COV @ w < eq @ COV @ eq


def test_risk_parity_equal_contributions():
    w = pf.risk_parity(COV)
    assert np.allclose(pf.risk_contributions(w, COV), 1 / 3, atol=1e-6)
    assert np.all(w > 0)


def test_max_sharpe_is_best_sharpe():
    mu = np.array([0.08, 0.12, 0.06])
    w = pf.max_sharpe(mu, COV)
    sr = lambda v: v @ mu / math.sqrt(v @ COV @ v)
    for _ in range(200):
        v = rng.dirichlet(np.ones(3))
        assert sr(w) >= sr(v) - 1e-12


def test_black_litterman_no_confidence_returns_prior():
    wm = np.array([0.5, 0.3, 0.2])
    mu = pf.black_litterman(COV, wm, P=[[1, -1, 0]], Q=[0.05], omega=np.array([[1e9]]))
    assert np.allclose(mu, pf.implied_returns(COV, wm), atol=1e-8)


def test_black_litterman_view_moves_returns():
    wm = np.array([0.5, 0.3, 0.2])
    prior = pf.implied_returns(COV, wm)
    mu = pf.black_litterman(COV, wm, P=[[1, -1, 0]], Q=[0.10])
    assert (mu[0] - mu[1]) > (prior[0] - prior[1])


# ---------- crypto edition ----------
from quantdesk import crypto as cx


def test_periods_for_intervals():
    assert cx.periods_for("1d") == 365
    assert cx.periods_for("4h") == 2190
    assert cx.periods_for("15m") == 35040
    with pytest.raises(ValueError):
        cx.periods_for("4x")


def test_parse_klines_shape():
    rows = [[1, "10", "12", "9", "11", "5", 2, "0", 0, "0", "0", "0"],
            [2, "11", "13", "10", "12", "6", 3, "0", 0, "0", "0", "0"]]
    k = cx.parse_klines(rows)
    assert k["close"].tolist() == [11.0, 12.0] and k["open_time"].dtype == np.int64


def test_trade_stats_known_values():
    s = cx.trade_stats([2, 2, -1, -1, 2, -1, 2, -1, 2, -1])  # 50% win, payoff 2
    assert s["win_rate"] == pytest.approx(0.5)
    assert s["payoff_b"] == pytest.approx(2.0)
    assert s["kelly"] == pytest.approx(0.25)
    assert s["profit_factor"] == pytest.approx(2.0)
    assert 0.5 < s["prob_edge_real"] < 1 and not s["enough_trades"]


def test_trade_stats_fees_kill_edge():
    s = cx.trade_stats([0.1, -0.1] * 20, fee_per_trade=0.05)
    assert s["expectancy"] < 0 and s["prob_edge_real"] < 0.5


def test_vol_scaled_notional_shrinks_in_wild_market():
    calm = np.exp(np.cumsum(rng.normal(0, 0.005, 200)))
    wild = np.exp(np.cumsum(rng.normal(0, 0.03, 200)))
    a = cx.vol_scaled_notional(25, calm, "4h")
    b = cx.vol_scaled_notional(25, wild, "4h")
    assert b["suggested_notional"] < a["suggested_notional"]
    assert a["scale"] <= 1.5


def test_max_sharpe_no_sign_flip():
    cov = np.array([[0.04, 0.01], [0.01, 0.09]])
    w = pf.max_sharpe([-0.05, 0.02], cov)
    assert w[0] < 0 and w[1] > 0  # short the loser, long the winner (upstream flipped these)
    lo = pf.max_sharpe([-0.05, 0.02], cov, long_only=True)
    assert lo == pytest.approx([0, 1], abs=1e-6)
    assert pf.max_sharpe([-0.05, -0.02], cov, long_only=True).sum() == 0


def test_default_annualisation_is_365():
    r = rng.normal(0.001, 0.01, 200_000)
    assert rk.sharpe(r) == pytest.approx(0.1 * math.sqrt(365), rel=0.05)
