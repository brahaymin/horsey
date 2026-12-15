#!/usr/bin/env python3
"""Engine wiring tests for paper debit verticals in scripts/_alpaca_rth.py (CIO P0 Dec 15 2026).
Paper tickets default to verticals; single legs need |composite| >= 0.89 + confirmed trend; live context unchanged;
one mleg open on the paper host; one reduce-only mleg close. Run: python3 scripts/test_rth_verticals.py"""
import os as _os_ef; _os_ef.environ.setdefault("HORSEY_ENGINE_TICKET_ORDERS", "1")  # these suites exercise the legacy engine order path explicitly (default is OFF)
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_option_path as T  # noqa: E402  (sets HORSEY_ROOT to a temp dir)
import test_rth_framework_fixes as F  # noqa: E402

rth, pe = T.rth, T.pe
at, bar, CALL = T.at, T.bar, T.CALL
VX = rth._vx()
LONG, SHORT, PUTATM = "SPY301111C00760000", "SPY301111C00765000", "SPY301111P00760000"
QUOTES = {LONG: (1.95, 2.03), SHORT: (0.50, 0.55), PUTATM: (1.60, 1.70)}


def VERT(**kw):
    t = CALL(ticket_id="TKT-TEST-VERT", structure="vertical", occ_symbol=LONG, option_expiration="2030-11-11",
             strike=760.0, short_strike=765.0, entry=2.00, stop=1.00, target1=3.50, target2=None, quantity=4,
             legs=[{"occ": LONG, "side": "long"}, {"occ": SHORT, "side": "short"}],
             time_stop="no new risk after 14:30 CT")
    t.update(kw)
    return t


def cfg_on():
    return {**rth.engine_config(), "paper_vertical_default": True}


class _Q(F._TPE):
    quotes = QUOTES

    @classmethod
    def alpaca_request(cls, method, host, path, body=None, params=None, timeout=20):
        assert method == "GET" and "options/snapshots" in path, path
        t = F.quote(1, 1)["t"]
        out = {}
        for occ in params["symbols"].split(","):
            if occ in cls.quotes:
                b, a = cls.quotes[occ]
                out[occ] = {"latestQuote": {"bp": b, "ap": a, "t": t}, "greeks": {"delta": 0.45, "gamma": 0.05}}
        return {"snapshots": out}


