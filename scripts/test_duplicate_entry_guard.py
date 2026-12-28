#!/usr/bin/env python3
"""Tests for the daily paper runner's duplicate-entry guard, cancel-then-fill race handling and adoption of its own
untracked fills (scripts/daily_paper_runner.py). Offline, in-memory fake broker, temp folders only. Paper only."""
import copy
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _ticket_integrity as TI      # noqa: E402
import daily_paper_runner as D      # noqa: E402
from test_daily_paper_runner import FakeData, make_runner, armed_cand, bar_at, ct, CT  # noqa: E402

DEC28 = date(2026, 12, 28)
PUT = "IWM261229P00267000"
CID = "OPENING-RANGE-BREAK-IWM-SHORT-1228-1"


def t28(h, m, s=0):
    return datetime(2026, 12, 28, h, m, s, tzinfo=CT)


class Broker:
    """Scriptable paper broker: keeps orders (with client ids, status, fills) and signed positions."""

    def __init__(self, data, clock):
        self.data = data; self.clock = clock
        self.orders = []
        self.pos = {}
        self.posts = []
        self.deletes = []
        self.fail_orders_read = False
        self.fill_on_post = True
        self.fill_on_cancel = False      # cancel-then-fill race
        self.n = 0

    def add_order(self, coid, symbol, qty, filled, status, px, submitted, legs=None, side="buy"):
        self.n += 1
        o = {"id": f"o-{self.n}", "client_order_id": coid, "symbol": symbol, "qty": str(qty), "filled_qty": str(filled),
             "status": status, "filled_avg_price": None if px is None else str(px), "side": side,
             "submitted_at": submitted.astimezone(timezone.utc).isoformat(),
             "filled_at": submitted.astimezone(timezone.utc).isoformat() if filled else None}
        if legs:
            o["legs"] = legs; o["order_class"] = "mleg"
        self.orders.append(o)
        return o

    def request(self, method, path, params=None, body=None):
        if method == "GET" and path == "/v2/positions":
            return [{"symbol": s, "qty": str(abs(q)), "side": "long" if q > 0 else "short",
                     "asset_class": "us_option" if len(s) > 6 else "us_equity"} for s, q in self.pos.items() if abs(q) > 1e-9]
        if method == "GET" and path == "/v2/orders":
            if self.fail_orders_read:
                raise TimeoutError("orders read timed out")
            return [copy.deepcopy(o) for o in self.orders]
        if method == "GET" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[-1]
            return copy.deepcopy(next(o for o in self.orders if o["id"] == oid))
        if method == "DELETE" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[-1]
            self.deletes.append(oid)
            o = next(o for o in self.orders if o["id"] == oid)
            if self.fill_on_cancel and o["status"] != "filled":
                self._fill(o)
            elif o["status"] != "filled":
                o["status"] = "canceled"
            return {}
        if method == "POST" and path == "/v2/orders":
            body = dict(body or {})
            self.posts.append(body)
            sym = body.get("symbol") or (body.get("legs") or [{}])[0].get("symbol")
            o = self.add_order(body.get("client_order_id"), sym, float(body.get("qty") or 0), 0, "new", None, self.clock(),
                               legs=body.get("legs"))
            if self.fill_on_post:
                self._fill(o, float(body.get("limit_price") or 1.0))
            return copy.deepcopy(o)
        raise ValueError(f"unsupported {method} {path}")

    def _fill(self, o, px=0.84):
        o["status"] = "filled"; o["filled_qty"] = o["qty"]; o["filled_avg_price"] = str(px)
        q = float(o["qty"])
        if o.get("legs"):
            for l in o["legs"]:
                self.pos[l["symbol"]] = self.pos.get(l["symbol"], 0.0) + (q if l["side"] == "buy" else -q)
        else:
            self.pos[o["symbol"]] = self.pos.get(o["symbol"], 0.0) + q


