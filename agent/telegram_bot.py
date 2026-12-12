"""Telegram: alerts out, and /status /stop /resume /report in.
Commands are accepted only from TELEGRAM_CHAT_ID; everything else is ignored."""
import logging
import threading
import time

import requests

import db
import gate
import reports

log = logging.getLogger("telegram")

HELP = ("/status - mode, positions, today's numbers\n"
        "/stop - kill switch: no new entries (open positions keep their stop-loss)\n"
        "/resume - allow new entries again\n"
        "/report - daily report now")


class Telegram:
    def __init__(self, cfg):
        self.cfg = cfg
        self.enabled = bool(cfg.tg_token and cfg.tg_chat)
        self.base = f"https://api.telegram.org/bot{cfg.tg_token}"

    def send(self, text):
        if not self.enabled:
            log.info("[telegram disabled] %s", text.replace("\n", " | "))
            return
        try:
            requests.post(f"{self.base}/sendMessage", json={"chat_id": self.cfg.tg_chat, "text": text[:4000]},
                          timeout=15)
        except requests.RequestException as e:
            log.warning("telegram send failed: %s", e.__class__.__name__)

    def start_listener(self):
        if not self.enabled:
            return
        threading.Thread(target=self._listen, name="telegram", daemon=True).start()

    def _listen(self):
        conn = db.connect(self.cfg.database_url)
        offset = None
        while True:
            try:
                r = requests.get(f"{self.base}/getUpdates",
                                 params={"timeout": 30, "offset": offset, "allowed_updates": '["message"]'},
                                 timeout=40)
                updates = r.json().get("result", [])
            except (requests.RequestException, ValueError) as e:
                log.warning("telegram poll failed: %s", e.__class__.__name__)
                time.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != self.cfg.tg_chat:
                    continue
                try:
                    self._handle(conn, (msg.get("text") or "").strip().split("@")[0].lower())
                except Exception as e:  # noqa: BLE001
                    log.exception("command failed")
                    self.send(f"Command failed: {e.__class__.__name__}")

    def _handle(self, conn, cmd):
        if cmd == "/stop":
            db.set_state(conn, "kill_switch", "on")
            db.event(conn, "kill_switch", value="on", via="telegram")
            self.send("STOPPED. No new entries. Open positions keep their stop-loss orders.")
        elif cmd == "/resume":
            db.set_state(conn, "kill_switch", "off")
            db.event(conn, "kill_switch", value="off", via="telegram")
            self.send("Resumed. New entries allowed (risk limits still apply).")
        elif cmd == "/status":
            self.send(reports.status(conn, self.cfg) + "\n\n" + gate.desk_status(conn))
        elif cmd == "/report":
            self.send(reports.daily(conn, self.cfg))
        elif cmd in ("/start", "/help"):
            self.send(HELP)
