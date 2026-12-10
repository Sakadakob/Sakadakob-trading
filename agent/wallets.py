"""Read-only USDT-M futures wallet value, for the combined (spot + futures) drawdown floor.
Uses BINANCE_FUTURES_API_KEY/SECRET and only ever calls GET /fapi/v2/account. Returns None if unreadable."""
import hashlib
import hmac
import logging
import os
import time
from urllib.parse import urlencode

import requests

log = logging.getLogger("wallets")
FAPI = os.environ.get("BREAKOUT_FAPI_BASE", "https://fapi.binance.com")


def futures_equity():
    key = os.environ.get("BINANCE_FUTURES_API_KEY", "").strip()
    secret = os.environ.get("BINANCE_FUTURES_API_SECRET", "").strip()
    if not key or not secret:
        return None
    last = None
    for attempt in range(3):  # Binance sometimes times out for a minute; retry before giving up
        q = urlencode({"timestamp": int(time.time() * 1000), "recvWindow": 10000})
        sig = hmac.new(secret.encode(), q.encode(), hashlib.sha256).hexdigest()
        try:
            r = requests.get(f"{FAPI}/fapi/v2/account?{q}&signature={sig}", headers={"X-MBX-APIKEY": key},
                             timeout=10)
            r.raise_for_status()
            a = r.json()
            return float(a["totalWalletBalance"]) + float(a["totalUnrealizedProfit"])
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (attempt + 1))
    log.warning("futures wallet unreadable after 3 tries: %s", str(last)[:150])
    return None
