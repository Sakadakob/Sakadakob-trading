"""Gate against a real throwaway Postgres (TEST_DATABASE_URL). Run inside the bot image."""
import json, os, sys, time, unittest
sys.path.insert(0, "/app/agent")
import psycopg
import gate

URL = os.environ["TEST_DATABASE_URL"]

class GateDB(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = psycopg.connect(URL, autocommit=True)
        cls.c.execute("DROP TABLE IF EXISTS desk_state, desk_messages, state")
        cls.c.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
        cls.alerts = []

    def put(self, **kw):
        s = {"ts": time.time(), "kill_switch": False, "exposures": [],
             "risk": {"equity": 490.0, "floor": 442.78, "floor_hit": False, "daily_hit": False,
                      "day_loss_pct": 0, "daily_limit_pct": 1.5}}
        s.update(kw)
        self.c.execute("INSERT INTO desk_state (key, value) VALUES ('snapshot', %s) ON CONFLICT (key) DO UPDATE "
                       "SET value=EXCLUDED.value", (json.dumps(s),))

    def test_1_no_desk_fails_closed_and_alerts(self):
        ok, why = gate.request(self.c, "spot-agent", "ETHUSDT", "LONG", alert=self.alerts.append)
        self.assertFalse(ok); self.assertIn("fail-closed", why); self.assertEqual(len(self.alerts), 1)
        gate.request(self.c, "spot-agent", "ETHUSDT", "LONG", alert=self.alerts.append)
        self.assertEqual(len(self.alerts), 1, "alert is rate-limited")

    def test_2_stale(self):
        self.put(ts=time.time() - 900)
        self.assertFalse(gate.request(self.c, "futures-breakout", "BTCUSDT", "SHORT")[0])

    def test_3_approve_and_log(self):
        self.put()
        n0 = self.c.execute("SELECT count(*) FROM desk_messages").fetchone()[0]
        self.assertTrue(gate.request(self.c, "spot-breakout", "PAXGUSDT", "LONG")[0])
        rows = self.c.execute("SELECT sender, recipient, text FROM desk_messages ORDER BY id DESC LIMIT 2").fetchall()
        self.assertEqual(self.c.execute("SELECT count(*) FROM desk_messages").fetchone()[0], n0 + 2)
        self.assertEqual(rows[0][:2], ("Orchestrator", "Spot breakout")); self.assertIn("APPROVE", rows[0][2])

    def test_4_conflict_and_stop(self):
        self.put(exposures=[{"bot": "spot-agent", "symbol": "ETHUSDT", "direction": "LONG", "notional": 30}])
        ok, why = gate.request(self.c, "futures-breakout", "ETHUSDT", "SHORT")
        self.assertFalse(ok); self.assertIn("conflict", why)
        self.put(kill_switch=True)
        self.assertFalse(gate.request(self.c, "spot-agent", "BTCUSDT", "LONG")[0])

    def test_5_db_error_fails_closed(self):
        class Broken:
            def execute(self, *a, **k): raise RuntimeError("db down")
        ok, why = gate.request(Broken(), "spot-agent", "BTCUSDT", "LONG")
        self.assertFalse(ok); self.assertIn("fail-closed", why)

    def test_6_heartbeat_and_status(self):
        gate.heartbeat(self.c, "spot-agent")
        self.assertIsNotNone(self.c.execute("SELECT value FROM state WHERE key='heartbeat:spot-agent'").fetchone())
        self.put(exposures=[{"bot": "futures-breakout", "symbol": "PAXGUSDT", "direction": "SHORT", "notional": 25}])
        txt = gate.desk_status(self.c)
        self.assertIn("Futures breakout: SHORT PAXGUSDT", txt); self.assertIn("floor 442.78", txt)

if __name__ == "__main__":
    unittest.main(verbosity=2)
