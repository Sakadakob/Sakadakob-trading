---
name: quant-formulas-crypto
description: Tested quant formulas (quantdesk, crypto edition) for Sakada's Binance bots. Use to judge whether a bot's results are a real edge or luck, size trades by volatility or Kelly, measure risk (Sharpe, drawdown, VaR, CVaR), forecast volatility (EWMA, GARCH, Parkinson), check trend vs mean-reversion (Hurst), or build BTC/ETH/PAXG weights. Analysis only, never places orders.
---

# Quant formulas, crypto edition

Use the `quantdesk` package instead of re-deriving formulas. It is an adapted copy of
DipperPol/quant-formulas-trading (MIT): every function is tested against a textbook
value or a simulation (49 tests).

## Rules

- **Analysis only.** Nothing here places, changes or cancels orders, and it needs no API key.
  Never use these numbers to change a live bot's size, limits or switches without Sakada's OK.
- **Crypto trades 24/7.** Defaults annualise with 365 periods (daily bars). For other bars pass
  `periods=crypto.periods_for(interval)`: 15m = 35040, 1h = 8760, 4h = 2190, 1d = 365.
- **Data comes from Binance**, not Yahoo: `crypto.binance_klines("BTCUSDT", "4h", 1000)`
  (spot) or `futures=True` (USD-M). Public endpoints, no key. The last bar may still be open.
- Bot pairs: BTCUSDT, ETHUSDT, PAXGUSDT (gold). The breakout strategy runs on 4h bars;
  the spot agent on 15m.

## Setup

`python -c "import quantdesk"`; if that fails, `pip install -e <folder with pyproject.toml>`
(on sakada-lab: `/opt/trading-agent/vendor/quant-formulas-crypto`).

## Which function for which question

| Question | Call |
|---|---|
| "Are the bot's wins real or luck?" (list of trade PnLs) | `crypto.trade_stats(pnls, fee_per_trade=..., n_trials=...)` |
| "Is this backtest Sharpe real?" | `risk.probabilistic_sharpe`, `risk.deflated_sharpe` (pass how many variants were tried) |
| "How big should a trade be when the market is wild?" | `crypto.vol_scaled_notional(25, close, "4h")`, `sizing.vol_target_weight` |
| Kelly size from win rate and payoff | `sizing.kelly_binary`, `sizing.fractional_kelly` (half-Kelly or less, and only after 30+ trades) |
| Strategy quality | `risk.sharpe`, `risk.sortino`, `risk.max_drawdown`, `risk.calmar` (set `periods`) |
| "How much can I lose?" | `risk.var_historical`, `risk.var_parametric`, `risk.cvar` |
| Volatility now / forecast | `risk.ewma_vol`, `volatility.parkinson_vol`, `volatility.garman_klass_vol`, `volatility.garch11_filter`, `volatility.garch11_forecast` |
| Trending or mean-reverting? | `stat_arb.hurst_exponent(np.log(close))` (>0.5 trends, which suits breakouts) |
| Momentum signal | `stat_arb.tsmom_signal(close, lookback=periods_for(i), periods=periods_for(i))` |
| BTC/ETH/PAXG weights | `portfolio.risk_parity`, `portfolio.min_variance`, `portfolio.max_sharpe(..., long_only=True)` for spot |
| Pair spread (e.g. ETH vs BTC) | `stat_arb.hedge_ratio_ols`, `stat_arb.kalman_hedge_ratio`, `stat_arb.zscore`, `stat_arb.ou_half_life` |
| Order book lean | `market_making.microprice`, `market_making.order_book_imbalance` |

Options, Avellaneda-Stoikov quoting and Almgren-Chriss execution are kept but rarely matter
at 12.5-50 USDT trade sizes.

## How to answer

1. Write a short script that imports from `quantdesk`, pull Binance candles or the bot's
   trades, run it, and show the numbers.
2. Name the formula and author in one line.
3. Explain each number in plain words: what it means for Sakada's bots.
4. Say what the model ignores in one or two lines: Binance fees (~0.1% spot per side,
   ~0.05% futures taker), funding on futures, slippage, fat tails, regime change, and that
   under 30 trades every stat is a rough guess.
5. Never promise returns.
