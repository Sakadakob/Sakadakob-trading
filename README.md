# Binance trading agent — Phase 1 (watch-only)

Reads public Binance spot candles for BTCUSDT, ETHUSDT, PAXGUSDT every 15 min, computes
EMA20/50/200, RSI14, ATR14, stores snapshots + descriptive labels in Postgres, and runs the
crypto-regime-analyzer skill (tradermonty/claude-trading-skills @ b3d4b4a) once a day.

- No order code. `LIVE_TRADING` is forced to false; the service refuses to start otherwise.
- No published ports. Postgres is only reachable on the compose network.
- Telegram is optional: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in Coolify to enable.
- Risk limits (recorded for later phases): 1% risk/trade, 10% max position, pause at 3% daily loss, 5 trades/day.

Build the image on the server: `docker build -t trading-agent-watcher:phase1 .`
(the skill folder is copied into `skills/` from /opt/trading-agent/skills first).
