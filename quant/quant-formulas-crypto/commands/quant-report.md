---
description: Quant risk report for Binance pairs (default BTCUSDT ETHUSDT PAXGUSDT)
argument-hint: [SYMBOL ...] [interval, default 1d]
---

Use the quant-formulas-crypto skill. Symbols: $ARGUMENTS (default BTCUSDT ETHUSDT PAXGUSDT, interval 1d).

1. Pull candles with `crypto.binance_klines(symbol, interval, 1000)`; drop the last (open) bar. Set `periods = crypto.periods_for(interval)`.
2. For each symbol: annualised return, Sharpe, Sortino, max drawdown, Calmar, 95% VaR and CVaR, Parkinson vol, EWMA vol now, 20-bar GARCH(1,1) forecast (fit by simple MLE; if it fails use 0.05/0.90 and sample variance), Hurst exponent, and time-series momentum (lookback = one year of bars).
3. With 2+ symbols: correlation matrix, min-variance, risk-parity and long-only max-Sharpe weights, and risk contributions of equal weights vs risk parity.
4. One table, then 5 plain-English bullets on what it means for the bots. End with what this can't tell you.
