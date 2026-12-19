---
description: Check whether a bot's or backtest's results are a real edge or luck
argument-hint: CSV of trade PnLs or returns, interval, and how many variants were tried
---

Use the quant-formulas-crypto skill on: $ARGUMENTS

1. Load the PnLs or returns (ask which column if unclear). For bar returns set `periods = crypto.periods_for(interval)`.
2. Trades: `crypto.trade_stats(pnls, fee_per_trade=..., n_trials=...)`. Returns: Sharpe, Sortino, max drawdown, skew, kurtosis.
3. Probabilistic Sharpe vs 0, then Deflated Sharpe with the number of variants tried (ask if not given; the 4h breakout backtest tried ~9 tweaks).
4. One-sentence verdict: likely real / unclear / likely luck, with the numbers. Under 30 trades, say it's too early.
