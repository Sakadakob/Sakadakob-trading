"""Pure decision logic shared by the orchestrator (desk) and, later, the bots' pre-trade gate.
No I/O here, so it can be unit-tested without Binance, Postgres or Docker.

Exposure entries look like {"bot": "spot-agent" | "spot-breakout" | "futures-breakout",
"symbol": "ETHUSDT", "direction": "LONG" | "SHORT", "notional": 25.0}.
"""
from dataclasses import dataclass, field

STATE_MAX_AGE_S = 180        # a gate decision needs an orchestrator snapshot younger than this (fail-closed)
FLOOR_WARN_MARGIN_PCT = 2.0  # warn when equity is within 2% above the floor
DAILY_WARN_SHARE = 0.75      # warn at 75% of the daily loss limit
COIN_OF = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "PAXGUSDT": "PAXG"}


@dataclass
class Risk:
    equity: float | None             # spot + futures now, USDT (None = unreadable)
    floor: float | None              # 90% of the recorded combined start equity
    day_start: float | None          # combined equity at the first look this UTC day
    daily_limit_pct: float           # DAILY_LOSS_PCT
    exposure: float = 0.0            # total open notional, USDT
    flags: list = field(default_factory=list)

    @property
    def day_loss(self):
        if self.equity is None or not self.day_start:
            return None
        return max(0.0, self.day_start - self.equity)

    @property
    def day_loss_pct(self):
        dl = self.day_loss
        return None if dl is None else dl / self.day_start * 100

    @property
    def floor_hit(self):
        return self.equity is not None and self.floor is not None and self.equity <= self.floor

    @property
    def floor_near(self):
        return (self.equity is not None and self.floor is not None and not self.floor_hit
                and self.equity <= self.floor * (1 + FLOOR_WARN_MARGIN_PCT / 100))

    @property
    def daily_hit(self):
        p = self.day_loss_pct
        return p is not None and p >= self.daily_limit_pct

    @property
    def daily_near(self):
        p = self.day_loss_pct
        return p is not None and not self.daily_hit and p >= self.daily_limit_pct * DAILY_WARN_SHARE


def conflicts(exposures):
    """Coins held LONG by one bot and SHORT by another. Returns [(symbol, longs, shorts)]."""
    by = {}
    for e in exposures:
        by.setdefault(e["symbol"], {"LONG": set(), "SHORT": set()})[e["direction"]].add(e["bot"])
    return [(s, sorted(d["LONG"]), sorted(d["SHORT"])) for s, d in sorted(by.items()) if d["LONG"] and d["SHORT"]]


def decide(request, snapshot, now_ts):
    """Pre-trade gate for a NEW entry. Exits and stop-losses never come here.

    request:  {"bot": ..., "symbol": ..., "direction": "LONG"|"SHORT"}
    snapshot: the orchestrator's latest state (dict) or None; must carry "ts" (epoch seconds),
              "kill_switch" (bool), "risk" (dict with floor_hit, daily_hit, equity), "exposures" (list).
    Returns ("approve"|"block", reason). Anything missing or stale blocks (fail-closed).
    """
    if not snapshot or "ts" not in snapshot:
        return "block", "orchestrator has no state yet - no new entries (fail-closed)"
    age = now_ts - float(snapshot["ts"])
    if age > STATE_MAX_AGE_S or age < -60:
        return "block", f"orchestrator state is {age:.0f}s old - no new entries (fail-closed)"
    if snapshot.get("kill_switch"):
        return "block", "global stop is on (/stop or Stop all) - no new entries"
    risk = snapshot.get("risk") or {}
    if risk.get("equity") is None:
        return "block", "combined equity unreadable - no new entries (fail-closed)"
    if risk.get("floor_hit"):
        return "block", f"combined equity {risk['equity']:.2f} is at/below the floor {risk.get('floor'):.2f} USDT"
    if risk.get("daily_hit"):
        return "block", f"combined daily loss {risk.get('day_loss_pct', 0):.2f}% hit the {risk.get('daily_limit_pct')}% limit"
    want = request["direction"]
    for e in snapshot.get("exposures") or []:
        if e["symbol"] == request["symbol"] and e["bot"] != request["bot"] and e["direction"] != want:
            return "block", (f"conflict: {e['bot']} holds {request['symbol']} {e['direction']}, "
                             f"{request['bot']} wants {want}")
    return "approve", "ok - no conflict, global risk within limits"
