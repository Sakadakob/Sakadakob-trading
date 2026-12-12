"""Spot breakout strategy (long only) inside the live spot agent.

BREAKOUT_SPOT_LIVE=true (and LIVE_TRADING=true): real orders through the agent's LiveExecutor:
  market buy, then an OCO with the 3xATR stop (and a far take-profit at +50% that only exists
  because Binance spot needs one for an OCO; the strategy has no real target).
Otherwise it runs as practice (mode 'breakout-practice'): nothing is sent to Binance.
Live entries share every limit with the pullback strategy (same 'live' positions): max trades per
day, daily loss, one position per pair, max position %, 3-loss pause, 10% drawdown stop, watchdog.
Size: 25 USDT x BTC-regime multiplier, never above what the risk guard allows.
"""
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

import breakout_rules as br
import db
import gate
import risk
from binance import floor_to
from executor import FEE_RATE, DryRunExecutor, _close_position, _order

log = logging.getLogger("breakout-spot")
NOTIONAL = float(os.environ.get("BREAKOUT_SPOT_NOTIONAL_USDT", "25"))


class SpotBreakout:
    def __init__(self, agent):
        self.a = agent
        self.conn = agent.conn
        want = os.environ.get("BREAKOUT_SPOT_LIVE", "false").strip().lower() == "true"
        self.live = want and agent.mode == "live" and agent.signed is not None
        self.mode = "live" if self.live else "breakout-practice"
        self.executor = agent.executor if self.live else DryRunExecutor(self.conn, self.mode)
        self.label = "[LIVE] breakout" if self.live else "[PRACTICE] breakout"
        self.regime, self.regime_at = "unknown", 0.0
        if want and not self.live:
            log.warning("BREAKOUT_SPOT_LIVE=true but the agent is not live - spot breakout runs as practice")

    def send(self, text):
        self.a.tg.send(f"{self.label}: {text}")

    def open_rows(self, sym):
        return self.conn.execute("SELECT id, qty, entry, entry_cost, oco_list_id, trail, opened_at FROM positions "
                                 "WHERE mode=%s AND symbol=%s AND status='open' AND strategy='breakout'",
                                 (self.mode, sym)).fetchall()

    def tick(self, sym):
        import time
        if time.time() - self.regime_at > 3600:
            self.regime, self.regime_at = br.btc_regime(), time.time()
        if not self.live:  # practice: simulate the stop between candles
            for c in self.executor.check_exits(sym, self.a.public.klines(sym, "15m", 50)):
                if c["pnl"] is not None:
                    self.send(f"CLOSED {sym} by {c['reason']} at {br.fmt(c['price'])}, P&L {c['pnl']:+.2f} USDT")
        k = br.klines(sym, "4h", 100)
        key = f"breakout-spot:{self.mode}:candle:{sym}"
        seen = db.get_state(self.conn, key)
        last = str(k[-1][0])
        if seen == last:
            return
        db.set_state(self.conn, key, last)
        if seen is None:
            return  # just started: do not act on a candle that closed before we were running
        lv = br.levels(k)
        rows = self.open_rows(sym)
        if rows:
            for pid, qty, entry, cost, oco, trail, opened_at in rows:
                trail = br.update_trail("LONG", trail, lv)
                self.conn.execute("UPDATE positions SET trail=%s WHERE id=%s", (trail, pid))
                why = br.exit_reason("LONG", trail, lv, (datetime.now(timezone.utc) - opened_at).total_seconds())
                log.info("%s %s holding, close=%s trail=%s -> %s", self.mode, sym, br.fmt(lv["close"]),
                         br.fmt(trail), why or "hold")
                if why:
                    self.exit_now(sym, pid, qty, cost, oco, why)
            return
        side = br.entry_side(lv, shorts=False)
        log.info("%s %s breakout check close=%s UP40=%s regime=%s -> %s", self.mode, sym, br.fmt(lv["close"]),
                 br.fmt(lv["up40"]), self.regime, side or "hold")
        if side == "LONG":
            self.enter(sym, lv)

    def enter(self, sym, lv):
        mult = br.LONG_MULT[self.regime]
        if mult <= 0:
            self.send(f"{sym} long breakout skipped: BTC regime {self.regime} (no new longs)")
            return
        equity, free = self.a.equity()
        dd_eq = self.a.combined_equity() if self.mode == "live" else None
        ok, why = risk.pre_check(self.conn, self.a.cfg, sym, equity, mode=self.mode, dd_equity=dd_eq)
        if not ok:
            self.send(f"{sym} long breakout skipped: {why}")
            return
        px = br.price(sym)
        stop = px - br.STOP_ATR * lv["atr"]
        target = px * 1.5
        f = self.a.filters[sym]
        qty, why = risk.size(self.a.cfg, f, px, stop, equity, free)
        if qty is None:
            self.send(f"{sym} long breakout skipped: {why}")
            return
        qty = min(qty, floor_to(NOTIONAL * mult / px, f["step"]))
        if qty <= 0 or qty < f["min_qty"] or qty * Decimal(str(px)) < f["min_notional"]:
            self.send(f"{sym} long breakout skipped: {NOTIONAL * mult:g} USDT is below the exchange minimum")
            return
        if self.live:
            ok, why = gate.request(self.conn, "spot-breakout", sym, "LONG", alert=self.a.tg.send)
            if not ok:
                self.send(f"{sym} long breakout BLOCKED by orchestrator: {why}")
                return
        try:
            fill = self.executor.enter(sym, f, None, qty, px, stop, target)
        except Exception as e:  # noqa: BLE001
            log.exception("breakout entry failed")
            db.event(self.conn, "breakout_entry_failed", symbol=sym, error=str(e))
            self.send(f"{sym} entry FAILED: {e}")
            return
        self.conn.execute("UPDATE positions SET strategy='breakout', trail=NULL WHERE id=%s", (fill["position_id"],))
        verb = "BOUGHT" if self.live else "would BUY (nothing sent)"
        self.send(f"{sym} {verb} {fill['qty']:g} @ {br.fmt(fill['entry'])} (~{fill['qty'] * fill['entry']:.2f} USDT)\n"
                  f"stop {br.fmt(fill['stop'])} ({(fill['entry'] - fill['stop']) / fill['entry'] * 100:.1f}% away), "
                  f"exit by trailing stop / 20-candle low / 7 days. BTC regime: {self.regime}")

    def exit_now(self, sym, pid, qty, cost, oco, why):
        if not self.live:
            px = br.price(sym)
            pnl = qty * px * (1 - FEE_RATE) - cost
            _close_position(self.conn, pid, px, why, pnl)
            _order(self.conn, self.mode, pid, sym, "SELL", "MARKET", qty, px, None, "dry-run (not sent)")
            self.send(f"CLOSED {sym} ({why}) at {br.fmt(px)}, P&L {pnl:+.2f} USDT")
            return
        s = self.a.signed
        try:
            s.cancel_order_list(sym, oco)
        except Exception as e:  # noqa: BLE001 - probably filled meanwhile; check_exits will record it
            log.warning("could not cancel OCO %s for %s: %s", oco, sym, e)
            return
        f = self.a.filters[sym]
        sell_qty = floor_to(min(Decimal(str(qty)), Decimal(str(s.balances().get(f["base"], 0.0)))), f["step"])
        try:
            sell = s.market_sell(sym, sell_qty)
        except Exception as e:  # noqa: BLE001 - stop is gone and sell failed: stop everything, tell the owner
            db.set_state(self.conn, "kill_switch", "on")
            db.event(self.conn, "breakout_exit_failed", symbol=sym, error=str(e))
            self.send(f"{sym} EXIT FAILED after cancelling the stop: {e}\nKill switch ON. "
                      "Sell it manually on Binance.")
            return
        proceeds = float(sell["cummulativeQuoteQty"])
        ex = proceeds / float(sell["executedQty"]) if float(sell["executedQty"]) else None
        _order(self.conn, "live", pid, sym, "SELL", "MARKET", float(sell_qty), ex, None, sell["status"], sell)
        _close_position(self.conn, pid, ex, why, proceeds - cost)
        self.send(f"SOLD {sym} ({why}) at {br.fmt(ex or 0)}, P&L {proceeds - cost:+.2f} USDT")
