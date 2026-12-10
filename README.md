# trading-agent (Binance spot, BTCUSDT / ETHUSDT / PAXGUSDT)

Runs as a Coolify Docker Compose resource on sakada-lab. No published ports.

Pipeline per closed 15m candle: public market data -> indicators -> signal rule
(uptrend pullback reclaim) -> risk guard -> sizing -> Claude review
(claude-sonnet-5-5, approve/reject only, fails closed; reads skills/library via
agent/skills_loader.py as background, ~58k input tokens per review) -> executor -> Telegram.

* `LIVE_TRADING=false` (default): intended orders are written to the `orders`
  table as "dry-run (not sent)"; positions and exits are simulated.
* `LIVE_TRADING=true`: refuses to start unless MAX_RISK_PCT_PER_TRADE,
  MAX_POSITION_PCT, DAILY_LOSS_PCT, MAX_TRADES_PER_DAY, BINANCE_API_KEY,
  BINANCE_API_SECRET and ANTHROPIC_API_KEY are set, and the Binance key has
  withdrawals OFF, IP restriction ON, spot trading ON, futures/margin/transfers OFF.
  Every entry is a market buy followed at once by an OCO (stop-loss + target);
  if the OCO fails the position is sold and the kill switch turns on.
* No withdrawal/transfer code exists; the signed client also blocks those paths.
* Telegram (only from TELEGRAM_CHAT_ID): /status /stop /resume /report /help;
  alerts for entries, exits, rejections, errors; daily report at REPORT_HOUR_UTC.

Rebuild after code changes: `docker build -t trading-agent:latest .` then redeploy in Coolify.
Self-test (dry-run only): `docker exec <agent container> python main.py --selftest BTCUSDT`.
