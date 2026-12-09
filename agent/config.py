"""Configuration. Live mode is fail-closed: it refuses to start unless every
money limit has been set explicitly by the owner. There are no built-in
defaults for live limits.
"""
import os
import sys
from dataclasses import dataclass

LIMIT_VARS = ("MAX_RISK_PCT_PER_TRADE", "MAX_POSITION_PCT", "DAILY_LOSS_PCT", "MAX_TRADES_PER_DAY")
# Upper bounds are sanity checks against typos (e.g. 10 instead of 1.0), not recommendations.
LIMIT_BOUNDS = {
    "MAX_RISK_PCT_PER_TRADE": (0.0, 5.0),
    "MAX_POSITION_PCT": (0.0, 100.0),
    "DAILY_LOSS_PCT": (0.0, 50.0),
    "MAX_TRADES_PER_DAY": (1, 50),
}
# Used ONLY in dry-run when a limit is blank, so the simulation has numbers to size with.
DRY_RUN_PLACEHOLDERS = {
    "MAX_RISK_PCT_PER_TRADE": 1.0,
    "MAX_POSITION_PCT": 10.0,
    "DAILY_LOSS_PCT": 3.0,
    "MAX_TRADES_PER_DAY": 5,
}
ALLOWED_PAIRS = {"BTCUSDT", "ETHUSDT", "PAXGUSDT"}


@dataclass
class Config:
    live: bool
    pairs: list
    interval: str
    poll_seconds: int
    data_api: str
    database_url: str
    tg_token: str
    tg_chat: str
    anthropic_key: str
    review_model: str
    binance_key: str
    binance_secret: str
    risk_pct: float
    max_position_pct: float
    daily_loss_pct: float
    max_trades_per_day: int
    limits_source: str
    stop_atr_mult: float
    target_r: float
    dry_equity: float
    regime_hour_utc: int
    report_hour_utc: int

    @property
    def mode(self):
        return "live" if self.live else "dry"


def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _fail(msg):
    print(f"CONFIG ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(2)


def _parse_limit(name, raw):
    lo, hi = LIMIT_BOUNDS[name]
    try:
        val = int(raw) if name == "MAX_TRADES_PER_DAY" else float(raw)
    except ValueError:
        _fail(f"{name}={raw!r} is not a number")
    if not (lo < val <= hi) if name != "MAX_TRADES_PER_DAY" else not (lo <= val <= hi):
        _fail(f"{name}={val} is outside the accepted range ({lo}, {hi}]")
    return val


def load():
    live_raw = _env("LIVE_TRADING", "false").lower()
    if live_raw not in ("true", "false"):
        _fail("LIVE_TRADING must be exactly 'true' or 'false'")
    live = live_raw == "true"

    pairs = [p.strip().upper() for p in _env("PAIRS", "BTCUSDT,ETHUSDT,PAXGUSDT").split(",") if p.strip()]
    bad = [p for p in pairs if p not in ALLOWED_PAIRS]
    if bad:
        _fail(f"pairs {bad} are not on the whitelist {sorted(ALLOWED_PAIRS)}")

    limits, missing = {}, []
    for name in LIMIT_VARS:
        raw = _env(name)
        if raw:
            limits[name] = _parse_limit(name, raw)
        elif live:
            missing.append(name)
        else:
            limits[name] = DRY_RUN_PLACEHOLDERS[name]
    if missing:
        _fail("LIVE_TRADING=true but these limits are not set (no defaults in live mode): " + ", ".join(missing))
    source = "owner-set" if all(_env(n) for n in LIMIT_VARS) else "dry-run placeholders"

    cfg = Config(
        live=live,
        pairs=pairs,
        interval=_env("KLINE_INTERVAL", "15m"),
        poll_seconds=int(_env("POLL_SECONDS", "60")),
        data_api=_env("BINANCE_DATA_API", "https://data-api.binance.vision"),
        database_url=os.environ["DATABASE_URL"],
        tg_token=_env("TELEGRAM_BOT_TOKEN"),
        tg_chat=_env("TELEGRAM_CHAT_ID"),
        anthropic_key=_env("ANTHROPIC_API_KEY"),
        review_model=_env("REVIEW_MODEL", "claude-sonnet-5-5"),
        binance_key=_env("BINANCE_API_KEY"),
        binance_secret=_env("BINANCE_API_SECRET"),
        risk_pct=limits["MAX_RISK_PCT_PER_TRADE"],
        max_position_pct=limits["MAX_POSITION_PCT"],
        daily_loss_pct=limits["DAILY_LOSS_PCT"],
        max_trades_per_day=limits["MAX_TRADES_PER_DAY"],
        limits_source=source,
        stop_atr_mult=float(_env("STOP_ATR_MULT", "2.0")),
        target_r=float(_env("TARGET_R", "2.0")),
        dry_equity=float(_env("DRY_RUN_EQUITY_USDT", "1000")),
        regime_hour_utc=int(_env("REGIME_HOUR_UTC", "0")),
        report_hour_utc=int(_env("REPORT_HOUR_UTC", "1")),
    )

    if live:
        for name, val in (("BINANCE_API_KEY", cfg.binance_key), ("BINANCE_API_SECRET", cfg.binance_secret),
                          ("ANTHROPIC_API_KEY", cfg.anthropic_key)):
            if not val:
                _fail(f"LIVE_TRADING=true but {name} is empty")
        if cfg.stop_atr_mult <= 0 or cfg.target_r <= 0:
            _fail("STOP_ATR_MULT and TARGET_R must be positive")
    return cfg
