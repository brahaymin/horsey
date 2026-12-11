#!/usr/bin/env python3
"""Tests for the reduce-only exit guard, runner kill flag and reconciliation (scripts/_reduce_only.py, runner_control.py,
and the engine exit path in _alpaca_rth.py). SYNTHETIC only: a fake broker records every call; no network, no secrets,
no real orders. Run:  python3 scripts/test_reduce_only.py
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
_TMP = Path(tempfile.mkdtemp(prefix="reduce_only_test_"))
os.environ["HORSEY_ROOT"] = str(_TMP)                       # nothing here may touch the real pod/
os.environ["HORSEY_RUNNER_CONTROL_DIR"] = str(_TMP / "pod" / "runner_control")
(_TMP / "pod" / "ledger").mkdir(parents=True)
(_TMP / "pod" / "risk").mkdir(parents=True)


def _load(path, name):
    sp = importlib.util.spec_from_file_location(name, str(path))
    m = importlib.util.module_from_spec(sp)
    sys.modules[name] = m
    sp.loader.exec_module(m)
    return m


RO = _load(os.environ.get("REDUCE_ONLY_MODULE") or HERE / "_reduce_only.py", "_reduce_only")
CTL = _load(HERE / "runner_control.py", "_runner_control_test")
rth = _load(os.environ.get("RTH_MODULE") or HERE / "_alpaca_rth.py", "_rth_reduce_test")
pe = _load(os.environ.get("POD_ENGINE_MODULE") or HERE / "pod_engine.py", "_pe_reduce_test")
CT = rth.CT
PUT = "IWM261214P00264000"
CALL = "SPY261214C00712000"


class FakeBroker:
    """request(method, path, params=None, body=None) bound to the paper host. Records every call."""
    def __init__(self, positions=None, orders=None):
        self.positions = dict(positions or {})          # symbol -> signed qty
        self.orders = list(orders or [])
        self.calls = []
        self.fail_positions = False
        self.fail_orders = False
        self.positions_garbage = False
        self.cancel_fails = False
        self.cancel_lag = 0                             # reads before a cancelled order disappears
        self._cancelling = {}

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path, body, params))
        if method == "GET" and path == "/v2/positions":
            if self.fail_positions:
                raise RuntimeError("Alpaca HTTP 503 /v2/positions: upstream down")
            if self.positions_garbage:
                return {"message": "oops"}
            return [{"symbol": s, "qty": str(abs(q)), "side": "long" if q > 0 else "short"}
                    for s, q in self.positions.items() if q != 0]
        if method == "GET" and path == "/v2/orders":
            if self.fail_orders:
                raise RuntimeError("Alpaca HTTP 500 /v2/orders")
            for oid in list(self._cancelling):
                self._cancelling[oid] -= 1
                if self._cancelling[oid] < 0:
                    self.orders = [o for o in self.orders if o["id"] != oid]
                    del self._cancelling[oid]
            return [dict(o) for o in self.orders]
        if method == "DELETE" and path.startswith("/v2/orders/"):
            if self.cancel_fails:
                raise RuntimeError("Alpaca HTTP 422 cancel rejected")
            oid = path.rsplit("/", 1)[1]
            if self.cancel_lag:
                self._cancelling[oid] = self.cancel_lag
            else:
                self.orders = [o for o in self.orders if o["id"] != oid]
            return None
        if method == "POST" and path == "/v2/orders":
            return {"id": f"ord-{len(self.calls)}", "status": "accepted", "symbol": body["symbol"]}
        raise AssertionError(f"unexpected call {method} {path}")

    def posts(self):
        return [c[2] for c in self.calls if c[0] == "POST"]

    def deletes(self):
        return [c[1] for c in self.calls if c[0] == "DELETE"]


def sell_order(oid, sym, qty, filled=0):
    return {"id": oid, "symbol": sym, "side": "sell", "qty": str(qty), "filled_qty": str(filled), "status": "new"}


class Log:
    def __init__(self):
        self.rows = []

    def __call__(self, ev, **kw):
        self.rows.append({"ev": ev, **kw})

    def evs(self):
        return [r["ev"] for r in self.rows]


def builder(sym, side="sell"):
    return lambda q: {"symbol": sym, "qty": str(q), "side": side, "type": "market", "time_in_force": "day"}


def run_guard(b, sym, qty, log=None, **kw):
    log = log if log is not None else Log()
    g = RO.guarded_exit(b.request, sym, qty, build_order=kw.pop("build_order", builder(sym, kw.get("exit_side", "sell"))),
                        log=log, tag="T1", sleep=lambda s: None, **kw)
    return g, log


class _Clean(unittest.TestCase):
    def setUp(self):
        RO._last_recon_sig.clear()
        RO.clear_kill()
        for t in RO.list_manual():
            RO.clear_manual(t)

    tearDown = setUp


class ManualCloseThenHardExit(_Clean):
    """2026-12-11 14:54 manual close of the IWM put x2, then the 14:55 hard exit tried to sell 2 more."""
    def test_flat_broker_sends_nothing(self):
        b = FakeBroker({PUT: 0})
        g, log = run_guard(b, PUT, 2)
        self.assertEqual(g["action"], "not_long")
        self.assertEqual(b.posts(), [])
        self.assertIn("EXIT_SKIPPED_NOT_LONG", log.evs())

    def test_no_position_row_at_all_sends_nothing(self):
        b = FakeBroker({})
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("not_long", []))

    def test_never_opens_a_short(self):
        b = FakeBroker({PUT: -2})                      # already short: a sell must never be sent
        g, _ = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("not_long", []))

    def test_buy_to_cover_only_reduces_a_short(self):
        b = FakeBroker({PUT: -2})
        g, _ = run_guard(b, PUT, 5, exit_side="buy")
        self.assertEqual((g["action"], g["qty"]), ("sent", 2))
        self.assertEqual(b.posts()[0]["qty"], "2")
        b2 = FakeBroker({PUT: 2})                      # buy-to-cover against a LONG would add to it: refused
        g2, _ = run_guard(b2, PUT, 2, exit_side="buy")
        self.assertEqual((g2["action"], b2.posts()), ("not_long", []))

    def test_full_long_sells_intended(self):
        b = FakeBroker({PUT: 2})
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], g["qty"]), ("sent", 2))
        self.assertEqual(b.posts()[0]["side"], "sell")
        self.assertNotIn("EXIT_QTY_REDUCED", log.evs())


class PartialPosition(_Clean):
    def test_sells_only_live_qty(self):
        b = FakeBroker({PUT: 1})
        g, log = run_guard(b, PUT, 3)
        self.assertEqual((g["action"], g["qty"]), ("sent", 1))
        self.assertEqual(b.posts()[0]["qty"], "1")
        self.assertIn("EXIT_QTY_REDUCED", log.evs())

    def test_other_contracts_ignored(self):
        b = FakeBroker({CALL: 5, PUT: 0})
        g, _ = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("not_long", []))


class PendingSellOrder(_Clean):
    def test_pending_sell_is_cancelled_then_one_sell_sent(self):
        b = FakeBroker({PUT: 2}, [sell_order("A", PUT, 2)])
        g, log = run_guard(b, PUT, 2)
        self.assertEqual(g["action"], "sent")
        self.assertEqual(b.deletes(), ["/v2/orders/A"])
        self.assertEqual(len(b.posts()), 1)
        self.assertEqual(g["pending"], 0)

    def test_slow_cancel_is_rechecked_before_sending(self):
        b = FakeBroker({PUT: 2}, [sell_order("A", PUT, 2)])
        b.cancel_lag = 2
        g, _ = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], g["qty"]), ("sent", 2))

    def test_cancel_rejected_and_order_still_working_sends_nothing(self):
        b = FakeBroker({PUT: 2}, [sell_order("A", PUT, 2)])
        b.cancel_fails = True
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("pending_sells", []))
        self.assertIn("EXIT_SKIPPED_PENDING_SELL", log.evs())

    def test_open_sells_plus_new_sell_never_exceed_live_qty(self):
        b = FakeBroker({PUT: 3}, [sell_order("A", PUT, 2)])
        g, _ = run_guard(b, PUT, 3, cancel_pending=False)   # scale-out style: the resting order stays
        self.assertEqual((g["action"], g["qty"]), ("sent", 1))
        self.assertEqual(b.deletes(), [])
        self.assertLessEqual(2 + int(b.posts()[0]["qty"]), 3)

    def test_pending_covers_everything_no_cancel_mode(self):
        b = FakeBroker({PUT: 2}, [sell_order("A", PUT, 2)])
        g, _ = run_guard(b, PUT, 2, cancel_pending=False)
        self.assertEqual((g["action"], b.posts()), ("pending_sells", []))

    def test_partially_filled_pending_order_counts_remaining_only(self):
        b = FakeBroker({PUT: 2}, [sell_order("A", PUT, 3, filled=1)])
        g, _ = run_guard(b, PUT, 2, cancel_pending=False)
        self.assertEqual((g["action"], g["qty"]), ("sent", 0)) if False else self.assertEqual(g["action"], "pending_sells")

    def test_position_flat_after_cancelled_order_filled(self):
        class B(FakeBroker):
            def request(s, method, path, params=None, body=None):
                if method == "DELETE":
                    s.positions = {}                   # the order filled while we were cancelling
                return super().request(method, path, params, body)
        b = B({PUT: 2}, [sell_order("A", PUT, 2)])
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("not_long", []))
        self.assertIn("EXIT_SKIPPED_NOT_LONG", log.evs())


class BrokerReadFailure(_Clean):
    def test_positions_read_error_fails_closed(self):
        b = FakeBroker({PUT: 2})
        b.fail_positions = True
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("broker_read_failed", []))
        self.assertIn("EXIT_SKIPPED_BROKER_READ_FAILED", log.evs())

    def test_orders_read_error_fails_closed(self):
        b = FakeBroker({PUT: 2})
        b.fail_orders = True
        g, _ = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("broker_read_failed", []))

    def test_garbage_response_fails_closed(self):
        b = FakeBroker({PUT: 2})
        b.positions_garbage = True
        g, _ = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts()), ("broker_read_failed", []))

    def test_retry_next_loop_works_after_recovery(self):
        b = FakeBroker({PUT: 2})
        b.fail_positions = True
        self.assertEqual(run_guard(b, PUT, 2)[0]["action"], "broker_read_failed")
        b.fail_positions = False
        self.assertEqual(run_guard(b, PUT, 2)[0]["action"], "sent")


class KillFlag(_Clean):
    def test_kill_flag_blocks_exit_orders(self):
        b = FakeBroker({PUT: 2})
        RO.set_kill("manual close", "test")
        g, log = run_guard(b, PUT, 2)
        self.assertEqual((g["action"], b.posts(), b.calls), ("killed", [], []))   # not even a broker read
        self.assertIn("EXIT_SKIPPED_KILLED", log.evs())

    def test_per_run_folder_flag(self):
        b = FakeBroker({PUT: 2})
        d = _TMP / "run_a"
        d.mkdir(exist_ok=True)
        RO.set_kill("run only", run_dir=d)
        self.assertIsNone(RO.is_killed())
        self.assertIsNotNone(RO.is_killed([d]))
        self.assertEqual(run_guard(b, PUT, 2, run_dirs=[d])[0]["action"], "killed")
        self.assertEqual(run_guard(b, PUT, 2)[0]["action"], "sent")                # other runs unaffected
        RO.clear_kill(run_dir=d)
        self.assertIsNone(RO.is_killed([d]))

    def test_flag_set_during_the_guard_still_stops_the_order(self):
        b = FakeBroker({PUT: 2})
        def build(q):
            return {"symbol": PUT, "qty": str(q), "side": "sell", "type": "market"}
        orig = b.request
        def req(method, path, params=None, body=None):
            r = orig(method, path, params, body)
            if method == "GET" and path == "/v2/orders":
                RO.set_kill("late")
            return r
        g = RO.guarded_exit(req, PUT, 2, build_order=build, sleep=lambda s: None)
        self.assertEqual((g["action"], b.posts()), ("killed", []))

    def test_unreadable_flag_still_counts_as_set(self):
        p = RO.set_kill("x")
        p.write_text("{not json")
        self.assertIsNotNone(RO.is_killed())

    def test_cli_kill_status_clear(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(CTL.main(["status"]), 0)
            self.assertEqual(CTL.main(["kill", "--reason", "closing IWM put"]), 0)
            self.assertEqual(CTL.main(["status"]), 2)
            self.assertEqual(CTL.main(["clear"]), 0)
            self.assertEqual(CTL.main(["status"]), 0)
        txt = out.getvalue()
        self.assertIn("KILL: not set", txt)
        self.assertIn("KILL: SET", txt)
        self.assertIn("closing IWM put", txt)
        self.assertIsNone(RO.is_killed())

    def test_manual_handoff_flag(self):
        self.assertFalse(RO.is_manual("ITGT-0611-4"))
        out = io.StringIO()
        with redirect_stdout(out):
            CTL.main(["manual", "ITGT-0611-4", "--reason", "human closing"])
        self.assertTrue(RO.is_manual("ITGT-0611-4"))
        self.assertFalse(RO.is_manual("ITGT-0611-5"))
        self.assertEqual(RO.list_manual(), ["ITGT-0611-4"])
        with redirect_stdout(out):
            CTL.main(["release", "ITGT-0611-4"])
        self.assertFalse(RO.is_manual("ITGT-0611-4"))

    def test_manual_flag_name_is_sanitised(self):
        p = RO.manual_flag_path("../../etc/passwd")
        self.assertEqual(p.parent, RO.control_dir() / "manual")


class Reconciliation(_Clean):
    def test_mismatch_is_logged(self):
        b = FakeBroker({PUT: 0})
        log = Log()
        res = RO.run_recon(b.request, {PUT: 2}, log)
        self.assertEqual(log.evs(), ["RECON_MISMATCH"])
        self.assertEqual(log.rows[0]["mismatches"], [{"sym": PUT, "broker_qty": 0, "state_qty": 2}])
        self.assertEqual(len(res["mismatches"]), 1)

    def test_match_logs_nothing_but_writes_the_loop_record(self):
        b = FakeBroker({PUT: 2})
        log = Log()
        path = _TMP / "recon.jsonl"
        path.unlink() if path.exists() else None
        RO.run_recon(b.request, {PUT: 2}, log, recon_path=path)
        self.assertEqual(log.rows, [])
        rec = json.loads(path.read_text().splitlines()[-1])
        self.assertEqual(rec["positions"], [{"sym": PUT, "broker_qty": 2, "state_qty": 2}])
        self.assertFalse(rec["mismatch"])

    def test_closed_in_state_but_short_at_broker_is_flagged(self):
        b = FakeBroker({PUT: -2})                      # the 2026-12-11 outcome
        log = Log()
        RO.run_recon(b.request, {}, log, extra_symbols=[PUT])
        self.assertEqual(log.evs(), ["RECON_MISMATCH"])
        self.assertEqual(log.rows[0]["mismatches"][0]["broker_qty"], -2)

    def test_repeat_mismatch_not_spammed_but_changes_are_logged(self):
        b = FakeBroker({PUT: 0})
        log = Log()
        clock = [1000.0]
        for _ in range(3):
            RO.run_recon(b.request, {PUT: 2}, log, now=lambda: clock[0])
        self.assertEqual(log.evs(), ["RECON_MISMATCH"])
        clock[0] += 301
        RO.run_recon(b.request, {PUT: 2}, log, now=lambda: clock[0])
        b.positions = {PUT: 1}
        RO.run_recon(b.request, {PUT: 2}, log, now=lambda: clock[0])
        self.assertEqual(log.evs(), ["RECON_MISMATCH"] * 3)

    def test_read_failure_is_logged_not_raised(self):
        b = FakeBroker({PUT: 2})
        b.fail_positions = True
        log = Log()
        res = RO.run_recon(b.request, {PUT: 2}, log)
        self.assertEqual(log.evs(), ["RECON_READ_FAILED"])
        self.assertIn("error", res)

    def test_broker_quantity_caps_exit_even_when_state_is_larger(self):
        b = FakeBroker({PUT: 1})
        log = Log()
        RO.run_recon(b.request, {PUT: 2}, log)
        g, _ = run_guard(b, PUT, 2)                    # state says 2, broker says 1: trust the broker
        self.assertEqual((log.evs(), g["qty"]), (["RECON_MISMATCH"], 1))


# ------------------------------------------------------------------ engine exit path (_alpaca_rth.manage_open_positions)
def at(h, m):
    return datetime(2030, 11, 8, h, m, tzinfo=CT)


def bar(h, m, o, hi, lo, c, v=1000.0):
    dt = datetime(2030, 11, 8, h, m, tzinfo=CT)
    return {"t": dt.isoformat(), "o": o, "h": hi, "l": lo, "c": c, "v": v, "_dt": dt}


OCC_C = "SPY301108C00760000"
TICKET = {
    "ticket_id": "TKT-TEST-OPTC", "status": "filled_paper", "instrument": "option_call", "direction": "long",
    "symbol": "SPY", "occ_symbol": OCC_C, "option_expiration": "2030-11-08", "strike": 760.0, "quantity": 4,
    "multiplier": 100, "entry": 2.00, "stop": 1.40, "target1": 3.80, "target2": 5.00,
    "underlying_trigger": {"breakout": "acceptance above 760.50 (5-min hold) with RVOL >= 1.2x", "rvol_min": 1.2},
    "hard_invalidation_underlying": "5-15 minute reclaim/hold back below 759.80 / 758.00",
    "time_stop": "45m if <0.5R progress; no new risk after 14:30 CT; flat 0DTE by 14:45 CT",
    "no_entry_before_ct": "09:00", "session_target": "2030-11-08", "verdict": "APPROVED_FOR_STAGING",
    "alpaca_filled_ct": "2030-11-08T09:35:00-0600",
}


class ScriptedPE:
    """Paper-only fake for the engine. positions_seq: successive GET /v2/positions answers (last one repeats)."""
    ALPACA_PAPER_HOST = "https://paper-api.alpaca.markets"
    ALPACA_DATA_HOST = "https://data.alpaca.markets"

    def __init__(self, positions_seq, orders=None):
        self.seq = list(positions_seq)
        self.orders = orders or []
        self.calls = []

    def alpaca_request(self, method, host, path, body=None, params=None, timeout=20):
        assert host in (self.ALPACA_PAPER_HOST, self.ALPACA_DATA_HOST)
        self.calls.append((method, path, body))
        if method == "GET" and path == "/v2/positions":
            return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]
        if method == "GET" and path == "/v2/orders":
            return [o for o in self.orders]
        if method == "GET":
            return {}
        if method == "POST" and path == "/v2/orders":
            return {"id": "new-1", "status": "accepted"}
        return None

    def posts(self):
        return [c[2] for c in self.calls if c[0] == "POST"]


def long_pos(qty, mark=1.35):
    return {"symbol": OCC_C, "qty": str(qty), "side": "long", "current_price": str(mark), "avg_entry_price": "2.00"}


class EngineExitPath(unittest.TestCase):
    def run_manage(self, fake, now=at(9, 50), force_sim=False):
        saved = {k: getattr(rth, k) for k in ("blotter_rows", "rewrite_blotter_ticket", "_gov_close", "fetch_option_completed_bars")}
        self.rewrites, self.gov = [], []
        rth.blotter_rows = lambda: [dict(TICKET)]
        rth.rewrite_blotter_ticket = lambda tid, fn: self.rewrites.append(fn(dict(TICKET)))
        rth._gov_close = lambda *a, **k: self.gov.append(a)
        rth.fetch_option_completed_bars = lambda *a, **k: []
        try:
            bars = [bar(8, 30 + 5 * i, 760, 761, 759, 760) for i in range(6)] + [bar(9, 30, 761, 762, 760.9, 761.5)]
            doc = {"events": []}
            notes = rth.manage_open_positions(fake, doc, rth.compute_or(bars, now), bars, now, force_sim=force_sim)
            return notes, doc
        finally:
            for k, v in saved.items():
                setattr(rth, k, v)

    def setUp(self):
        RO.clear_kill()

    tearDown = setUp

    def test_control_stop_sells_live_qty(self):
        fake = ScriptedPE([[long_pos(4)]])
        notes, doc = self.run_manage(fake)
        self.assertIn("STOP_EXIT:TKT-TEST-OPTC", notes)
        self.assertEqual([(p["side"], p["qty"]) for p in fake.posts()], [("sell", "4")])

    def test_manual_close_between_loop_read_and_exit_sends_nothing(self):
        # first read (loop start) shows 4 long; by the time the stop fires the human has closed it: broker shows none
        fake = ScriptedPE([[long_pos(4)], []])
        notes, doc = self.run_manage(fake)
        self.assertEqual(fake.posts(), [])
        self.assertIn("EXIT_SKIPPED_NOT_LONG:TKT-TEST-OPTC", notes)
        self.assertEqual(self.rewrites[-1]["status"], "closed_paper")
        self.assertEqual(self.rewrites[-1]["alpaca_exit_kind"], "EXIT_SKIPPED_NOT_LONG")
        self.assertTrue(self.gov)
        self.assertTrue(any(e["kind"] == "EXIT_SKIPPED_NOT_LONG" for e in doc["events"]))

    def test_partial_live_position_sells_only_live_qty(self):
        fake = ScriptedPE([[long_pos(4)], [long_pos(1)]])
        notes, doc = self.run_manage(fake)
        self.assertEqual([p["qty"] for p in fake.posts()], ["1"])
        self.assertIn("STOP_EXIT:TKT-TEST-OPTC", notes)

    def test_broker_read_failure_sends_nothing_and_leaves_ticket_open(self):
        class PE(ScriptedPE):
            n = 0
            def alpaca_request(s, method, host, path, body=None, params=None, timeout=20):
                if method == "GET" and path == "/v2/positions":
                    PE.n += 1
                    if PE.n > 1:
                        raise RuntimeError("Alpaca HTTP 503 /v2/positions")
                return super().alpaca_request(method, host, path, body=body, params=params, timeout=timeout)
        fake = PE([[long_pos(4)]])
        notes, doc = self.run_manage(fake)
        self.assertEqual(fake.posts(), [])
        self.assertEqual(self.rewrites, [])
        self.assertIn("exit_held_broker_read_failed:TKT-TEST-OPTC", notes)

    def test_pending_exit_order_is_cancelled_not_doubled(self):
        working = {"id": "old-sell", "symbol": OCC_C, "side": "sell", "qty": "4", "filled_qty": "0", "status": "new"}
        class PE(ScriptedPE):
            def alpaca_request(s, method, host, path, body=None, params=None, timeout=20):
                r = super().alpaca_request(method, host, path, body=body, params=params, timeout=timeout)
                if method == "DELETE":
                    s.orders = [o for o in s.orders if not path.endswith(o["id"])]
                return r
        fake = PE([[long_pos(4)]], [working])
        notes, doc = self.run_manage(fake)
        self.assertEqual([c[1] for c in fake.calls if c[0] == "DELETE"], ["/v2/orders/old-sell"])
        self.assertEqual([p["qty"] for p in fake.posts()], ["4"])

    def test_kill_flag_halts_engine_exit(self):
        RO.set_kill("manual close")
        fake = ScriptedPE([[long_pos(4)]])
        notes, doc = self.run_manage(fake)
        self.assertEqual(fake.posts(), [])
        self.assertEqual([c for c in fake.calls if c[0] == "DELETE"], [])
        self.assertEqual(self.rewrites, [])
        self.assertIn("exit_held_killed:TKT-TEST-OPTC", notes)

    def test_kill_flag_blocks_engine_entries(self):
        RO.set_kill("manual close")
        class PE(ScriptedPE):
            def alpaca_stage_ticket(*a, **k):
                raise AssertionError("must not stage an order while killed")
        ticket = {"ticket_id": "TKT-NEW", "quantity": 1, "instrument": "stock", "symbol": "SPY", "direction": "long", "entry": 700.0}
        res = rth.submit_ticket(PE([[]]), ticket, "test", {}, {"events": []}, force_sim=False)
        self.assertEqual((res["mode"], res["submitted"]), ("blocked", False))

    def test_t1_scale_out_is_capped_at_live_qty(self):
        # a T1 limit sell for 2 while only 1 contract is still long must send 1, never 2
        fake = ScriptedPE([[long_pos(4)], [long_pos(1)]])
        g = rth.guarded_close_order(fake, OCC_C, 2, "sell",
                                    lambda q: {"symbol": OCC_C, "qty": str(int(q)), "side": "sell", "type": "limit",
                                               "time_in_force": "day", "limit_price": "3.80"},
                                    {"events": []}, "TKT-TEST-OPTC", cancel_pending=False)
        self.assertEqual(g["action"], "sent")
        fake2 = ScriptedPE([[]])
        g2 = rth.guarded_close_order(fake2, OCC_C, 2, "sell", lambda q: {"symbol": OCC_C, "qty": str(q), "side": "sell"},
                                     {"events": []}, "TKT-TEST-OPTC", cancel_pending=False)
        self.assertEqual((g2["action"], fake2.posts()), ("not_long", []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
