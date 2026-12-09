"""Order executor. Dry-run records the intended orders and a simulated
position; it never calls a signed endpoint. Live mode buys at market and
immediately protects the position with an OCO (stop-loss + take-profit).
If the protective OCO cannot be placed, the position is sold at once and
the kill switch is turned on: no position is ever left without a stop.
"""
import json
import logging
from decimal import Decimal

from binance import floor_to
from db import event, set_state

log = logging.getLogger("executor")
FEE_RATE = 0.001  # Binance spot base fee, used for dry-run simulation


def _order(conn, mode, position_id, symbol, side, typ, qty, price, stop_price, status, resp=None):
    conn.execute("INSERT INTO orders (mode, position_id, symbol, side, type, qty, price, stop_price, status, "
                 "exchange_response) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (mode, position_id, symbol, side, typ, qty, price, stop_price, status,
                  json.dumps(resp, default=str) if resp is not None else None))


def _open_position(conn, mode, symbol, cand_id, qty, entry, cost, stop, target, oco_id=None):
    return conn.execute("INSERT INTO positions (mode, symbol, candidate_id, qty, entry, entry_cost, stop, target, "
                        "oco_list_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                        (mode, symbol, cand_id, qty, entry, cost, stop, target, oco_id)).fetchone()[0]


def _close_position(conn, pos_id, exit_price, reason, pnl):
    conn.execute("UPDATE positions SET status='closed', closed_at=now(), exit_price=%s, exit_reason=%s, "
                 "pnl_usdt=%s WHERE id=%s", (exit_price, reason, pnl, pos_id))


class DryRunExecutor:
    def __init__(self, conn, mode="dry"):
        self.conn, self.mode = conn, mode

    def enter(self, symbol, filters, cand_id, qty, entry, stop, target):
        tick = filters["tick"]
        entry_r = float(floor_to(entry, tick))
        stop_r, target_r = float(floor_to(stop, tick)), float(floor_to(target, tick))
        q = float(qty)
        cost = q * entry_r * (1 + FEE_RATE)
        pos = _open_position(self.conn, self.mode, symbol, cand_id, q, entry_r, cost, stop_r, target_r)
        _order(self.conn, self.mode, pos, symbol, "BUY", "MARKET", q, entry_r, None, "dry-run (not sent)")
        _order(self.conn, self.mode, pos, symbol, "SELL", "OCO", q, target_r, stop_r, "dry-run (not sent)")
        event(self.conn, "dry_entry", symbol=symbol, qty=q, entry=entry_r, stop=stop_r, target=target_r)
        return {"position_id": pos, "qty": q, "entry": entry_r, "stop": stop_r, "target": target_r}

    def check_exits(self, symbol, klines):
        """Simulate the OCO on closed candles after entry. If one candle touches both
        stop and target, assume the stop hit first (conservative)."""
        closed = []
        rows = self.conn.execute("SELECT id, opened_at, qty, entry_cost, stop, target FROM positions "
                                 "WHERE mode=%s AND symbol=%s AND status='open'", (self.mode, symbol)).fetchall()
        for pid, opened_at, qty, cost, stop, target in rows:
            opened_ms = opened_at.timestamp() * 1000
            for k in klines:
                if k[0] < opened_ms:  # candle opened before the entry
                    continue
                low, high = float(k[3]), float(k[2])
                hit = ("stop", stop) if low <= stop else ("target", target) if high >= target else None
                if hit:
                    proceeds = qty * hit[1] * (1 - FEE_RATE)
                    pnl = proceeds - cost
                    _close_position(self.conn, pid, hit[1], hit[0], pnl)
                    _order(self.conn, self.mode, pid, symbol, "SELL", f"OCO-{hit[0]}", qty, hit[1], None,
                           "dry-run fill (simulated)")
                    closed.append({"symbol": symbol, "reason": hit[0], "price": hit[1], "pnl": pnl})
                    break
        return closed


class LiveExecutor:
    def __init__(self, conn, signed):
        self.conn, self.signed, self.mode = conn, signed, "live"

    def enter(self, symbol, filters, cand_id, qty, entry, stop, target):
        resp = self.signed.market_buy(symbol, qty)
        executed = Decimal(resp["executedQty"])
        quote = Decimal(resp["cummulativeQuoteQty"])
        if executed <= 0:
            _order(self.conn, "live", None, symbol, "BUY", "MARKET", float(qty), None, None, resp.get("status"), resp)
            raise RuntimeError(f"market buy not filled: {resp.get('status')}")
        avg = quote / executed
        base_fee = sum(Decimal(f["commission"]) for f in resp.get("fills", [])
                       if f["commissionAsset"] == filters["base"])
        sell_qty = floor_to(executed - base_fee, filters["step"])
        tick = filters["tick"]
        stop_p = floor_to(stop, tick)
        stop_limit = floor_to(Decimal(str(stop)) * Decimal("0.995"), tick)
        target_p = floor_to(target, tick)
        pos = _open_position(self.conn, "live", symbol, cand_id, float(sell_qty), float(avg), float(quote),
                             float(stop_p), float(target_p))
        _order(self.conn, "live", pos, symbol, "BUY", "MARKET", float(executed), float(avg), None, resp["status"], resp)
        try:
            oco = self.signed.oco_sell(symbol, sell_qty, target_p, stop_p, stop_limit)
        except Exception as e:  # noqa: BLE001 - must flatten on any failure
            log.error("OCO failed, flattening %s: %s", symbol, e)
            event(self.conn, "oco_failed", symbol=symbol, error=str(e))
            set_state(self.conn, "kill_switch", "on")
            sell = self.signed.market_sell(symbol, sell_qty)
            proceeds = float(sell["cummulativeQuoteQty"])
            ex = float(Decimal(sell["cummulativeQuoteQty"]) / Decimal(sell["executedQty"])) if float(sell["executedQty"]) else None
            _order(self.conn, "live", pos, symbol, "SELL", "MARKET", float(sell_qty), ex, None, sell["status"], sell)
            _close_position(self.conn, pos, ex, "emergency-exit (stop could not be placed)", proceeds - float(quote))
            raise RuntimeError(f"protective stop could not be placed; position sold and kill switch ON: {e}")
        self.conn.execute("UPDATE positions SET oco_list_id=%s WHERE id=%s", (oco["orderListId"], pos))
        _order(self.conn, "live", pos, symbol, "SELL", "OCO", float(sell_qty), float(target_p), float(stop_p),
               oco.get("listOrderStatus"), oco)
        event(self.conn, "live_entry", symbol=symbol, qty=float(sell_qty), entry=float(avg))
        return {"position_id": pos, "qty": float(sell_qty), "entry": float(avg),
                "stop": float(stop_p), "target": float(target_p)}

    def check_exits(self, symbol, klines=None):
        closed = []
        rows = self.conn.execute("SELECT id, oco_list_id, entry_cost, qty FROM positions WHERE mode='live' "
                                 "AND symbol=%s AND status='open' AND oco_list_id IS NOT NULL",
                                 (symbol,)).fetchall()
        for pid, list_id, cost, qty in rows:
            ol = self.signed.order_list(list_id)
            if ol.get("listOrderStatus") != "ALL_DONE":
                continue
            for o in ol["orders"]:
                od = self.signed.order(symbol, o["orderId"])
                if od["status"] == "FILLED":
                    proceeds = float(od["cummulativeQuoteQty"])
                    px = proceeds / float(od["executedQty"])
                    reason = "target" if od["type"] == "LIMIT_MAKER" else "stop"
                    pnl = proceeds - cost
                    _close_position(self.conn, pid, px, reason, pnl)
                    _order(self.conn, "live", pid, symbol, "SELL", f"OCO-{reason}", float(od["executedQty"]), px,
                           None, "FILLED", od)
                    closed.append({"symbol": symbol, "reason": reason, "price": px, "pnl": pnl})
                    break
            else:
                _close_position(self.conn, pid, None, "oco ended without fill (cancelled outside the agent?)", None)
                closed.append({"symbol": symbol, "reason": "oco-cancelled", "price": None, "pnl": None})
        return closed
