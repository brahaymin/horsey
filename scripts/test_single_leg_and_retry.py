#!/usr/bin/env python3
"""Unit tests for the 1-3 contract single-leg directional paper option path and EXIT_UNFILLED_RETRY unique client_order_id."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import _composite as C
import _runner_fallbacks as FB
import _strategies as S
import _ticket_integrity as TI
import daily_paper_runner as R
from test_daily_paper_runner import DAY, FakeBroker, FakeData, bar_at, ct, make_runner


class UnfilledExitBroker(FakeBroker):
    """Fake broker that leaves the first N exit orders unfilled, while enforcing Alpaca unique client_order_id."""

    def __init__(self, data, clock, fail_exits: int = 2, reject_duplicate_coid: bool = True):
        super().__init__(data, clock)
        self.fail_exits = fail_exits
        self.reject_duplicate_coid = reject_duplicate_coid
        self.seen_coids: set[str] = set()
        self.exit_coids: list[str] = []
        self._exit_calls = 0

    def request(self, method, path, params=None, body=None):
        if method == "POST" and path == "/v2/orders":
            coid = (body or {}).get("client_order_id")
            if coid:
                if self.reject_duplicate_coid and coid in self.seen_coids:
                    raise RuntimeError(f"HTTP 422: client_order_id must be unique ({coid})")
                self.seen_coids.add(coid)
            is_exit = (
                (body or {}).get("side") == "sell"
                or any(l.get("position_intent") == "sell_to_close" for l in (body or {}).get("legs") or [])
            )
            if is_exit:
                self._exit_calls += 1
                if coid:
                    self.exit_coids.append(coid)
                if self._exit_calls <= self.fail_exits:
                    oid = f"unfilled-{self._exit_calls}"
                    o = {"id": oid, "status": "new", "filled_qty": "0", "filled_avg_price": None, "body": body}
                    self.orders.append(o)
                    return o
        return super().request(method, path, params=params, body=body)


def _comp_stub(composite: float, trend_confirmed: bool, price: float = 705.0, vwap: float = 702.0, sd: float = 1.0):
    return {
        "composite": composite,
        "grade": "TRADE" if abs(composite) >= C.TRADE_CUT else ("LEAN" if abs(composite) >= C.LEAN_CUT else "NO_TRADE"),
        "direction": "long" if composite > 0 else "short",
        "trend_confirmed": trend_confirmed,
        "em": 6.0,
        "indicators": {
            "price": price,
            "vwap": vwap,
            "vwap_sd": sd,
            "upper_2sd": vwap + 2 * sd,
            "lower_2sd": vwap - 2 * sd,
            "or30_high": 703.0,
            "or30_low": 699.0,
            "session_high": vwap + 2.5 * sd,
            "session_low": vwap - 2.5 * sd,
        },
        "factors": {"vwap_z": 1.5 if composite > 0 else -1.5},
        "required_unavailable": [],
    }


def _bars5(price: float = 705.0):
    return [
        bar_at(9, 0, price - 1.5),
        bar_at(9, 5, price - 1.0),
        bar_at(9, 10, price),
    ]


class TestStructureSelection(unittest.TestCase):
    def test_lean_stays_vertical(self):
        self.assertEqual(S.select_structure(0.89, True), "vertical")
        self.assertEqual(S.select_structure(1.08, True), "vertical")
        self.assertEqual(S.select_structure(-1.05, True), "vertical")
        comp = _comp_stub(0.95, True)
        cands = S.strategy_candidates("SPY", comp, None, DAY, ct(9, 30), _bars5())
        self.assertTrue(cands)
        self.assertTrue(all(c["structure"] == "vertical" for c in cands))
        self.assertTrue(all(c["dte"] in (1, 2) for c in cands))

    def test_trade_unconfirmed_trend_stays_vertical(self):
        self.assertEqual(S.select_structure(1.25, False), "vertical")
        comp = _comp_stub(1.25, False)
        cands = S.strategy_candidates("SPY", comp, None, DAY, ct(9, 30), _bars5())
        self.assertTrue(cands)
        self.assertTrue(all(c["structure"] == "vertical" for c in cands))

    def test_trade_confirmed_trend_selects_single_call_and_put(self):
        self.assertEqual(S.select_structure(1.09, True), "single")
        self.assertEqual(S.select_structure(-1.30, True), "single")
        for x, want_dir, want_right in ((1.20, "long", "C"), (-1.20, "short", "P")):
            comp = _comp_stub(x, True, price=705.0 if x > 0 else 697.0, vwap=701.0)
            cands = S.strategy_candidates("SPY", comp, None, DAY, ct(9, 30), _bars5(705.0 if x > 0 else 697.0))
            self.assertTrue(cands)
            self.assertIn("composite_swing", {c["strategy"] for c in cands})
            for c in cands:
                self.assertEqual(c["structure"], "single")
                self.assertEqual(c["direction"], want_dir)
                self.assertEqual(c["right"], want_right)
                self.assertIn(c["dte"], (1, 2))

    def test_0dte_single_allowed_before_noon_blocked_at_or_after_noon(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            regime = r._regime(ct(11, 30))
            r.ctx["SPY"] = r._context("SPY", ct(11, 59), full=True)
            r.ctx["SPY"]["comp"]["composite"] = 1.25
            r.ctx["SPY"]["comp"]["trend_confirmed"] = True
            cand = {
                "cid": "SWING-0DTE-SPY-1", "source": "strategy", "strategy": "composite_swing",
                "label": "test", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 0, "structure": "single", "fade": False,
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": round(r.ctx["SPY"]["price"] - 0.8, 2)}, "target": 710.0,
            }
            before = r.evaluate(cand, regime, ct(11, 59))
            self.assertTrue(before["ok"], before["reasons"])
            self.assertEqual(before["plan"]["structure"], "single")
            self.assertEqual(before["plan"]["expiry"], DAY.isoformat())

            r.ctx["SPY"] = r._context("SPY", ct(12, 0), full=True)
            r.ctx["SPY"]["comp"]["composite"] = 1.25
            r.ctx["SPY"]["comp"]["trend_confirmed"] = True
            at_noon = r.evaluate(cand, regime, ct(12, 0))
            self.assertFalse(at_noon["ok"])
            self.assertTrue(any("12:00" in x or "noon" in x.lower() for x in at_noon["reasons"]), at_noon["reasons"])

    def test_strategy_single_refused_below_trade_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            regime = r._regime(ct(10, 0))
            r.ctx["SPY"] = r._context("SPY", ct(10, 0), full=True)
            r.ctx["SPY"]["comp"]["composite"] = 0.95  # LEAN only, < 1.09
            r.ctx["SPY"]["comp"]["trend_confirmed"] = True
            cand = {
                "cid": "STRAT-SINGLE-LEAN", "source": "strategy", "strategy": "opening_range_break",
                "label": "test", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 1, "structure": "single", "fade": False,
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 698.0}, "target": 710.0,
            }
            res = r.evaluate(cand, regime, ct(10, 0))
            self.assertFalse(res["ok"])
            self.assertTrue(any("TRADE grade" in x for x in res["reasons"]), res["reasons"])


class TestSingleLegQuoteSanityAndSizing(unittest.TestCase):
    def test_size_single_strictly_capped_at_3_and_550(self):
        self.assertEqual(R.size_single(1.00), 3)    # $300 <= $550, capped at 3 (not 5)
        self.assertEqual(R.size_single(1.50), 3)    # $450 <= $550
        self.assertEqual(R.size_single(1.83), 3)    # $549 <= $550
        self.assertEqual(R.size_single(2.50), 2)    # $500 <= $550
        self.assertEqual(R.size_single(4.00), 1)    # $400 <= $550
        self.assertEqual(R.size_single(5.50), 1)    # $550 <= $550
        self.assertEqual(R.size_single(5.51), 0)    # > $550 -> skip
        self.assertEqual(R.size_single(0.0), 0)
        self.assertEqual(R.size_single(-1.0), 0)

    def test_single_quote_sanity_and_stale_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            now = ct(10, 0)
            regime = r._regime(now)
            r.ctx["SPY"] = r._context("SPY", now, full=True)
            r.ctx["SPY"]["comp"]["composite"] = 1.25
            r.ctx["SPY"]["comp"]["trend_confirmed"] = True
            cand = {
                "cid": "Q-SANITY-1", "source": "strategy", "strategy": "composite_swing",
                "label": "test", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 1, "structure": "single", "fade": False,
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 698.0}, "target": 710.0,
            }
            orig_quotes = d.quotes

            # 1) Crossed quote (bid > ask) fails closed
            d.quotes = lambda occs, n: {o: {"bid": 2.50, "ask": 2.00, "mid": 2.25, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            res = r.evaluate(cand, regime, now)
            self.assertFalse(res["ok"])
            self.assertTrue(any("crossed" in x for x in res["reasons"]), res["reasons"])

            # 2) Stale quote (> 60s) fails closed
            d.quotes = lambda occs, n: {o: {"bid": 1.90, "ask": 2.10, "mid": 2.00, "iv": 0.2, "ts": n.timestamp() - 90} for o in occs}
            res = r.evaluate(cand, regime, now)
            self.assertFalse(res["ok"])
            self.assertTrue(any("old" in x.lower() or "stale" in x.lower() for x in res["reasons"]), res["reasons"])

            # 3) Single contract > $550 fails closed at arming
            d.quotes = lambda occs, n: {o: {"bid": 5.60, "ask": 5.80, "mid": 5.70, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            res = r.evaluate(cand, regime, now)
            self.assertFalse(res["ok"])
            self.assertTrue(any("550" in x for x in res["reasons"]), res["reasons"])
            d.quotes = orig_quotes

    def test_single_entry_cap_3_pair_cap_825_and_one_expression_per_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            now = ct(10, 5)
            r.start(ct(8, 30))
            r._clock["now"] = now
            r.ctx["SPY"] = r._context("SPY", now, full=True)
            r.ctx["IWM"] = r._context("IWM", now, full=True)
            exp = S.next_trading_day(DAY, 1)
            spy_occ = FB.occ("SPY", exp, "C", 705.0)
            iwm_occ = FB.occ("IWM", exp, "C", 266.0)
            # Cheap $1.00 option -> would be 5 under $550, must be capped at 3 contracts ($300)
            d.quotes = lambda occs, n: {o: {"bid": 0.95, "ask": 1.05, "mid": 1.00, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            cand_spy = {
                "cid": "SWING-SPY-SINGLE-1", "source": "strategy", "strategy": "composite_swing",
                "label": "1-2 day swing", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 1, "structure": "single", "fade": False, "armed_ts": ct(9, 55).timestamp(),
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 698.0}, "target": 712.0,
                "plan": {"structure": "single", "underlying": "SPY", "expiry": exp.isoformat(), "right": "C",
                         "legs": [{"occ": spy_occ, "strike": 705.0, "side": "buy"}]},
            }
            ev = TI.make_evidence(bar_at(10, 0, 705.5), True, op=">", level=702.0)
            pos = r.try_entry(cand_spy, ev, now, None)
            self.assertIsNotNone(pos)
            self.assertEqual(pos["qty"], 3)
            self.assertEqual(pos["structure"], "single")
            self.assertEqual(pos["plan"]["structure"], "single")
            self.assertEqual(pos["worst_case"], 300.0)

            # One-expression-per-view: holding SPY long single blocks a SPY long vertical
            cand_spy_vert = {
                "cid": "ORB-SPY-VERT-2", "source": "strategy", "strategy": "opening_range_break",
                "label": "ORB", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 1, "structure": "vertical", "fade": False, "armed_ts": ct(9, 55).timestamp(),
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 698.0}, "target": 712.0,
                "plan": FB.build_vertical("SPY", exp, "C", 705.0, 710.0),
            }
            blocked = r.try_entry(cand_spy_vert, ev, now, None)
            self.assertIsNone(blocked)

            # Pair cap ($825): SPY long worst_case=$500; IWM at $2.00 -> 2 contracts=$400 (500+400=900 > 825) steps down to 1 ($200)
            pos["worst_case"] = 500.0
            d.quotes = lambda occs, n: {o: {"bid": 1.95, "ask": 2.05, "mid": 2.00, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            cand_iwm = {
                "cid": "SWING-IWM-SINGLE-1", "source": "strategy", "strategy": "composite_swing",
                "label": "1-2 day swing", "symbol": "IWM", "direction": "long", "right": "C",
                "dte": 1, "structure": "single", "fade": False, "armed_ts": ct(9, 55).timestamp(),
                "trigger": {"op": ">", "level": 264.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 262.0}, "target": 270.0,
                "plan": {"structure": "single", "underlying": "IWM", "expiry": exp.isoformat(), "right": "C",
                         "legs": [{"occ": iwm_occ, "strike": 266.0, "side": "buy"}]},
            }
            pos_iwm = r.try_entry(cand_iwm, TI.make_evidence(bar_at(10, 0, 266.0), True, op=">", level=264.0), now, None)
            self.assertIsNotNone(pos_iwm)
            self.assertEqual(pos_iwm["qty"], 1)
            self.assertEqual(pos_iwm["worst_case"], 200.0)


class TestSingleLegLifecycleLoneLegAndAttribution(unittest.TestCase):
    def test_intentional_single_not_misclassified_as_lone_leg_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            now = ct(10, 5)
            r.start(ct(8, 30))
            r._clock["now"] = now
            r.ctx["SPY"] = r._context("SPY", now, full=True)
            exp = S.next_trading_day(DAY, 1)
            occ = FB.occ("SPY", exp, "C", 705.0)
            d.quotes = lambda occs, n: {o: {"bid": 1.95, "ask": 2.05, "mid": 2.00, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            cand = {
                "cid": "SWING-SPY-LIFE-1", "source": "strategy", "strategy": "composite_swing",
                "label": "1-2 day swing on a strong composite", "symbol": "SPY", "direction": "long", "right": "C",
                "dte": 1, "structure": "single", "fade": False, "armed_ts": ct(9, 55).timestamp(),
                "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 698.0}, "target": 712.0,
                "plan": {"structure": "single", "underlying": "SPY", "expiry": exp.isoformat(), "right": "C",
                         "legs": [{"occ": occ, "strike": 705.0, "side": "buy"}]},
            }
            pos = r.try_entry(cand, TI.make_evidence(bar_at(10, 0, 705.0), True, op=">", level=702.0), now, None)
            self.assertIsNotNone(pos)
            self.assertEqual(pos["qty"], 2)  # $2.00 -> 2 contracts ($400 <= $550)

            # lone_leg_check must NOT touch intentional single-leg position
            orders_before = len(br.orders)
            r.lone_leg_check(ct(10, 10), None)
            self.assertEqual(len(br.orders), orders_before)
            self.assertEqual(len(r._wakes), 0)
            self.assertNotIn("lone_leg", pos)
            self.assertEqual(pos["plan"]["structure"], "single")

            # Stop policy v2 checks on single-leg:
            self.assertIn("catastrophe", r.exit_reason(pos, 0.75, [], ct(10, 20)))
            self.assertIn("structure stop", r.exit_reason(pos, 1.80, [bar_at(10, 15, 697.5)], ct(10, 21)))
            self.assertIn("no progress", r.exit_reason(pos, 1.90, [], ct(11, 25)))
            self.assertIn("2:49", r.exit_reason(pos, 2.10, [], ct(14, 49)))
            self.assertIn("2:55", r.exit_reason(pos, 2.10, [], ct(14, 55)))

            # Close position at $2.80 (+$0.80 x 2 x 100 = +$160.00)
            r._clock["now"] = ct(11, 0)
            d.quotes = lambda occs, n: {o: {"bid": 2.75, "ask": 2.85, "mid": 2.80, "iv": 0.2, "ts": n.timestamp()} for o in occs}
            res = r.close_position(pos, "take profit", 2.80, d.quotes([occ], ct(11, 0)), ct(11, 0))
            self.assertEqual(res.get("action"), "sent")
            self.assertEqual(len(r.st["positions"]), 0)
            self.assertEqual(len(r.st["closed"]), 1)
            closed = r.st["closed"][0]
            self.assertEqual(closed["structure"], "single")
            self.assertAlmostEqual(closed["pnl"], 160.0, places=2)

            # Verify fills.jsonl has structure="single" on both entry and exit
            fills = [json.loads(l) for l in (Path(tmp) / "run" / "fills.jsonl").read_text().splitlines() if l.strip()]
            self.assertEqual(len(fills), 2)
            self.assertTrue(all(f["structure"] == "single" for f in fills))

            # Verify trades.jsonl has structure="single"
            tracks = [json.loads(l) for l in (Path(tmp) / "trades.jsonl").read_text().splitlines() if l.strip()]
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0]["structure"], "single")
            self.assertEqual(tracks[0]["instrument"], "option_call")
            self.assertAlmostEqual(tracks[0]["realized_pnl_dollars"], 160.0, places=2)

            # Verify finish() scorecard includes by_structure and week_by_structure
            card = r.finish(ct(15, 0))
            self.assertIn("single", card["by_structure"])
            self.assertEqual(card["by_structure"]["single"]["trades"], 1)
            self.assertAlmostEqual(card["by_structure"]["single"]["pnl"], 160.0, places=2)
            self.assertIn("single", card["week_by_structure"])
            self.assertEqual(card["week_by_structure"]["single"]["trades"], 1)


class TestExitUnfilledRetryUniqueClientOrderId(unittest.TestCase):
    def test_exit_coid_length_and_uniqueness(self):
        long_cid = "OPENING-RANGE-BREAK-SPY-LONG-1217-1"
        t0 = ct(14, 49)
        c1 = R._exit_coid(long_cid, 1, t0)
        c2 = R._exit_coid(long_cid, 2, t0)
        c3 = R._exit_coid(long_cid, 3, ct(14, 49, 20))
        for c in (c1, c2, c3):
            self.assertLessEqual(len(c), 48)
        self.assertEqual(len({c1, c2, c3}), 3)

    def test_vertical_exit_unfilled_retry_generates_unique_coids_without_422(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = FakeData()
            clock = {"now": ct(14, 49)}
            br = UnfilledExitBroker(d, lambda: clock["now"], fail_exits=2, reject_duplicate_coid=True)
            r = R.DailyPaperRunner(DAY, d, br, run_dir=Path(tmp) / "run", track_path=Path(tmp) / "trades.jsonl",
                                   root=Path(tmp) / "sandbox", echo=False, wait_fill_sec=0, sleep=lambda s: None, mode="test")
            exp = S.next_trading_day(DAY, 1)
            plan = FB.build_vertical("SPY", exp, "C", 705.0, 710.0)
            br.pos[plan["legs"][0]["occ"]] = 2
            br.pos[plan["legs"][1]["occ"]] = -2
            pos = {
                "cid": "OPENING-RANGE-BREAK-SPY-LONG-1217-1", "strategy": "opening_range_break",
                "label": "ORB", "symbol": "SPY", "direction": "long", "structure": "vertical", "plan": plan,
                "qty": 2, "entry_net": 2.0, "worst_case": 400.0, "filled_ct": ct(10, 0).isoformat(),
                "filled_ts": ct(10, 0).timestamp(), "invalidate": None, "target": None, "dte0": False,
                "be_armed": False, "mae_mfe": {"entry": 2.0, "low": 2.0, "high": 2.0}, "exit_attempts": 0,
            }
            r.st["positions"].append(pos)
            # Attempts 1 & 2 unfilled at the SAME timestamp (worst case), attempt 3 fills 20s later
            r1 = r.close_position(pos, "structure stop", 1.80, {}, ct(14, 49))
            r2 = r.close_position(pos, "structure stop", 1.80, {}, ct(14, 49))
            clock["now"] = ct(14, 49, 20)
            r3 = r.close_position(pos, "structure stop", 1.80, {}, ct(14, 49, 20))
            self.assertEqual(r1["action"], "unfilled")
            self.assertEqual(r2["action"], "unfilled")
            self.assertEqual(r3["action"], "sent")
            self.assertEqual(len(br.exit_coids), 3)
            self.assertEqual(len(set(br.exit_coids)), 3)
            self.assertTrue(all(len(c) <= 48 for c in br.exit_coids))

    def test_single_exit_unfilled_retry_generates_unique_coids_without_422(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = FakeData()
            clock = {"now": ct(14, 49)}
            br = UnfilledExitBroker(d, lambda: clock["now"], fail_exits=1, reject_duplicate_coid=True)
            r = R.DailyPaperRunner(DAY, d, br, run_dir=Path(tmp) / "run", track_path=Path(tmp) / "trades.jsonl",
                                   root=Path(tmp) / "sandbox", echo=False, wait_fill_sec=0, sleep=lambda s: None, mode="test")
            exp = S.next_trading_day(DAY, 1)
            occ = FB.occ("IWM", exp, "P", 265.0)
            plan = {"structure": "single", "underlying": "IWM", "expiry": exp.isoformat(), "right": "P",
                    "legs": [{"occ": occ, "strike": 265.0, "side": "buy"}]}
            br.pos[occ] = 2
            pos = {
                "cid": "COMPOSITE-SWING-IWM-SHORT-1221-1", "strategy": "composite_swing",
                "label": "Swing", "symbol": "IWM", "direction": "short", "structure": "single", "plan": plan,
                "qty": 2, "entry_net": 1.80, "worst_case": 360.0, "filled_ct": ct(10, 0).isoformat(),
                "filled_ts": ct(10, 0).timestamp(), "invalidate": None, "target": None, "dte0": False,
                "be_armed": False, "mae_mfe": {"entry": 1.80, "low": 1.80, "high": 1.80}, "exit_attempts": 0,
            }
            r.st["positions"].append(pos)
            r1 = r.close_position(pos, "structure stop", 1.50, {}, ct(14, 49))
            r2 = r.close_position(pos, "structure stop", 1.50, {}, ct(14, 49))
            self.assertEqual(r1["action"], "unfilled")
            self.assertEqual(r2["action"], "sent")
            self.assertEqual(len(br.exit_coids), 2)
            self.assertEqual(len(set(br.exit_coids)), 2)
            self.assertTrue(all(len(c) <= 48 for c in br.exit_coids))


if __name__ == "__main__":
    unittest.main()
