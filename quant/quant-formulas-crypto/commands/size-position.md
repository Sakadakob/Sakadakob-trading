---
description: Volatility and Kelly sizing for a Binance pair or for a bot's trade record
argument-hint: SYMBOL [interval] [base USDT]  or  "win rate 55%, avg win 1.8R"
---

Use the quant-formulas-crypto skill to size this: $ARGUMENTS

- A symbol: pull candles from Binance (default 4h, 1000 bars), then `crypto.vol_scaled_notional(base, close, interval)` with base = given USDT or 25. Show realised vol, the scale, the suggested size, and whether it falls below Binance's minimum (5 USDT spot, ~20 USDT futures for ETH, ~95 USDT for BTC futures).
- A win rate and payoff: `sizing.kelly_binary`, half- and quarter-Kelly, and what a win rate 5 points lower does.
- Say plainly that this is a suggestion: the live bots' sizes are set by Sakada and the risk guard, and nothing changes unless Sakada says so.
