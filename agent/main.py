"""Binance spot trading agent.

Loop per closed candle and pair:
  market data -> indicators/snapshot -> exits on open positions -> signal rule
  -> risk guard (pre-check) -> sizing -> Claude review -> executor -> Telegram alert.
LIVE_TRADING=false (default): intended orders are logged, nothing is sent to Binance.

`python main.py --selftest SYMBOL` pushes one forced candidate for SYMBOL through
the whole pipeline in an isolated 'selftest' mode (dry-run only).
"""
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import config
import db
import gate
import reports
import risk
import signals
from binance import Public, Signed
import wallets
from breakout_spot import SpotBreakout
from executor import DryRunExecutor, LiveExecutor
from review import Reviewer
from telegram_bot import Telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
log = logging.getLogger("agent")
WATCHDOG_SECONDS = 300
SKILL_DIR = Path("/app/skills/crypto-regime-analyzer/scripts")


class Agent:
    def __init__(self, cfg, mode=None):
        self.cfg = cfg
        self.mode = mode or cfg.mode
        self.conn = db.connect(cfg.database_url)
        db.init(self.conn)
        self.public = Public(cfg.data_api)
        self.filters = self.public.filters(cfg.pairs)
        self.reviewer = Reviewer(cfg.anthropic_key, cfg.review_model)
        self.tg = Telegram(cfg)
        self.signed = None
        if cfg.live and self.mode == "live":
            self.signed = Signed(cfg.binance_key, cfg.binance_secret)
            self.preflight_live()
            self.executor = LiveExecutor(self.conn, self.signed)
        else:
            self.executor = DryRunExecutor(self.conn, self.mode)
        self.breakout = SpotBreakout(self) if self.mode in ("live", "dry") else None

    # ---------- live safety checks ----------
    def preflight_live(self):
        r = self.signed.api_restrictions()
        problems = []
        if r.get("enableWithdrawals"):
            problems.append("the API key has WITHDRAWALS enabled - turn that off")
        if not r.get("ipRestrict"):
            problems.append("the API key is not IP-restricted - restrict it to this server's IP")
        if not r.get("enableSpotAndMarginTrading"):
            problems.append("the API key cannot trade spot - enable Spot & Margin Trading")
        # Futures may be enabled on this key (owner's choice, 2026-12-10: one key shared with the futures
        # breakout bot). This agent still cannot call any futures/margin/transfer/withdraw endpoint:
        # binance.Signed blocks those paths in code.
        for flag in ("enableMargin", "enableInternalTransfer", "permitsUniversalTransfer"):
            if r.get(flag):
                problems.append(f"the API key has {flag} on - turn it off")
        if problems:
            msg = "Live trading refused to start: " + "; ".join(problems)
            log.error(msg)
            self.tg.send(msg)
            sys.exit(3)
        for sym, f in self.filters.items():
            if f["status"] != "TRADING" or f["quote"] != "USDT":
                sys.exit(f"{sym} is not a tradable USDT spot pair")

    # ---------- equity ----------
    def combined_equity(self):
        """Spot equity + USDT-M futures wallet (incl. open positions). None if the futures wallet is unreadable."""
        fut = wallets.futures_equity()
        return None if fut is None else self.equity()[0] + fut

    def equity(self):
        if self.signed:
            bal = self.signed.balances()
            eq = bal.get("USDT", 0.0)
            for sym, f in self.filters.items():
                if bal.get(f["base"]):
                    eq += bal[f["base"]] * self.public.price(sym)
            return eq, self.signed.free("USDT")
        realized = float(self.conn.execute("SELECT COALESCE(sum(pnl_usdt),0) FROM positions WHERE mode=%s "
                                           "AND status='closed'", (self.mode,)).fetchone()[0])
        locked = float(self.conn.execute("SELECT COALESCE(sum(entry_cost),0) FROM positions WHERE mode=%s "
                                         "AND status='open'", (self.mode,)).fetchone()[0])
        eq = self.cfg.dry_equity + realized
        return eq, eq - locked

    # ---------- per-pair cycle ----------
    def cycle(self, sym):
        k = self.public.klines(sym, self.cfg.interval)
        ind = signals.compute(k)
        ts = datetime.fromtimestamp(k[-1][6] / 1000, tz=timezone.utc)
        lab = signals.label(ind)
        self.conn.execute(
            "INSERT INTO snapshots (ts, symbol, close, ema20, ema50, ema200, rsi14, atr14, signal) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (ts, symbol) DO NOTHING",
            (ts, sym, ind["close"], ind["ema20"], ind["ema50"], ind["ema200"], ind["rsi14"], ind["atr14"], lab))

        for c in self.executor.check_exits(sym, k):
            tag = "" if self.mode == "live" else "[DRY-RUN] "
            pnl = f"{c['pnl']:+.2f} USDT" if c["pnl"] is not None else "n/a"
            self.tg.send(f"{tag}EXIT {c['symbol']} by {c['reason']} at {c['price']}  P&L {pnl}")

        cand = signals.long_candidate(ind, self.cfg.stop_atr_mult, self.cfg.target_r)
        log.info("%s %s close=%.4f rsi=%.1f %s%s", self.mode, sym, ind["close"], ind["rsi14"] or 0, lab,
                 "  -> CANDIDATE" if cand else "")
        if cand:
            self.process(sym, ts, ind, k, cand)

    def process(self, sym, candle_ts, ind, klines, cand, extra=None):
        recent = [[round(float(x[1]), 6), round(float(x[2]), 6), round(float(x[3]), 6), round(float(x[4]), 6)]
                  for x in klines[-24:]]
        context = {
            "symbol": sym, "interval": self.cfg.interval, "candle_close_utc": candle_ts.isoformat(),
            "rule": cand["rule"], "entry": cand["entry"], "stop_loss": cand["stop"], "target": cand["target"],
            "reward_to_risk": self.cfg.target_r,
            "indicators": {k2: ind[k2] for k2 in ("ema20", "ema50", "ema200", "rsi14", "atr14")},
            "last_24_candles_ohlc_oldest_first": recent,
            "crypto_market_regime": self.regime_context(),
        }
        if extra:
            context.update(extra)
        row = self.conn.execute(
            "INSERT INTO candidates (candle_ts, symbol, mode, price, stop, target, context) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (candle_ts, symbol, mode) DO NOTHING RETURNING id",
            (candle_ts, sym, self.mode, cand["entry"], cand["stop"], cand["target"], json.dumps(context))).fetchone()
        if not row:
            return None  # this candle was already handled
        cid = row[0]

        def finish(outcome, **cols):
            sets = ", ".join(f"{c2}=%s" for c2 in cols) + (", " if cols else "") + "outcome=%s"
            self.conn.execute(f"UPDATE candidates SET {sets} WHERE id=%s", (*cols.values(), outcome, cid))
            return outcome

        equity, free = self.equity()
        dd_eq = self.combined_equity() if self.mode == "live" else None
        ok, why = risk.pre_check(self.conn, self.cfg, sym, equity, dd_equity=dd_eq) if self.mode != "selftest" else (True, "selftest")
        if not ok:
            log.info("%s candidate blocked: %s", sym, why)
            return finish("blocked", guard_ok=False, guard_reason=why)
        qty, why = risk.size(self.cfg, self.filters[sym], cand["entry"], cand["stop"], equity, free)
        if qty is None:
            self.tg.send(f"{sym} signal skipped: {why}")
            return finish("blocked", guard_ok=False, guard_reason=why)

        rv = self.reviewer.review(context)
        finish("reviewed", guard_ok=True, guard_reason="ok", qty=float(qty), review_decision=rv["decision"],
               review_confidence=rv.get("confidence"), review_reason=rv["reason"], review_model=rv.get("model"))
        tag = "" if self.mode == "live" else "[DRY-RUN] "
        if rv["decision"] == "reject" or (rv["decision"] == "skipped" and self.mode == "live"):
            self.tg.send(f"{tag}{sym} long signal REJECTED by Claude: {rv['reason']}")
            return finish("rejected")

        if self.mode == "live":
            ok, why = gate.request(self.conn, "spot-agent", sym, "LONG", alert=self.tg.send)
            if not ok:
                self.tg.send(f"{sym} long signal BLOCKED by orchestrator: {why}")
                return finish("blocked", guard_ok=False, guard_reason=f"orchestrator: {why}")
        try:
            fill = self.executor.enter(sym, self.filters[sym], cid, qty, cand["entry"], cand["stop"], cand["target"])
        except Exception as e:  # noqa: BLE001
            log.exception("entry failed")
            db.event(self.conn, "entry_failed", symbol=sym, error=str(e))
            self.tg.send(f"{tag}{sym} entry FAILED: {e}")
            return finish("error")
        verb = "BOUGHT" if self.mode == "live" else "would BUY (nothing sent)"
        self.tg.send(f"{tag}{sym} {verb} {fill['qty']:g} @ {fill['entry']:g}\n"
                     f"stop {fill['stop']:g} / target {fill['target']:g}\n"
                     f"Claude: {rv['decision']} ({rv.get('confidence')}) - {rv['reason']}")
        return finish("entered" if self.mode == "live" else "dry-run-entered")

    # ---------- daily jobs ----------
    def run_regime(self):
        out = Path("/tmp/regime")
        try:
            subprocess.run([sys.executable, "crypto_regime_analyzer.py", "--output-dir", str(out),
                            "--cache-dir", "/tmp/regime-cache", "--quiet"],
                           cwd=SKILL_DIR, check=True, timeout=600)
            report = json.loads((out / "crypto_regime.json").read_text())
        except Exception as e:  # noqa: BLE001 - advisory only
            log.error("regime analyzer failed: %s", e)
            return
        comp = report.get("composite", {})
        score = comp.get("score")
        conn = db.connect(self.cfg.database_url)  # runs in its own thread
        conn.execute("INSERT INTO regime (score, report) VALUES (%s, %s)", (score, json.dumps(report)))
        conn.close()
        log.info("crypto regime score=%s zone=%s", score, comp.get("zone"))

    def regime_context(self):
        row = self.conn.execute("SELECT score, report, run_at FROM regime ORDER BY run_at DESC LIMIT 1").fetchone()
        if not row:
            return None
        rep = row[1] or {}
        return {"score_0_to_100": row[0], "zone": rep.get("composite", {}).get("zone"),
                "as_of": str(row[2]),
                "components": {k: v.get("signal") for k, v in rep.get("components", {}).items()
                               if isinstance(v, dict)}}

    # ---------- watchdog (live only) ----------
    def _kill(self, why):
        if not db.kill_switch_on(self.conn):
            db.set_state(self.conn, "kill_switch", "on")
            db.event(self.conn, "kill_switch", value="on", via="watchdog", reason=why)
            log.error("WATCHDOG kill switch ON: %s", why)
            self.tg.send(f"WATCHDOG: kill switch ON - {why}\nNo new entries. Check Binance, then /resume when OK.")

    def _alert_once(self, key, text):
        if db.get_state(self.conn, key) != "sent":
            db.set_state(self.conn, key, "sent")
            log.warning("WATCHDOG: %s", text)
            self.tg.send(f"WATCHDOG: {text}")

    def watchdog(self):
        """Every few minutes: compare what Binance holds with what the agent thinks it holds.
        Risk-reducing only: it can turn the kill switch on and alert, never place orders."""
        eq, _ = self.equity()
        comb = self.combined_equity()
        if comb is None:
            self._alert_once(f"{self.mode}:fut_unreadable", "cannot read the futures wallet (Binance not answering, "
                             "or the futures key is missing/failing), so the spot+futures drawdown floor cannot be "
                             "checked. New spot entries are paused until it can; you'll get a message when it's back.")
        else:
            if db.get_state(self.conn, f"{self.mode}:fut_unreadable") == "sent":
                db.set_state(self.conn, f"{self.mode}:fut_unreadable", "")
                log.info("futures wallet readable again")
                self.tg.send(f"WATCHDOG: futures wallet readable again (spot+futures {comb:.2f} USDT). "
                             "New spot entries allowed again.")
            hit, first = risk.drawdown_hit(self.conn, self.mode, comb, combined=True)
            if hit:
                self._alert_once(f"{self.mode}:dd_alert", f"spot+futures equity {comb:.2f} USDT is "
                                 f"{risk.MAX_DRAWDOWN_PCT:g}% or more below the starting {first:.2f} USDT. "
                                 "New entries are stopped.")
        bal = self.signed.balances()
        cap = eq * self.cfg.max_position_pct / 100 * 1.10
        open_rows = self.conn.execute("SELECT symbol, oco_list_id FROM positions WHERE mode='live' "
                                      "AND status='open'").fetchall()
        open_syms = {r[0] for r in open_rows}
        for sym, list_id in open_rows:
            if list_id is None:
                self._kill(f"{sym} position has no protective stop order")
                continue
            ol = self.signed.order_list(list_id)
            if ol.get("listOrderStatus") not in ("EXECUTING", "ALL_DONE"):
                self._kill(f"{sym} stop/target order is {ol.get('listOrderStatus')} - position may be unprotected")
        for sym, f in self.filters.items():
            qty = bal.get(f["base"], 0.0)
            if not qty:
                continue
            value = qty * self.public.price(sym)
            if sym in open_syms and value > cap:
                self._kill(f"{sym} holding is {value:.2f} USDT, above the {self.cfg.max_position_pct:g}% "
                           f"position limit (+10% = {cap:.2f})")
            elif sym not in open_syms and value >= 5:
                self._alert_once(f"live:untracked:{sym}", f"{qty:g} {f['base']} (~{value:.2f} USDT) is held "
                                 "but the agent has no open position for it. Not touched; check if that's yours.")

    def daily_jobs(self):
        now = datetime.now(timezone.utc)
        today = str(now.date())
        if db.get_state(self.conn, "regime_day") != today and now.hour >= self.cfg.regime_hour_utc:
            db.set_state(self.conn, "regime_day", today)
            threading.Thread(target=self.run_regime, name="regime", daemon=True).start()
        if db.get_state(self.conn, f"{self.mode}:report_day") != today and now.hour >= self.cfg.report_hour_utc:
            self.tg.send(reports.daily(self.conn, self.cfg))
            db.set_state(self.conn, f"{self.mode}:report_day", today)

    def run(self):
        c = self.cfg
        log.info("agent starting: mode=%s pairs=%s interval=%s poll=%ss limits(%s)=%s/%s/%s/%s claude=%s telegram=%s",
                 self.mode, c.pairs, c.interval, c.poll_seconds, c.limits_source, c.risk_pct, c.max_position_pct,
                 c.daily_loss_pct, c.max_trades_per_day, bool(c.anthropic_key), self.tg.enabled)
        self.tg.start_listener()
        self.tg.send(f"Trading agent started - {reports._mode_line(c)}. Send /help for commands.")
        if self.signed:
            comb = self.combined_equity()
            if comb is None:
                log.warning("guards: futures wallet unreadable - no new entries until the combined floor can be checked")
            else:
                first = risk.start_equity(self.conn, self.mode, comb, combined=True)
                log.info("guards: 3 losses in a row -> 12h pause; no new entries below %.2f USDT spot+futures "
                         "(10%% under start %.2f); watchdog every %ss", first * 0.9, first, WATCHDOG_SECONDS)
        if self.breakout:
            log.info("breakout strategy (spot, long only, 4h): %s", self.breakout.label)
        last_watch = 0.0
        while True:
            gate.heartbeat(self.conn, "spot-agent")
            if self.breakout:
                gate.heartbeat(self.conn, "spot-breakout")
            for sym in c.pairs:
                try:
                    self.cycle(sym)
                except requests.RequestException as e:
                    log.error("%s market data error: %s", sym, e)
                except Exception as e:  # noqa: BLE001 - keep the loop alive, but tell the owner
                    log.exception("%s cycle error", sym)
                    db.event(self.conn, "cycle_error", symbol=sym, error=str(e))
                    self.tg.send(f"Agent error on {sym}: {e.__class__.__name__}: {str(e)[:200]}")
                if self.breakout:
                    try:
                        self.breakout.tick(sym)
                    except requests.RequestException as e:
                        log.warning("%s breakout market data error: %s", sym, e)
                    except Exception as e:  # noqa: BLE001
                        log.exception("%s breakout error", sym)
                        db.event(self.conn, "breakout_error", symbol=sym, error=str(e))
            try:
                self.daily_jobs()
            except Exception:  # noqa: BLE001
                log.exception("daily jobs failed")
            if self.signed and time.time() - last_watch >= WATCHDOG_SECONDS:
                last_watch = time.time()
                try:
                    self.watchdog()
                except Exception as e:  # noqa: BLE001 - a failed check must not stop trading safety
                    log.warning("watchdog check failed: %s", e)
            time.sleep(c.poll_seconds)


