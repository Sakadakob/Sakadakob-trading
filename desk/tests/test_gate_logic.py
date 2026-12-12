import sys, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gate_logic as g

NOW = 1_800_000_000.0

def snap(**kw):
    s = {"ts": NOW - 30, "kill_switch": False,
         "risk": {"equity": 490.0, "floor": 442.78, "floor_hit": False, "daily_hit": False,
                  "day_loss_pct": 0.0, "daily_limit_pct": 3.0},
         "exposures": []}
    s.update(kw)
    return s

class Decide(unittest.TestCase):
    def req(self, bot="spot-agent", sym="ETHUSDT", d="LONG"):
        return {"bot": bot, "symbol": sym, "direction": d}

    def test_approve_when_clear(self):
        self.assertEqual(g.decide(self.req(), snap(), NOW)[0], "approve")

    def test_fail_closed_no_state(self):
        self.assertEqual(g.decide(self.req(), None, NOW)[0], "block")
        self.assertEqual(g.decide(self.req(), {}, NOW)[0], "block")

    def test_fail_closed_stale(self):
        d, why = g.decide(self.req(), snap(ts=NOW - 600), NOW)
        self.assertEqual(d, "block"); self.assertIn("fail-closed", why)

    def test_future_timestamp_blocks(self):
        self.assertEqual(g.decide(self.req(), snap(ts=NOW + 3600), NOW)[0], "block")

    def test_kill_switch(self):
        self.assertEqual(g.decide(self.req(), snap(kill_switch=True), NOW)[0], "block")

    def test_equity_unreadable(self):
        s = snap(); s["risk"]["equity"] = None
        self.assertEqual(g.decide(self.req(), s, NOW)[0], "block")

    def test_floor_and_daily(self):
        s = snap(); s["risk"]["floor_hit"] = True
        self.assertIn("floor", g.decide(self.req(), s, NOW)[1])
        s = snap(); s["risk"]["daily_hit"] = True; s["risk"]["day_loss_pct"] = 3.2
        self.assertIn("daily", g.decide(self.req(), s, NOW)[1])

    def test_conflict_opposite_direction_other_bot(self):
        s = snap(exposures=[{"bot": "futures-breakout", "symbol": "ETHUSDT", "direction": "SHORT", "notional": 25}])
        d, why = g.decide(self.req(), s, NOW)
        self.assertEqual(d, "block"); self.assertIn("conflict", why)
        # futures wanting SHORT ETH while spot holds LONG ETH
        s = snap(exposures=[{"bot": "spot-agent", "symbol": "ETHUSDT", "direction": "LONG", "notional": 40}])
        self.assertEqual(g.decide(self.req("futures-breakout", "ETHUSDT", "SHORT"), s, NOW)[0], "block")

    def test_same_direction_or_other_coin_is_fine(self):
        s = snap(exposures=[{"bot": "futures-breakout", "symbol": "ETHUSDT", "direction": "LONG", "notional": 25},
                            {"bot": "futures-breakout", "symbol": "PAXGUSDT", "direction": "SHORT", "notional": 25}])
        self.assertEqual(g.decide(self.req(), s, NOW)[0], "approve")

    def test_untracked_holding_counts(self):
        s = snap(exposures=[{"bot": "untracked-spot", "symbol": "BTCUSDT", "direction": "LONG", "notional": 30}])
        self.assertEqual(g.decide(self.req("futures-breakout", "BTCUSDT", "SHORT"), s, NOW)[0], "block")

class RiskAndConflicts(unittest.TestCase):
    def test_conflicts(self):
        ex = [{"bot": "spot-agent", "symbol": "ETHUSDT", "direction": "LONG"},
              {"bot": "futures-breakout", "symbol": "ETHUSDT", "direction": "SHORT"},
              {"bot": "spot-breakout", "symbol": "BTCUSDT", "direction": "LONG"}]
        self.assertEqual(g.conflicts(ex), [("ETHUSDT", ["spot-agent"], ["futures-breakout"])])

    def test_risk_flags(self):
        r = g.Risk(equity=442.0, floor=442.78, day_start=460, daily_limit_pct=3)
        self.assertTrue(r.floor_hit); self.assertTrue(r.daily_hit)  # 18/460 = 3.9%
        r = g.Risk(equity=450.0, floor=442.78, day_start=460, daily_limit_pct=3)
        self.assertTrue(r.floor_near); self.assertFalse(r.floor_hit)
        self.assertFalse(r.daily_near); self.assertFalse(r.daily_hit)  # 10/460 = 2.17% < 2.25% warn line
    def test_risk_flags_exact(self):
        r = g.Risk(equity=449.0, floor=442.78, day_start=460, daily_limit_pct=3)  # 2.39%
        self.assertTrue(r.daily_near)
        r = g.Risk(equity=None, floor=442.78, day_start=460, daily_limit_pct=3)
        self.assertFalse(r.floor_hit); self.assertIsNone(r.day_loss_pct)
        r = g.Risk(equity=500, floor=442.78, day_start=490, daily_limit_pct=3)
        self.assertEqual(r.day_loss, 0.0)

if __name__ == "__main__":
    unittest.main()
