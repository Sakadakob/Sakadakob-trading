"""Binance spot clients.

Public: read-only market data from data-api.binance.vision (no key).
Signed: spot trading only. It has no withdrawal, transfer or margin methods,
and _request refuses any path that could move funds off the account.
"""
import hashlib
import hmac
import time
from decimal import ROUND_DOWN, Decimal
from urllib.parse import urlencode

import requests

FORBIDDEN_PATH_PARTS = ("fapi", "dapi", "papi", "withdraw", "capital", "transfer", "margin", "futures", "loan", "convert", "pay")


class Public:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def klines(self, symbol, interval, limit=300):
        r = requests.get(f"{self.base}/api/v3/klines",
                         params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=20)
        r.raise_for_status()
        return r.json()[:-1]  # drop the still-open candle

    def price(self, symbol):
        r = requests.get(f"{self.base}/api/v3/ticker/price", params={"symbol": symbol}, timeout=15)
        r.raise_for_status()
        return float(r.json()["price"])

    def filters(self, symbols):
        import json
        r = requests.get(f"{self.base}/api/v3/exchangeInfo",
                         params={"symbols": json.dumps(symbols, separators=(",", ":"))}, timeout=20)
        r.raise_for_status()
        out = {}
        for s in r.json()["symbols"]:
            f = {x["filterType"]: x for x in s["filters"]}
            notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
            out[s["symbol"]] = {
                "base": s["baseAsset"],
                "quote": s["quoteAsset"],
                "status": s["status"],
                "tick": Decimal(f["PRICE_FILTER"]["tickSize"]),
                "step": Decimal(f["LOT_SIZE"]["stepSize"]),
                "min_qty": Decimal(f["LOT_SIZE"]["minQty"]),
                "min_notional": Decimal(notional.get("minNotional", "0")),
            }
        return out


def floor_to(value, step):
    step = Decimal(step)
    return (Decimal(str(value)) / step).to_integral_value(rounding=ROUND_DOWN) * step


def fmt(d):
    return format(Decimal(d).normalize(), "f")


class Signed:
    def __init__(self, key, secret, base="https://api.binance.com"):
        self.key, self.secret, self.base = key, secret.encode(), base

    def _request(self, method, path, params=None):
        low = path.lower()
        if any(p in low for p in FORBIDDEN_PATH_PARTS) and path != "/sapi/v1/account/apiRestrictions":
            raise PermissionError(f"blocked non-spot-trading endpoint: {path}")
        params = dict(params or {})
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 5000
        query = urlencode(params)
        sig = hmac.new(self.secret, query.encode(), hashlib.sha256).hexdigest()
        r = requests.request(method, f"{self.base}{path}?{query}&signature={sig}",
                             headers={"X-MBX-APIKEY": self.key}, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"binance {method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    def api_restrictions(self):
        return self._request("GET", "/sapi/v1/account/apiRestrictions")

    def account(self):
        return self._request("GET", "/api/v3/account", {"omitZeroBalances": "true"})

    def balances(self):
        return {b["asset"]: float(b["free"]) + float(b["locked"]) for b in self.account()["balances"]}

    def free(self, asset):
        for b in self.account()["balances"]:
            if b["asset"] == asset:
                return float(b["free"])
        return 0.0

    def market_buy(self, symbol, qty):
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": "BUY", "type": "MARKET", "quantity": fmt(qty),
            "newOrderRespType": "FULL"})

    def market_sell(self, symbol, qty):
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": "SELL", "type": "MARKET", "quantity": fmt(qty),
            "newOrderRespType": "FULL"})

    def oco_sell(self, symbol, qty, target, stop, stop_limit):
        """Take-profit LIMIT_MAKER above, STOP_LOSS_LIMIT below; one cancels the other."""
        return self._request("POST", "/api/v3/orderList/oco", {
            "symbol": symbol, "side": "SELL", "quantity": fmt(qty),
            "aboveType": "LIMIT_MAKER", "abovePrice": fmt(target),
            "belowType": "STOP_LOSS_LIMIT", "belowStopPrice": fmt(stop), "belowPrice": fmt(stop_limit),
            "belowTimeInForce": "GTC", "newOrderRespType": "FULL"})

    def cancel_order_list(self, symbol, list_id):
        return self._request("DELETE", "/api/v3/orderList", {"symbol": symbol, "orderListId": list_id})

    def order_list(self, list_id):
        return self._request("GET", "/api/v3/orderList", {"orderListId": list_id})

    def order(self, symbol, order_id):
        return self._request("GET", "/api/v3/order", {"symbol": symbol, "orderId": order_id})