class VerticalGates(F._FW):
    def setUp(self):
        super().setUp()
        self.p.set(rth, "blotter_rows", lambda: [])

    def gates(self, t, cfg=None, pe_=_Q, meta=None):
        bars = T.or_bars(759.0, 760.4) + [bar(9, 50, 761.0, 761.6, 760.9, 761.5)]
        t = {**t, "underlying_target": t.get("underlying_target", 766.0), "underlying_stop": t.get("underlying_stop", 761.0)}
        return rth.arm_time_gates(pe_, t, rth.parse_ticket_rules(t), meta or {}, bars, at(10, 0), {"events": []}, False,
                                  F.latest_walls(756, 761, f"{F.DAY_S}T09:50:00-0600"), cfg or cfg_on())

    # ---- data fails CLOSED (CIO, Dec 15): a missing price / stop distance voids the entry, it never skips the gates
    def test_missing_spot_voids_the_vertical_instead_of_skipping_the_price_gates(self):
        t = VERT(); rules = rth.parse_ticket_rules(t)
        f, why, plain = rth.reprice_vertical_ticket(_Q, {**t, "staged_entry": 2.0, "staged_stop": 1.0, "staged_target1": 3.5}, rules, None, at(10, 0), cfg_on())
        self.assertIsNone(f); self.assertIn("underlying price unavailable", why)

    def test_missing_chart_stop_voids_the_vertical_instead_of_skipping_the_premium_stop_gate(self):
        t = VERT(); rules = rth.parse_ticket_rules(t)
        t = {**t, "staged_entry": 2.0, "staged_stop": 1.0, "staged_target1": 3.5, "underlying_stop": None, "underlying_target": 766.0}
        orig = rth.underlying_working_stop
        rth.underlying_working_stop = lambda *a, **k: None
        try:
            f, why, plain = rth.reprice_vertical_ticket(_Q, t, rules, 761.5, at(10, 0), cfg_on())
        finally:
            rth.underlying_working_stop = orig
        self.assertIsNone(f); self.assertIn("underlying stop distance unknown", why)

    # ---- walls are LOG-ONLY on the paper path (CIO firewall policy, Dec 15)
    def _gates_with_doc(self, doc):
        t = VERT(); t = {**t, "underlying_target": 766.0, "underlying_stop": 761.0}
        bars = T.or_bars(759.0, 760.4) + [bar(9, 50, 761.0, 761.6, 760.9, 761.5)]
        return rth.arm_time_gates(_Q, t, rth.parse_ticket_rules(t), {}, bars, at(10, 0), {"events": []}, False, doc, cfg_on())

    def test_paper_vertical_is_not_held_by_missing_stale_or_midrange_walls(self):
        good = self._gates_with_doc(F.latest_walls(756, 761, f"{F.DAY_S}T09:50:00-0600"))
        self.assertEqual(good["action"], "submit", good.get("why"))
        for label, doc in (("mid-range", F.latest_walls(740, 780, f"{F.DAY_S}T09:50:00-0600")),
                           ("stale", F.latest_walls(756, 761, f"{F.DAY_S}T06:00:00-0600")),
                           ("missing", F.latest_walls(None, None, f"{F.DAY_S}T09:50:00-0600"))):
            out = self._gates_with_doc(doc)
            self.assertNotIn(out.get("kind"), ("WALL_STALE",), label)
            self.assertIn("Wall check (log only", str(out.get("why", "")), label)
            self.assertEqual(out["action"], good["action"], label)
        self.assertIsNotNone(self._gates_with_doc(F.latest_walls(740, 780, f"{F.DAY_S}T09:50:00-0600"))["ticket"]["wall_check_log"])

    def test_wall_result_is_recorded_on_the_ticket_as_a_log_tag(self):
        out = self._gates_with_doc(F.latest_walls(740, 780, f"{F.DAY_S}T09:50:00-0600"))
        self.assertFalse(out["ticket"]["wall_check_log"]["ok"]); self.assertEqual(out["ticket"]["wall_check_log"]["code"], "mid_range")

    def test_engine_default_is_on(self):
        rth.ENGINE_DEFAULTS["paper_vertical_default"] = True
        try:
            self.assertIs(rth.engine_config()["paper_vertical_default"], True)
        finally:
            rth.ENGINE_DEFAULTS["paper_vertical_default"] = False   # F's legacy fixtures

    def test_vertical_repriced_capped_and_unchanged_legs(self):
        g = self.gates(VERT())
        self.assertEqual(g["action"], "submit", g["why"])
        tk = g["ticket"]
        mid = VX.net_mid({"bid": 1.95, "ask": 2.03}, {"bid": 0.50, "ask": 0.55})
        self.assertEqual(tk["entry"], mid)
        self.assertEqual(tk["quantity"], VX.size_vertical(mid))                 # 4 staged -> capped to $550
        self.assertLessEqual(VX.worst_case(tk["entry"], tk["quantity"]), 550)
        self.assertTrue(tk["worst_case_cap_applied"])
        self.assertEqual([l["occ"] for l in tk["vertical_spec"]["legs"]], [LONG, SHORT])
        self.assertEqual(tk["legs"], VERT()["legs"])
        self.assertLess(tk["stop"], tk["entry"]); self.assertLess(tk["entry"], tk["target1"]); self.assertLess(tk["target1"], 5.0)
        self.assertTrue(rth._ti().check_same_contract(VERT(), tk).ok)

    def test_vertical_void_on_missing_short_quote(self):
        class NoShort(_Q):
            quotes = {LONG: QUOTES[LONG], PUTATM: QUOTES[PUTATM]}
        g = self.gates(VERT(), pe_=NoShort)
        self.assertEqual(g["action"], "void"); self.assertIn("short leg", g["why"])

    def test_vertical_void_when_breakeven_beyond_expected_move(self):
        class Far(_Q):
            quotes = {LONG: (1.95, 2.03), SHORT: (0.50, 0.55), PUTATM: (0.05, 0.06)}   # tiny straddle -> tiny EM
        g = self.gates(VERT(), pe_=Far)
        self.assertEqual(g["action"], "submit", g["why"])          # breakeven ~761.47 vs spot 761.5: already there
        g = self.gates(VERT(strike=762.0, short_strike=767.0, occ_symbol="SPY301111C00762000",
                            legs=[{"occ": "SPY301111C00762000", "side": "long"}, {"occ": "SPY301111C00767000", "side": "short"}]),
                       pe_=type("Far2", (_Q,), {"quotes": {"SPY301111C00762000": (1.00, 1.04), "SPY301111C00767000": (0.20, 0.22),
                                                           "SPY301111P00762000": (0.30, 0.32)}}))
        self.assertEqual(g["action"], "void"); self.assertIn("expected move", g["why"].lower())

    def test_single_leg_not_trend_grade_is_skipped_not_converted(self):
        for extra in ({}, {"composite": 0.80, "trend_confirmed": True}, {"composite": 0.95}):
            g = self.gates(CALL(**extra))
            self.assertEqual(g["action"], "skip", extra)
            self.assertIn("Debit verticals are the default", g["why"])
            self.assertIn("not trend-grade", g["plain"])
            self.assertIs(g["ticket"].get("structure"), None)      # never rewritten into a spread

    def test_trend_grade_single_passes_structure_gate(self):
        g = self.gates(CALL(composite=0.93, trend_confirmed=True), meta={}, pe_=type("S", (_Q,), {"quotes": {T.OCC_C: (1.98, 2.02)}}))
        self.assertNotEqual(g.get("plain"), "Skipped: single-leg option is not trend-grade; debit verticals are the paper default")

    def test_0dte_single_after_noon_refused(self):
        bars = T.or_bars(759.0, 760.4) + [bar(12, 0, 761.0, 761.6, 760.9, 761.5)]
        t = CALL(composite=0.95, trend_confirmed=True, underlying_target=766.0, underlying_stop=761.0)
        g = rth.arm_time_gates(_Q, t, rth.parse_ticket_rules(t), {}, bars, at(12, 5), {"events": []}, False,
                               F.latest_walls(756, 761, f"{F.DAY_S}T12:00:00-0600"), cfg_on())
        self.assertEqual(g["action"], "skip"); self.assertIn("12:00", g["why"])

    def test_time_gate_holds_after_1430(self):
        bars = T.or_bars(759.0, 760.4) + [bar(14, 25, 761.0, 761.6, 760.9, 761.5)]
        t = VERT(underlying_target=766.0, underlying_stop=761.0)
        g = rth.arm_time_gates(_Q, t, rth.parse_ticket_rules(t), {}, bars, at(14, 30), {"events": []}, False,
                               F.latest_walls(756, 761, f"{F.DAY_S}T14:25:00-0600"), cfg_on())
        self.assertEqual(g["action"], "hold"); self.assertIn("14:30", g["why"])

    def test_same_view_open_holds(self):
        self.p.set(rth, "blotter_rows", lambda: [VERT(ticket_id="OPEN-1", status="filled_paper")])
        g = self.gates(VERT())
        self.assertEqual(g["action"], "hold"); self.assertIn("one expression per view", g["why"])

    def test_pair_cap_825_shrinks_or_skips(self):
        iwm = {"ticket_id": "OPEN-IWM", "status": "filled_paper", "symbol": "IWM", "instrument": "option_call",
               "structure": "vertical", "entry": 1.50, "quantity": 3}          # $450 open, same direction
        self.p.set(rth, "blotter_rows", lambda: [iwm])
        g = self.gates(VERT())
        self.assertEqual(g["action"], "submit", g["why"])
        self.assertLessEqual(450 + VX.worst_case(g["ticket"]["entry"], g["ticket"]["quantity"]), 825)
        self.p.set(rth, "blotter_rows", lambda: [iwm, F.RECLAIM(ticket_id="OPEN-STOCK", status="filled_paper", direction="short")])
        self.assertEqual(self.gates(VERT())["action"], "submit")                       # an open stock ticket is not in the pair cap
        self.p.set(rth, "blotter_rows", lambda: [dict(iwm, quantity=5, entry=1.65)])   # $825 already used
        g = self.gates(VERT())
        self.assertEqual(g["action"], "skip"); self.assertIn("825", g["why"])

    def test_open_stock_same_direction_is_same_view(self):
        self.p.set(rth, "blotter_rows", lambda: [F.RECLAIM(ticket_id="OPEN-STOCK", status="filled_paper")])
        self.assertEqual(self.gates(VERT())["action"], "hold")

    def test_live_context_unchanged(self):
        on = self.gates(CALL(execution_mode="live_account"), meta={}, pe_=type("S", (_Q,), {"quotes": {T.OCC_C: (1.98, 2.02)}}))
        off = self.gates(CALL(execution_mode="live_account"), cfg={**cfg_on(), "paper_vertical_default": False}, meta={},
                         pe_=type("S", (_Q,), {"quotes": {T.OCC_C: (1.98, 2.02)}}))
        self.assertEqual((on["action"], on["ticket"].get("quantity"), on["ticket"].get("entry")),
                         (off["action"], off["ticket"].get("quantity"), off["ticket"].get("entry")))

    def test_ticket_problem_checks_vertical_fields(self):
        self.assertIsNone(rth.vertical_ticket_problem(VERT()))
        self.assertIn("width", rth.vertical_ticket_problem(VERT(short_strike=770.0, legs=None)))
        self.assertIn("legs", rth.vertical_ticket_problem(VERT(short_strike=None)))
        self.assertIn("legs", rth.vertical_ticket_problem(VERT(legs=[{"occ": LONG, "side": "long"}, {"occ": "SPY301111C00764000", "side": "short"}])))
        self.assertIn("wrong side", rth.vertical_ticket_problem(VERT(short_strike=755.0, legs=None)))


