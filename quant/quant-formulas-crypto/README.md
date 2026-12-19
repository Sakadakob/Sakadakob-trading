# quant-formulas-crypto

Crypto edition of [DipperPol/quant-formulas-trading](https://github.com/DipperPol/quant-formulas-trading)
(MIT, commit 1c143fb), adapted for the Binance bots (BTCUSDT, ETHUSDT, PAXGUSDT).

**Analysis only.** No code here places, changes or cancels orders or needs an API key.
It is not loaded by the live trading agent.

## What changed from upstream

- **365-day year.** Every default `periods`/`lookback` is 365 instead of 252 (stock trading days).
  `crypto.periods_for("4h")` gives 2190 bars/year, `"15m"` gives 35040.
- **Binance data** instead of Yahoo Finance: `crypto.binance_klines(symbol, interval, limit, futures=False)`
  (public endpoints).
- **Bot tools** in `quantdesk/crypto.py`:
  - `trade_stats(pnls, fee_per_trade, n_trials)`: win rate, payoff, profit factor, Kelly,
    and the probability the edge is real (probabilistic/deflated Sharpe).
  - `vol_scaled_notional(base, close, interval)`: a smaller trade size when volatility is high,
    with a flag when it drops below the exchange minimum.
- **Bug fix:** `portfolio.max_sharpe` divided by `sum(w)`, which flips every sign when the sum is
  negative and goes long the losing asset. It now keeps direction, and `long_only=True` solves the
  spot (no shorting) case.
- Skill and the 3 slash commands rewritten for Binance pairs; Yahoo, chat-AI bundle, images and
  marketplace files removed.

## Use

```bash
pip install -e .
pytest -q   # 49 tests
```

```python
from quantdesk import crypto, risk
k = crypto.binance_klines("ETHUSDT", "4h", 1000)
r = crypto.log_returns(k["close"][:-1])
risk.sharpe(r, periods=crypto.periods_for("4h"))
crypto.trade_stats([1.2, -0.8, 2.1, -0.9], fee_per_trade=0.05)
```

Claude Code: copy `skills/quant-formulas-crypto` to `~/.claude/skills/` and `commands/*.md`
to `~/.claude/commands/`.
