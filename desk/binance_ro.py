"""Read-only Binance access for the orchestrator. Only the GET endpoints listed here can be called;
anything else raises before a request is made. It never places, cancels or changes orders."""
import hashlib
import hmac
import time
from urllib.parse import urlencode

import requests

SPOT = "https://api.binance.com"
FAPI = "https://fapi.binance.com"
DATA = "https://data-api.binance.vision"

READ_ONLY = {
    (SPOT, "/api/v3/account"), (SPOT, "/api/v3/openOrders"), (SPOT, "/api/v3/ping"),
    (FAPI, "/fapi/v2/account"), (FAPI, "/fapi/v2/positionRisk"), (FAPI, "/fapi/v1/ping"),
    (FAPI, "/fapi/v1/openAlgoOrders"), (FAPI, "/fapi/v1/openOrders"),
    (DATA, "/api/v3/ticker/price"),
}


class ReadOnly:
    def __init__(self, spot_key="", spot_secret="", fut_key="", fut_secret="", timeout=10):
        self.keys = {SPOT: (spot_key, spot_secret), FAPI: (fut_key, fut_secret)}
        self.timeout = timeout

    def get(self, base, path, signed=False, **params):
        if (base, path) not in READ_ONLY:
            raise PermissionError(f"orchestrator may not call {base}{path}")
        headers = {}
        if signed:
            key, secret = self.keys.get(base, ("", ""))
            if not key or not secret:
                raise RuntimeError(f"no key for {base}")
            params.update(timestamp=int(time.time() * 1000), recvWindow=10000)
            q = urlencode(params)
            params = None
            url = f"{base}{path}?{q}&signature={hmac.new(secret.encode(), q.encode(), hashlib.sha256).hexdigest()}"
            headers["X-MBX-APIKEY"] = key
        else:
            url = f"{base}{path}"
        r = requests.get(url, params=params, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def reachable(self):
        out = {}
        for name, base, path in (("spot", SPOT, "/api/v3/ping"), ("futures", FAPI, "/fapi/v1/ping")):
            try:
                self.get(base, path)
                out[name] = True
            except Exception:  # noqa: BLE001
                out[name] = False
        return out

    def prices(self, symbols):
        rows = self.get(DATA, "/api/v3/ticker/price")
        want = set(symbols)
        return {r["symbol"]: float(r["price"]) for r in rows if r["symbol"] in want}

    def spot_balances(self):
        a = self.get(SPOT, "/api/v3/account", signed=True, omitZeroBalances="true")
        return {b["asset"]: float(b["free"]) + float(b["locked"]) for b in a["balances"]}

    def spot_open_orders(self):
        return self.get(SPOT, "/api/v3/openOrders", signed=True)

    def futures_account(self):
        return self.get(FAPI, "/fapi/v2/account", signed=True)

    def futures_positions(self):
        return [p for p in self.get(FAPI, "/fapi/v2/positionRisk", signed=True) if float(p["positionAmt"]) != 0]

    def futures_algo_orders(self):
        r = self.get(FAPI, "/fapi/v1/openAlgoOrders", signed=True)
        return r if isinstance(r, list) else r.get("orders", [])