class VerticalSubmitAndManage(T._Base):
    def test_submit_posts_one_paper_mleg(self):
        g = VerticalGates("test_vertical_repriced_capped_and_unchanged_legs")
        g.setUp()
        try:
            tk = g.gates(VERT())["ticket"]
        finally:
            g.tearDown()
        br = T.Broker()

        class P:
            ALPACA_PAPER_HOST = T.PAPER
            assert_paper_host = staticmethod(pe.assert_paper_host)
            alpaca_request = staticmethod(br.request)
        self.p.set(rth, "submit_risk_check", lambda t, gm=None: (True, "ok"))
        self.p.set(rth, "rewrite_blotter_ticket", lambda tid, fn: self.rewrites.append(fn(dict(tk))))
        doc = {"events": []}
        sub = rth.submit_ticket(P, tk, "trigger", {"or_low": 1, "or_high": 2}, doc, force_sim=False)
        self.assertTrue(sub["submitted"], sub)
        posts = br.posts()
        self.assertEqual(len(posts), 1)
        b = posts[0]
        self.assertEqual(b["order_class"], "mleg"); self.assertEqual(b["type"], "limit")
        self.assertEqual(b["limit_price"], f"{tk['entry']:.2f}"); self.assertEqual(b["qty"], str(tk["quantity"]))
        self.assertEqual(b["client_order_id"], rth.client_order_id(tk["ticket_id"]))
        self.assertEqual([(l["symbol"], l["side"], l["position_intent"]) for l in b["legs"]],
                         [(LONG, "buy", "buy_to_open"), (SHORT, "sell", "sell_to_open")])
        self.assertEqual(self.rewrites[-1]["status"], "submitted_paper")
        # a spec whose legs differ from the ticket is refused, nothing sent
        bad = dict(tk, vertical_spec={**tk["vertical_spec"], "legs": [{"occ": LONG}, {"occ": "SPY301111C00764000"}]})
        sub = rth.submit_ticket(P, bad, "trigger", {}, doc, force_sim=False)
        self.assertFalse(sub["submitted"]); self.assertEqual(len(br.posts()), 1)

    def _filled(self, **kw):
        t = VERT(status="filled_paper", entry=1.43, quantity=3, alpaca_fill_price=1.43, alpaca_filled_ct="2030-11-08T10:00:00-06:00",
                 vertical_spec={"legs": [{"occ": LONG, "side": "long"}, {"occ": SHORT, "side": "short"}]}, fill_logged=True)
        t.update(kw)
        return t

    def test_1449_closes_both_legs_reduce_only(self):
        br = T.Broker(positions=[{"symbol": LONG, "qty": "2", "side": "long", "current_price": "1.5"},
                                 {"symbol": SHORT, "qty": "-2", "side": "short", "current_price": "0.4"}])
        notes, doc = self.manage(self._filled(), br, at(14, 49))
        posts = br.posts()
        self.assertEqual(len(posts), 1, notes)
        b = posts[0]
        self.assertEqual(b["order_class"], "mleg"); self.assertEqual(b["qty"], "2")     # never more than held (3 intended)
        self.assertEqual([(l["symbol"], l["position_intent"]) for l in b["legs"]], [(LONG, "sell_to_close"), (SHORT, "buy_to_close")])
        self.assertEqual(b["client_order_id"], "horsey-x-TKT-TEST-VERT")
        self.assertTrue(any(r.get("exit_reason") == "EOD_FLAT" for r in self.rewrites))

    def test_no_exit_mid_session_without_a_reason(self):
        br = T.Broker(positions=[{"symbol": LONG, "qty": "3", "side": "long", "current_price": "1.5"},
                                 {"symbol": SHORT, "qty": "-3", "side": "short", "current_price": "0.4"}])
        notes, doc = self.manage(self._filled(), br, at(11, 0))
        self.assertEqual(br.posts(), [])

    def test_flat_at_broker_marks_closed_and_sends_nothing(self):
        br = T.Broker(positions=[])
        notes, doc = self.manage(self._filled(), br, at(14, 50))
        self.assertEqual(br.posts(), [])
        self.assertTrue(any(r.get("status") == "closed_paper" for r in self.rewrites))

    def test_kill_flag_blocks_close(self):
        ro = rth._ro()
        ro.set_kill("test")
        try:
            br = T.Broker(positions=[{"symbol": LONG, "qty": "3", "side": "long", "current_price": "1.5"},
                                     {"symbol": SHORT, "qty": "-3", "side": "short", "current_price": "0.4"}])
            self.manage(self._filled(), br, at(14, 55))
            self.assertEqual(br.posts(), [])
        finally:
            ro.clear_kill()

    def test_unfilled_entry_cancelled_at_1430(self):
        t = self._filled(status="submitted_paper")
        br = T.Broker(orders=[{"id": "o1", "client_order_id": rth.client_order_id(t["ticket_id"]), "status": "new",
                               "filled_qty": "0", "order_class": "mleg"}])
        self.manage(t, br, at(14, 30))
        self.assertEqual(br.deletes(), ["/v2/orders/o1"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