def selftest(cfg, sym):
    if cfg.live:
        sys.exit("selftest is dry-run only; LIVE_TRADING must be false")
    a = Agent(cfg, mode="selftest")
    k = a.public.klines(sym, cfg.interval)
    ind = signals.compute(k)
    entry, atr_v = ind["close"], ind["atr14"]
    stop = entry - cfg.stop_atr_mult * atr_v
    cand = {"entry": entry, "stop": stop, "target": entry + cfg.target_r * (entry - stop), "rule": "SELFTEST-forced"}
    ts = datetime.now(timezone.utc)
    outcome = a.process(sym, ts, ind, k, cand,
                        extra={"note": "Pipeline self-test with a forced candidate; judge it on the data as usual."})
    row = a.conn.execute("SELECT id, qty, guard_ok, guard_reason, review_decision, review_confidence, review_reason, "
                         "review_model, outcome FROM candidates WHERE mode='selftest' ORDER BY id DESC LIMIT 1").fetchone()
    print("SELFTEST candidate:", row)
    print("SELFTEST orders:", a.conn.execute("SELECT side, type, qty, price, stop_price, status FROM orders "
                                             "WHERE mode='selftest' ORDER BY id DESC LIMIT 2").fetchall())
    print("SELFTEST outcome:", outcome)


if __name__ == "__main__":
    cfg = config.load()
    if len(sys.argv) == 3 and sys.argv[1] == "--selftest":
        selftest(cfg, sys.argv[2].upper())
    else:
        Agent(cfg).run()
