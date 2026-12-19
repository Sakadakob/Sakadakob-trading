"""quantdesk (crypto edition) - tested quant formulas, adapted for 24/7 Binance markets.

Defaults annualise with 365 periods (daily crypto). For other bar sizes pass
periods=crypto.periods_for("4h") etc."""
from . import crypto, execution, market_making, options, portfolio, risk, sizing, stat_arb, volatility

__all__ = ["crypto", "sizing", "options", "risk", "volatility", "market_making",
           "execution", "stat_arb", "portfolio"]
__version__ = "0.2.0+crypto"