def runner(tmp, day=DEC28):
    data = FakeData(iwm_path=lambda i: 267.3 - 0.002 * i)
    clock = {"now": datetime(day.year, day.month, day.day, 8, 30, tzinfo=CT)}
    br = Broker(data, lambda: clock["now"])
    r = D.DailyPaperRunner(day, data, br, run_dir=Path(tmp) / "paper_runs" / day.isoformat(),
                           track_path=Path(tmp) / "trades.jsonl", root=Path(tmp) / "sandbox", echo=False,
                           wait_fill_sec=0, sleep=lambda s: None, mode="test", wake=lambda p: {"status": "recorded"})
    r._clock = clock
    data.quote_override[PUT] = 0.84
    return r, br


def iwm_put_cand(r, now):
    plan = {"structure": "single", "underlying": "IWM", "expiry": "2026-12-29", "right": "P",
            "legs": [{"occ": PUT, "strike": 267.0, "side": "buy"}]}
    c = armed_cand(r, sym="IWM", direction="short", cid=CID, plan=plan, now=now,
                   invalidate={"op": ">", "level": 268.10})
    c["trigger"] = {"op": "<", "level": 267.24, "kind": "close"}
    r.st["armed"][CID] = c
    return c


def evidence(c, h, m, close):
    b = bar_at(h, m, close)
    b["t"] = datetime(2026, 12, 28, h, m, tzinfo=CT).astimezone(timezone.utc).isoformat()
    return TI.make_evidence(b, True, op="<", level=c["trigger"]["level"])


def events(r):
    p = r.log_path
    return [json.loads(l)["ev"] for l in p.read_text().splitlines()] if p.exists() else []


class TestDec28Replay(unittest.TestCase):
    def test_dec28_replay_1015_fill_missed_then_1101_reentry_blocked_and_tracked(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10, 46))
            # 10:15:28 CT: the runner's entry order leaves, then the attempt is interrupted before it records anything
            # (no ENTRY_FILLED, candidate stays armed, state has no position) -- the order fills at 10:17:24.
            br.add_order("horsey-dpr-1228-K-IWM-SHORT-1228-1-in-1798474528", PUT, 3, 3, "filled", 0.84, t28(10, 15, 28))
            br.pos[PUT] = 3.0
            self.assertEqual(r.st["positions"], [])
            self.assertIn(CID, r.st["armed"])
            # 11:01:48 CT: the same candidate triggers again
            r.now = t28(11, 1, 48)
            res = r.try_entry(c, evidence(c, 10, 55, 267.15), t28(11, 1, 48), None)
            self.assertIsNone(res)
            self.assertEqual(br.posts, [], "no second entry may be sent")
            self.assertEqual(len(r.st["positions"]), 1)
            pos = r.st["positions"][0]
            self.assertEqual(pos["qty"], 3)
            self.assertAlmostEqual(pos["entry_net"], 0.84)
            self.assertEqual(pos["plan"]["legs"][0]["occ"], PUT)
            self.assertEqual(pos["structure"], "single")
            self.assertEqual(pos["entry_client_order_id"], "horsey-dpr-1228-K-IWM-SHORT-1228-1-in-1798474528")
            self.assertEqual(pos["filled_ct"], "2026-12-28T10:15:28-06:00")
            self.assertEqual(pos["invalidate"], {"op": ">", "level": 268.10})
            self.assertIn("ENTRY_BLOCKED_ALREADY_FILLED", events(r))
            self.assertNotIn(CID, r.st["armed"])
            # stops apply as for a normal entry: catastrophe stop at -60% of the debit
            self.assertEqual(r.exit_reason(pos, 0.30, [], t28(11, 30)), "catastrophe stop (-60% of the debit)")
            # structure stop from the candidate's invalidation
            pos2 = copy.deepcopy(pos)
            bar = bar_at(11, 0, 268.2)
            bar["t"] = t28(11, 0).astimezone(timezone.utc).isoformat()
            self.assertIn("structure stop", r.exit_reason(pos2, 0.9, [bar], t28(11, 6)) or "")


class TestGuard(unittest.TestCase):
    def test_working_order_blocks_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.add_order("horsey-dpr-1228-K-IWM-SHORT-1228-1-in-1", PUT, 3, 0, "new", None, t28(10, 15))
            self.assertIsNone(r.try_entry(c, evidence(c, 10, 55, 267.15), t28(11, 1), None))
            self.assertEqual(br.posts, [])
            self.assertIn("ENTRY_BLOCKED_WORKING_ORDER", events(r))
            self.assertIn(CID, r.st["armed"])

    def test_partial_fill_recorded_and_no_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.add_order("horsey-dpr-1228-K-IWM-SHORT-1228-1-in-1", PUT, 3, 1, "partially_filled", 0.84, t28(10, 15))
            br.pos[PUT] = 1.0
            self.assertIsNone(r.try_entry(c, evidence(c, 10, 55, 267.15), t28(11, 1), None))
            self.assertEqual(br.posts, [])
            self.assertEqual(r.st["positions"][0]["qty"], 1)

    def test_broker_query_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.fail_orders_read = True
            self.assertIsNone(r.try_entry(c, evidence(c, 10, 55, 267.15), t28(11, 1), None))
            self.assertEqual(br.posts, [])
            self.assertIn("ENTRY_BLOCKED_BROKER_CHECK_FAILED", events(r))

    def test_normal_entry_still_sent_when_no_prior_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            pos = r.try_entry(c, evidence(c, 10, 10, 266.95), t28(10, 15, 28), None)
            self.assertIsNotNone(pos)
            self.assertEqual(len(br.posts), 1)
            self.assertTrue(pos["entry_client_order_id"].startswith("horsey-dpr-1228-"))

    def test_other_runners_orders_do_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.add_order("horsey-p3-20261228-IWM-buy-1", "IWM", 37, 37, "filled", 267.1, t28(14, 55))
            pos = r.try_entry(c, evidence(c, 10, 10, 266.95), t28(10, 15, 28), None)
            self.assertIsNotNone(pos)

    def test_cancel_then_fill_race_records_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.fill_on_post = False
            br.fill_on_cancel = True
            pos = r.try_entry(c, evidence(c, 10, 10, 266.95), t28(10, 15, 28), None)
            self.assertIsNotNone(pos, "a fill that lands during the cancel must be recorded")
            self.assertEqual(len(r.st["positions"]), 1)
            self.assertIn("ENTRY_FILL_FOUND_AFTER_WAIT", events(r))
            self.assertNotIn("ENTRY_UNFILLED", events(r))

    def test_true_unfilled_still_logged_unfilled(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.fill_on_post = False
            self.assertIsNone(r.try_entry(c, evidence(c, 10, 10, 266.95), t28(10, 15, 28), None))
            self.assertIn("ENTRY_UNFILLED", events(r))
            self.assertEqual(r.st["positions"], [])

    def test_pending_entry_saved_before_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = runner(tmp)
            c = iwm_put_cand(r, t28(10, 10))
            br.fill_on_post = False
            r.try_entry(c, evidence(c, 10, 10, 266.95), t28(10, 15, 28), None)
            # unfilled clears it; check it was written by inspecting a copy during POST
            seen = {}
            orig = br.request
            def spy(method, path, params=None, body=None):
                if method == "POST":
                    seen.update(json.loads(r.state_path.read_text()).get("pending_entries") or {})
                return orig(method, path, params, body)
            br.request = spy
            r2, br2 = r, br
            c2 = iwm_put_cand(r, t28(10, 10))
            c2["cid"] = CID
            r.ledger = TI.TerminalLedger(Path(tmp) / "other_ledger.jsonl")
            r.try_entry(c2, evidence(c2, 10, 10, 266.95), t28(10, 20), None)
            self.assertIn(CID, seen)


class TestAdoption(unittest.TestCase):
    def dec29_runner(self, tmp, setup):
        # previous session folder holds the pending entry saved before the 10:15 order left
        prev = Path(tmp) / "paper_runs" / "2026-12-28"
        prev.mkdir(parents=True)
        cand = {"cid": CID, "strategy": "opening_range_break", "label": "Opening-range break with trend", "symbol": "IWM",
                "direction": "short", "source": "strategy", "invalidate": {"op": ">", "level": 268.10}, "flags": [],
                "plan": {"structure": "single", "underlying": "IWM", "expiry": "2026-12-29", "right": "P",
                         "legs": [{"occ": PUT, "strike": 267.0, "side": "buy"}]}}
        (prev / "state.json").write_text(json.dumps({"pending_entries": {CID: {"cand": cand}}}))
        r, br = runner(tmp, day=date(2026, 12, 29))
        setup(br)
        return r, br

    def own_put(self, br):
        br.add_order("horsey-dpr-1228-K-IWM-SHORT-1228-1-in-1798474528", PUT, 3, 3, "filled", 0.84, t28(10, 15, 28))
        br.pos[PUT] = 3.0

    def test_startup_adoption_of_own_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, self.own_put)
            r.start(datetime(2026, 12, 29, 8, 30, tzinfo=CT))
            self.assertEqual(len(r.st["positions"]), 1)
            pos = r.st["positions"][0]
            self.assertEqual(pos["cid"], CID)
            self.assertEqual(pos["qty"], 3)
            self.assertEqual(pos["invalidate"], {"op": ">", "level": 268.10})
            self.assertTrue(pos["dte0"])
            self.assertIn("POSITION_ADOPTED", events(r))
            self.assertEqual(br.posts, [])

    def test_recon_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, self.own_put)
            r.now = datetime(2026, 12, 29, 9, 0, tzinfo=CT)
            r.reconcile()
            self.assertEqual(len(r.st["positions"]), 1)
            r.reconcile()
            self.assertEqual(len(r.st["positions"]), 1, "no double adoption")

    def test_no_adoption_of_p3_or_foreign(self):
        def setup(br):
            br.add_order("horsey-p3-20261228-IWM-buy-1", "IWM", 37, 37, "filled", 267.1, t28(14, 55))
            br.pos["IWM"] = 37.0
            br.add_order("manual-123", "SPY261230C00740000", 1, 1, "filled", 2.0, t28(11, 0))
            br.pos["SPY261230C00740000"] = 1.0
            br.pos[PUT] = 3.0          # held, but no horsey-dpr order opened it
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, setup)
            r.start(datetime(2026, 12, 29, 8, 30, tzinfo=CT))
            self.assertEqual(r.st["positions"], [])

    def test_adopt_only_up_to_own_filled_qty(self):
        def setup(br):
            self.own_put(br)
            br.pos[PUT] = 5.0          # 2 extra contracts from somewhere else
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, setup)
            r.start(datetime(2026, 12, 29, 8, 30, tzinfo=CT))
            self.assertEqual(r.st["positions"][0]["qty"], 3)

    def test_adopted_vertical_lone_leg_still_handled(self):
        def setup(br):
            legs = [{"symbol": "IWM261230C00267000", "side": "buy", "filled_qty": "2"},
                    {"symbol": "IWM261230C00269000", "side": "sell", "filled_qty": "2"}]
            br.add_order("horsey-dpr-1228-VERTICAL-IWM-LONG-1-in-1798474528", None, 2, 2, "filled", 0.9, t28(10, 15), legs=legs)
            br.pos["IWM261230C00267000"] = 2.0      # short leg gone -> lone long leg
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, setup)
            now = datetime(2026, 12, 29, 9, 0, tzinfo=CT)
            r.start(now)
            self.assertEqual(len(r.st["positions"]), 1)
            self.assertEqual(r.st["positions"][0]["plan"]["structure"], "vertical")
            r.lone_leg_check(now, None)
            self.assertIn("LONE_LONG_KEPT_AS_SINGLE", events(r))

    def test_dry_run_adoption_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self.dec29_runner(tmp, self.own_put)
            out = r.adopt_own_positions(datetime(2026, 12, 29, 8, 30, tzinfo=CT), "startup", dry_run=True)
            self.assertEqual(len(out), 1)
            self.assertEqual(r.st["positions"], [])


if __name__ == "__main__":
    unittest.main()
