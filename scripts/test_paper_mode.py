#!/usr/bin/env python3
"""Paper data-collection mode tests (Dec 11 2026). SYNTHETIC data, mocked broker, no network, no secrets.
Covers: (1) the paper-only one-contract floor is OFF by default, (2) ON for paper keeps R21 / factors logged,
(3) never applies on a live or unknown path, (4) trade tag fields are written for real paper fills only,
(5) IWM universe gating, (6) the scorecard builder.
Run: python3 scripts/test_paper_mode.py   (one file per run)
"""
import json
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_option_path as T  # noqa: E402  (sets HORSEY_ROOT to a temp dir)
import test_rth_framework_fixes as F  # noqa: E402

rth, pe, gov = T.rth, T.pe, T.gov
pm = rth._pm()
CALL, at, bar = T.CALL, T.at, T.bar
DAY_S = F.DAY_S
LIMITS = Path(T._TMP) / "pod" / "risk" / "limits.json"


def write_limits(**paper):
    LIMITS.write_text(json.dumps({"limits": {"max_risk_per_ticket_pct": 0.5, "max_total_open_risk_pct": 1.5},
                                  "paper_engine": paper}))


class Base(F._FW):
    def setUp(self):
        super().setUp()
        if LIMITS.exists():
            LIMITS.unlink()

    def gates(self, t, meta, host=None, cfg=None, qte=None):
        q = qte or F.quote(1.98, 2.02, delta=0.40, gamma=0.02)

        class QPE(F._TPE):
            @staticmethod
            def alpaca_request(method, h, path, body=None, params=None, timeout=20):
                occ = params["symbols"]
                return {"snapshots": {occ: {"latestQuote": {"bp": q["bid"], "ap": q["ask"], "t": q["t"]},
                                            "greeks": {"delta": q["delta"], "gamma": q["gamma"]}}}}
        if host is not None:
            QPE.ALPACA_PAPER_HOST = host
        bars = T.or_bars(759.0, 760.4) + [bar(9, 50, 761.0, 761.6, 760.9, 761.5)]
        t = {**t, "underlying_target": 766.0, "underlying_stop": 761.0}
        walls = F.latest_walls(756, 761, f"{DAY_S}T09:50:00-0600")
        return rth.arm_time_gates(QPE, t, rth.parse_ticket_rules(t), meta, bars, at(10, 0), {"events": []}, False, walls,
                                  cfg=cfg if cfg is not None else rth.engine_config())


HALF = {"size_factor": 0.5, "size_factors": [0.5], "size_reasons": ["45D net GEX below minus 5B"]}
ONE = dict(quantity=1, actual_dollar_risk=60.0)


class FloorOffByDefault(Base):
    def test_default_config_is_off(self):
        self.assertIs(rth.ENGINE_DEFAULTS["paper_min_one_contract"], False)
        self.assertIs(rth.engine_config()["paper_min_one_contract"], False)

    def test_only_literal_true_turns_it_on(self):
        for v in ("true", 1, "yes", None, [True]):
            p = F.write_cfg(paper_min_one_contract=v)
            self.p.set(rth, "LIMITS_PATH", p)
            self.assertIs(rth.engine_config()["paper_min_one_contract"], False, v)
        self.p.set(rth, "LIMITS_PATH", F.write_cfg(paper_min_one_contract=True))
        self.assertIs(rth.engine_config()["paper_min_one_contract"], True)

    def test_sizes_to_zero_as_before(self):
        g = self.gates(CALL(**ONE), HALF)
        self.assertEqual(g["action"], "skip"); self.assertEqual(g["kind"], "ENTRY_SKIPPED")
        self.assertIn("rounds 1 to 0", g["why"])

    def test_missing_or_broken_limits_file_is_off(self):
        self.p.set(rth, "LIMITS_PATH", Path(T._TMP) / "nope.json")
        self.assertIs(rth.engine_config()["paper_min_one_contract"], False)
        self.assertIs(pm.load_flag(Path(T._TMP) / "nope.json"), False)

    def test_sizer_blocks_when_off(self):
        t = size(vix=26.0)
        self.assertEqual(t["quantity"], 0); self.assertIn("rounds to 0", " ".join(t["errors"]))
        self.assertIs(t["paper_floor_applied"], False)


def size(vix=26.0, symbol="SPY", instrument="option_call"):
    a = types.SimpleNamespace(instrument=instrument, direction="long", strategy_agent="cio", min_rr=3.0, entry=2.0, stop=1.4,
                              target1=3.8, target2=5.0, override_cap=False, risk_pct=0.5, drawdown_mode=False, underlying=769.0,
                              symbol=symbol, time_stop="45m if no follow-through", equity=13000.0)
    m = {"vix": vix, "spy": 760.0, "sma200": 700.0, "put_wall_0dte": 750.0, "call_wall_0dte": 770.0}
    return pe.size_ticket(a, m)


class FloorOnForPaper(Base):
    def cfg_on(self):
        return {**rth.engine_config(), "paper_min_one_contract": True}

    def test_floor_gives_one_contract_and_logs_factors(self):
        g = self.gates(CALL(**ONE), HALF, cfg=self.cfg_on())
        self.assertEqual(g["action"], "submit", g["why"])
        tk = g["ticket"]
        self.assertEqual(tk["quantity"], 1)
        self.assertEqual(tk["factor_sized_qty"], 0)
        self.assertIs(tk["paper_floor_applied"], True)
        self.assertEqual(tk["size_factor"], 0.5)                       # R21 still computed
        names = [(f["factor"], f["multiplier"]) for f in tk["active_rule_factors"]]
        self.assertIn(("45D net GEX below minus 5B", 0.5), names)
        self.assertAlmostEqual(tk["actual_dollar_risk"], round((tk["entry"] - tk["stop"]) * 1 * 100, 2))

    def test_floor_not_used_when_factors_leave_a_contract(self):
        g = self.gates(CALL(quantity=4, actual_dollar_risk=240.0), HALF, cfg=self.cfg_on())
        tk = g["ticket"]
        self.assertEqual((g["action"], tk["quantity"], tk["factor_sized_qty"], tk["paper_floor_applied"]), ("submit", 2, 2, False))

    def test_floor_never_exceeds_staged_size(self):
        q = pm.apply_floor(0, 0, True, True)
        self.assertEqual(q, {"qty": 0, "floor_applied": False, "factor_sized_qty": 0})   # unaffordable stays 0
        self.assertEqual(pm.apply_floor(0, 3, True, True)["qty"], 1)
        self.assertEqual(pm.apply_floor(2, 3, True, True)["qty"], 2)

    def test_quarter_and_stacked_halves_floor_to_one(self):
        meta = {"size_factor": 0.25, "size_factors": [0.5, 0.5, 0.5], "size_reasons": ["a", "b", "c"]}
        g = self.gates(CALL(quantity=3, actual_dollar_risk=180.0), meta, cfg=self.cfg_on())
        self.assertEqual((g["ticket"]["quantity"], g["ticket"]["factor_sized_qty"]), (1, 0))

    def test_sizer_floor_only_when_unthrottled_budget_buys_a_contract(self):
        write_limits(paper_min_one_contract=True)
        t = size(vix=26.0)                     # half throttle -> 0, unthrottled -> 1
        self.assertEqual((t["quantity"], t["factor_sized_qty"], t["paper_floor_applied"]), (1, 0, True))
        self.assertEqual(t["errors"], [])
        self.assertEqual(t["active_rule_factors"][0]["multiplier"], 0.5)
        t2 = size(vix=20.0)                    # no throttle: normal 1 contract, floor not used
        self.assertEqual((t2["quantity"], t2["paper_floor_applied"]), (1, False))
        a_small = types.SimpleNamespace(instrument="option_call", direction="long", strategy_agent="cio", min_rr=3.0, entry=2.0,
                                        stop=1.4, target1=3.8, target2=5.0, override_cap=False, risk_pct=0.5, drawdown_mode=False,
                                        underlying=760.0, symbol="SPY", time_stop="x", equity=5000.0)   # budget cannot buy 1
        t3 = pe.size_ticket(a_small, {"vix": 20.0, "spy": 760.0, "sma200": 700.0, "put_wall_0dte": 750.0, "call_wall_0dte": 770.0})
        self.assertEqual(t3["quantity"], 0); self.assertTrue(t3["errors"])


class FloorNeverTouchesLive(Base):
    def cfg_on(self):
        return {**rth.engine_config(), "paper_min_one_contract": True}

    def test_context_check(self):
        P = pm.is_paper_context
        self.assertTrue(P("https://paper-api.alpaca.markets", {}))
        for host in ("https://api.alpaca.markets", None, "", "https://api.robinhood.com", 5):
            self.assertFalse(P(host, {}), host)
        for k, v in (("execution_source", "robinhood_live"), ("execution_mode", "live"), ("account_mode", "real_money"),
                     ("venue", "Robinhood"), ("broker", "live broker"), ("live", True), ("real_money", True)):
            self.assertFalse(P("https://paper-api.alpaca.markets", {k: v}), k)

    def test_live_host_never_floors_even_with_flag_on(self):
        g = self.gates(CALL(**ONE), HALF, host="https://api.alpaca.markets", cfg=self.cfg_on())
        self.assertEqual(g["action"], "skip")

    def test_live_marked_ticket_never_floors(self):
        for mark in ({"execution_source": "robinhood_live"}, {"live": True}, {"account_mode": "live"}):
            g = self.gates(CALL(**ONE, **mark), HALF, cfg=self.cfg_on())
            self.assertEqual(g["action"], "skip", mark)

    def test_no_pe_host_fails_closed(self):
        class NoHost(F._TPE):
            ALPACA_PAPER_HOST = None
        bars = T.or_bars(759.0, 760.4) + [bar(9, 50, 761.0, 761.6, 760.9, 761.5)]
        t = {**CALL(**ONE), "underlying_target": 766.0, "underlying_stop": 761.0}
        q = F.quote(1.98, 2.02, delta=0.40, gamma=0.02)

        class QPE(NoHost):
            @staticmethod
            def alpaca_request(method, h, path, body=None, params=None, timeout=20):
                o = params["symbols"]
                return {"snapshots": {o: {"latestQuote": {"bp": q["bid"], "ap": q["ask"], "t": q["t"]}, "greeks": {"delta": 0.4, "gamma": 0.02}}}}
        g = rth.arm_time_gates(QPE, t, rth.parse_ticket_rules(t), HALF, bars, at(10, 0), {"events": []}, False,
                               F.latest_walls(756, 761, f"{DAY_S}T09:50:00-0600"), cfg=self.cfg_on())
        self.assertEqual(g["action"], "skip")

    def test_stock_ticket_unaffected_by_sizer_floor(self):
        write_limits(paper_min_one_contract=True)
        t = size(vix=26.0, instrument="stock")
        self.assertIs(t["paper_floor_applied"], False)

    def test_sizer_floor_off_for_non_paper_marker(self):
        self.assertEqual(pm.apply_floor(0, 2, True, False)["qty"], 0)
        self.assertEqual(pm.apply_floor(0, 2, False, True)["qty"], 0)
        self.assertEqual(pm.apply_floor(0, 2, "true", True)["qty"], 0)   # not a literal True


class TagFields(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(T._TMP) / "track"
        self.tmp.mkdir(exist_ok=True)
        self.trades = self.tmp / "trades_tags.jsonl"
        self.trades.write_text("")
        self.orig = gov.TRADES
        gov.TRADES = self.trades

    def tearDown(self):
        gov.TRADES = self.orig

    def review(self, **kw):
        r = {"originating_specialist_id": gov.ITT_ID, "originating_specialist_name": "Intraday Tape & Gamma Tactician",
             "symbol": "SPY", "instrument": "option_call", "direction": "long", "quantity": 1, "entry_price": 1.2, "exit_price": 1.8,
             "stop_price": 0.6, "realized_pnl_dollars": 60.0, "realized_r": 1.0, "opened_ct": "2030-11-08T10:00:00-0600",
             "closed_ct": "2030-11-08T10:30:00-0600", "exit_reason": "target1"}
        r.update(kw)
        return r

    def real_ticket(self, **kw):
        t = {"ticket_id": "TKT-TAG-1", "status": "closed_paper", "alpaca_order_id": "abc", "leg_name": "Strong-row PC reclaim",
             "regime_tags": ["short_gamma_backwardation"], "strategy_agent": gov.ITT_ID,
             "active_rule_factors": [{"factor": "RVOL half tier", "multiplier": 0.5}], "factor_sized_qty": 0,
             "paper_floor_applied": True, "quantity": 1}
        t.update(kw)
        return t

    def test_real_paper_fill_is_tagged(self):
        rec = gov.log_track_trade("TKT-TAG-1", self.review(), self.real_ticket())
        self.assertEqual(rec["setup_type"], "Strong-row PC reclaim")
        self.assertEqual(rec["regime_tags"], ["short_gamma_backwardation"])
        self.assertEqual(rec["active_rule_factors"], [{"factor": "RVOL half tier", "multiplier": 0.5}])
        self.assertEqual(rec["specialist"], "Intraday Tape & Gamma Tactician")
        self.assertEqual((rec["actual_qty"], rec["factor_sized_qty"], rec["r_multiple"], rec["paper_floor_applied"]), (1, 0, 1.0, True))
        self.assertEqual(json.loads(self.trades.read_text().splitlines()[0])["setup_type"], "Strong-row PC reclaim")

    def test_unknown_when_not_derivable(self):
        rec = gov.log_track_trade("TKT-TAG-2", self.review(), {"ticket_id": "TKT-TAG-2", "status": "closed_paper",
                                                               "alpaca_order_id": "x", "strategy_agent": gov.ITT_ID, "tag": "PAPER_TICKET"})
        self.assertEqual(rec["setup_type"], "ITT-ORB-SHORT-GAMMA")   # from the rule id; shown as a plain label
        self.assertEqual(rec["regime_tags"], ["short_gamma_backwardation"])  # from rule id ITT-ORB-SHORT-GAMMA
        self.assertEqual(rec["active_rule_factors"], [{"factor": "unknown", "multiplier": None}])
        self.assertEqual(pm.derive_regime_tags({"rule_id": "X"}), ["unknown"])

    def test_derivation_uses_only_the_rows_own_notes(self):
        row = {"setup": "PC reclaim", "regime_note": "Short gamma backwardation, below the 200 SMA", "specialist_name": "x"}
        tg = pm.trade_tags(row, "Intraday Tape & Gamma Tactician")
        self.assertEqual(tg["setup_type"], "PC reclaim")
        self.assertEqual(tg["regime_tags"], ["short_gamma_backwardation", "below_200sma"])
        self.assertEqual(pm.trade_tags({"qty": 1}, "S")["setup_type"], "unknown")        # nothing derivable -> unknown, never invented
        self.assertEqual(pm.trade_tags({"qty": 1}, "S")["regime_tags"], ["unknown"])
        self.assertEqual(pm.trade_tags({"regime_tags": "positive_gamma_contango, below_200sma"}, "S")["regime_tags"],
                         ["positive_gamma_contango", "below_200sma"])

    def test_simulated_rows_are_not_tagged(self):
        rec = gov.log_track_trade("TKT-SIM-1", self.review(), {"ticket_id": "TKT-SIM-1", "status": "closed_blotter", "strategy_agent": gov.ITT_ID})
        self.assertNotIn("setup_type", rec); self.assertNotIn("regime_tags", rec)
        self.assertFalse(pm.is_tagged(rec))

    def test_old_rows_show_untagged(self):
        old = {"outcome": "scratch", "realized_r": 0.0, "realized_pnl_dollars": 0.0, "closed_ct": "2030-11-08T09:00:00-0600"}
        sc = pm.build_scorecard([old], datetime(2030, 11, 8, 12, tzinfo=T.CT))
        self.assertEqual([r["label"] for r in sc["all"]["by_setup"]], ["Untagged"])
        self.assertEqual([r["label"] for r in sc["all"]["by_regime"]], ["Untagged"])
        self.assertEqual([r["label"] for r in sc["all"]["by_specialist"]], ["Untagged"])
        self.assertEqual(sc["all"]["tagged"], 0)

    def test_scorecard_file_written_on_rebuild(self):
        gov.log_track_trade("TKT-TAG-1", self.review(), self.real_ticket())
        sp = self.tmp / "sc.json"
        orig = gov.SCORECARD_JSON; gov.SCORECARD_JSON = sp
        try:
            doc = gov.rebuild_paper_scorecard()
        finally:
            gov.SCORECARD_JSON = orig
        self.assertEqual(doc["all"]["tagged"], 1)
        self.assertTrue(sp.exists())


class UniverseIWM(Base):
    def test_default_universe_has_spy_and_iwm(self):
        self.assertEqual(rth.engine_config()["paper_universe"], ["SPY", "IWM"])
        self.assertEqual(pm.universe_symbols({"paper_universe": ["bad symbol!"]}), ["SPY", "IWM"])

    def test_iwm_is_held_until_a_feed_exists(self):
        self.assertTrue(pm.feed_pending("IWM")); self.assertFalse(pm.feed_pending("SPY")); self.assertFalse(pm.feed_pending("NVDA"))
        g = pm.universe_gate(CALL(symbol="IWM", occ_symbol="IWM301108C00220000"), rth.engine_config(), at(10, 0).date())
        self.assertEqual((g["ok"], g["code"]), (False, "FEED_PENDING"))
        self.assertTrue(pm.universe_gate(CALL(), rth.engine_config(), at(10, 0).date())["ok"])

    def test_dte_range_for_non_spy_universe(self):
        class Ready(types.SimpleNamespace):
            pass
        orig = pm.FEED_READY
        pm.FEED_READY = frozenset({"SPY", "IWM"})
        try:
            ok = pm.universe_gate(CALL(symbol="IWM", option_expiration="2030-11-13"), None, at(10, 0).date())
            bad = pm.universe_gate(CALL(symbol="IWM", option_expiration="2030-11-20"), None, at(10, 0).date())
            spy = pm.universe_gate(CALL(option_expiration="2030-11-20"), None, at(10, 0).date())
        finally:
            pm.FEED_READY = orig
        self.assertTrue(ok["ok"]); self.assertEqual(bad["code"], "DTE_OUT_OF_RANGE"); self.assertTrue(spy["ok"])

    def test_sizer_check5_fails_closed_for_iwm_only(self):
        t = size(symbol="IWM")
        c5 = [c for c in t["firewall"] if c["id"] == 5][0]
        self.assertFalse(c5["pass"]); self.assertEqual(t["verdict"], "BLOCKED")
        self.assertTrue([c for c in size(symbol="SPY")["firewall"] if c["id"] == 5][0]["pass"])


class Scorecard(unittest.TestCase):
    NOW = datetime(2030, 11, 8, 15, 0, tzinfo=T.CT)       # a Friday

    def row(self, setup, regimes, spec, r, pnl, day="2030-11-08", floor=False, aq=1, fq=None):
        return {"outcome": "win" if r > 0.15 else "loss" if r < -0.15 else "scratch", "realized_r": r, "realized_pnl_dollars": pnl,
                "closed_ct": f"{day}T10:00:00-0600", "setup_type": setup, "regime_tags": regimes, "specialist": spec,
                "active_rule_factors": [], "actual_qty": aq, "qty": aq, "factor_sized_qty": aq if fq is None else fq,
                "paper_floor_applied": floor, "r_multiple": r}

    def test_empty_state(self):
        sc = pm.build_scorecard([], self.NOW)
        self.assertEqual((sc["week"]["tagged"], sc["all"]["tagged"], sc["week"]["factor_compare"]["verdict"]), (0, 0, "none"))

    def test_week_vs_all_time_and_groups(self):
        rows = [self.row("Reclaim", ["short_gamma_backwardation"], "Tactician", 1.5, 90),
                self.row("Reclaim", ["short_gamma_backwardation", "below_200sma"], "Tactician", -1.0, -60),
                self.row("Breakout", ["positive_gamma_contango"], "Macro", 0.0, 0, day="2030-10-28")]
        sc = pm.build_scorecard(rows, self.NOW)
        self.assertEqual((sc["week"]["closed"], sc["all"]["closed"]), (2, 3))
        s = {r["label"]: r for r in sc["week"]["by_setup"]}
        self.assertEqual((s["Reclaim"]["trades"], s["Reclaim"]["win_rate"], s["Reclaim"]["avg_r"], s["Reclaim"]["pnl"]), (2, 0.5, 0.25, 30.0))
        reg = {r["label"]: r["trades"] for r in sc["week"]["by_regime"]}
        self.assertEqual(reg, {"Short-gamma backwardation": 2, "Below the 200-day average": 1})
        self.assertNotIn("_", json.dumps([r["label"] for k in ("by_setup", "by_regime", "by_specialist") for r in sc["all"][k]]))

    def test_half_size_comparison(self):
        rows = [self.row("A", ["x"], "S", -1.0, -50, floor=True, aq=1, fq=0),    # factors would have skipped a loser
                self.row("B", ["x"], "S", 2.0, 100)]
        c = pm.build_scorecard(rows, self.NOW)["week"]["factor_compare"]
        self.assertEqual((c["actual_r"], c["factor_sized_r"], c["verdict"], c["floor_trades"]), (1.0, 2.0, "yes", 1))
        rows[0] = self.row("A", ["x"], "S", 3.0, 150, floor=True, aq=1, fq=0)
        c = pm.build_scorecard(rows, self.NOW)["week"]["factor_compare"]
        self.assertEqual((c["actual_r"], c["factor_sized_r"], c["verdict"]), (5.0, 2.0, "no"))
        c = pm.build_scorecard([rows[1]], self.NOW)["week"]["factor_compare"]
        self.assertEqual(c["verdict"], "same")

    def test_open_rows_not_counted_as_closed_and_labels_clean(self):
        open_row = {"ticket_id": "t", "setup_type": "UUID 0f8fad5b-d9cb-469f-a165-70867728950e", "closed_ct": None,
                    "opened_ct": "2030-11-08T09:00:00-0600"}
        sc = pm.build_scorecard([open_row], self.NOW)
        self.assertEqual((sc["week"]["closed"], sc["week"]["open"]), (0, 1))
        self.assertEqual(pm.plain_label("SPY301108C00760000"), "Unknown")
        self.assertEqual(pm.plain_label("pod/x.json"), "Unknown")
        self.assertEqual(pm.plain_label("short_gamma_backwardation"), "Short-gamma backwardation")


class FloorPlusStopPolicyV2WorstCaseCap(Base):
    """CEO Dec 11 2026: paper floor ON + stop policy v2 default for paper. The $550 per-ticket worst-case cap
    (premium x qty x 100) must still hold."""

    def test_code_default_v2_off(self):
        self.assertIs(rth.ENGINE_DEFAULTS["stop_policy_v2"], False)
        for v in ("true", 1, "v2", None):
            self.assertFalse(pm.stop_policy_v2_from_config({"stop_policy_v2": v}), v)
        self.assertTrue(pm.stop_policy_v2_from_config({"stop_policy_v2": True}))

    def test_helper_grid_never_exceeds_cap(self):
        prems = [0.05, 0.5, 1.0, 1.83, 2.0, 2.75, 3.0, 4.15, 5.49, 5.50, 5.51, 6.0, 9.17, 12.0]
        for prem in prems:
            for full in range(0, 8):
                for fs in range(0, 8):
                    r = pm.floor_then_cap(fs, full, True, True, prem, True)
                    self.assertLessEqual(r["qty"], max(fs, 1 if (fs < 1 and full >= 1) else fs))
                    self.assertLessEqual(prem * 100 * r["qty"], 550.0 + 1e-9, (prem, fs, full, r))
                    if prem * 100 > 550.0:
                        self.assertEqual(r["qty"], 0, (prem, fs, full))

    def test_cap_never_raises_and_fails_closed_on_bad_premium(self):
        self.assertEqual(pm.cap_worst_case(1, 2.0)["qty"], 1)
        self.assertEqual(pm.cap_worst_case(5, 2.0)["qty"], 2)      # 3 x $200 = $600 > 550
        self.assertEqual(pm.cap_worst_case(3, 5.50)["qty"], 1)
        self.assertEqual(pm.cap_worst_case(3, 5.51)["qty"], 0)
        for bad in (None, 0, -1, "x"):
            self.assertEqual(pm.cap_worst_case(2, bad)["qty"], 0, bad)

    def test_not_applied_outside_paper_or_without_v2(self):
        self.assertEqual(pm.floor_then_cap(3, 3, True, False, 6.0, True)["qty"], 3)
        self.assertEqual(pm.floor_then_cap(3, 3, True, True, 6.0, False)["qty"], 3)

    def test_engine_floor_plus_v2_respects_cap(self):
        cfg = {**rth.engine_config(), "paper_min_one_contract": True, "stop_policy_v2": True}
        g = self.gates(CALL(**ONE), HALF, cfg=cfg)
        self.assertEqual(g["action"], "submit", g["why"])
        tk = g["ticket"]
        self.assertEqual(tk["quantity"], 1)
        self.assertLessEqual(float(tk["entry"]) * 100 * tk["quantity"], 550.0)

    def test_engine_v2_caps_multi_contract_size(self):
        cfg = {**rth.engine_config(), "paper_min_one_contract": True, "stop_policy_v2": True}
        full = {"size_factor": 1.0, "size_factors": [], "size_reasons": []}
        for q, prem, want in ((4, 3.0, 1), (4, 2.0, 2), (6, 2.0, 2), (3, 4.5, 1)):
            qt = F.quote(prem - 0.02, prem + 0.02, delta=0.40, gamma=0.02)
            g = self.gates(CALL(quantity=q, actual_dollar_risk=240.0), full, cfg=cfg, qte=qt)
            self.assertEqual(g["action"], "submit", g["why"])
            tk = g["ticket"]
            self.assertEqual(tk["quantity"], want, (q, prem))
            self.assertIs(tk["worst_case_cap_applied"], True)
            self.assertLessEqual(float(tk["entry"]) * 100 * tk["quantity"], 550.0)
            off = self.gates(CALL(quantity=q, actual_dollar_risk=240.0), full, cfg={**cfg, "stop_policy_v2": False}, qte=qt)
            self.assertGreaterEqual(off["ticket"]["quantity"], tk["quantity"])   # cap only tightens

    def test_engine_v2_floor_rejects_when_one_contract_exceeds_cap(self):
        cfg = {**rth.engine_config(), "paper_min_one_contract": True, "stop_policy_v2": True}
        g = self.gates(CALL(quantity=2, actual_dollar_risk=240.0), HALF, cfg=cfg,
                       qte=F.quote(5.98, 6.02, delta=0.40, gamma=0.02))
        self.assertEqual(g["action"], "skip", g["why"])
        self.assertIn("$550", g["why"])

    def test_engine_v2_off_unchanged(self):
        cfg = {**rth.engine_config(), "paper_min_one_contract": True}
        g = self.gates(CALL(**ONE), HALF, cfg=cfg)
        self.assertEqual((g["action"], g["ticket"]["quantity"]), ("submit", 1), g["why"])
        self.assertIs(g["ticket"]["worst_case_cap_applied"], False)

    def test_engine_live_host_not_touched_by_v2_cap(self):
        cfg = {**rth.engine_config(), "paper_min_one_contract": True, "stop_policy_v2": True}
        g = self.gates(CALL(quantity=4, actual_dollar_risk=240.0), {"size_factor": 1.0, "size_factors": [], "size_reasons": []},
                       host="https://api.alpaca.markets", cfg=cfg)
        if g["action"] == "submit":
            self.assertIs(g["ticket"]["worst_case_cap_applied"], False)


class OpsErrorRowsExcluded(unittest.TestCase):
    """OPS_ERROR rows (e.g. the Dec 11 accidental short) stay in the trade log but are not strategy trades:
    excluded from scorecard closed/open counts, from strategy P&L, and from the weekly summary."""
    NOW = datetime(2026, 12, 11, 16, 0, tzinfo=__import__("zoneinfo").ZoneInfo("America/Chicago"))

    def rows(self):
        base = {"execution_source": "alpaca_paper", "specialist": "Intraday Tape & Gamma Tactician",
                "regime_tags": ["short_gamma_backwardation"], "active_rule_factors": []}
        return [
            {**base, "ticket_id": "S1", "setup_type": "Pin rejection fade", "opened_ct": "2026-12-11T12:20:17-0600",
             "closed_ct": "2026-12-11T12:47:13-0600", "outcome": "loss", "realized_r": -1.12, "realized_pnl_dollars": -141.0},
            {**base, "ticket_id": "S2", "setup_type": "Put-wall break", "opened_ct": "2026-12-11T13:45:13-0600",
             "closed_ct": "2026-12-11T14:53:59-0600", "outcome": "win", "realized_r": 0.27, "realized_pnl_dollars": 50.0},
            {"ticket_id": "OPS", "execution_source": "alpaca_paper", "ops_error": True, "exclude_from_strategy": True,
             "tag": "OPS_ERROR", "opened_ct": "2026-12-11T14:55:39-0600", "closed_ct": "2026-12-11T14:56:43-0600",
             "outcome": "ops_error", "realized_r": None, "realized_pnl_dollars": -14.0},
        ]

    def test_scorecard_counts_and_pnl_exclude_ops_error(self):
        sc = pm.build_scorecard(self.rows(), self.NOW, True)
        for per in ("week", "all"):
            p = sc[per]
            self.assertEqual((p["closed"], p["open"]), (2, 0), per)          # not closed, not shown as open
            self.assertEqual(p["overall"]["trades"], 2, per)
            self.assertEqual(p["overall"]["pnl"], -91.0, per)                # -141 + 50; the -14 ops loss is excluded
        without = pm.build_scorecard(self.rows()[:2], self.NOW, True)
        self.assertEqual(sc["week"], without["week"])
        self.assertEqual(sc["all"], without["all"])

    def test_ops_row_with_loss_outcome_still_excluded(self):
        rows = self.rows()
        rows[2]["outcome"] = "loss"                                         # even if mislabelled as a loss
        p = pm.build_scorecard(rows, self.NOW, True)["week"]
        self.assertEqual((p["closed"], p["overall"]["pnl"]), (2, -91.0))

    def test_weekly_summary_excludes_ops_error(self):
        path = gov.TRADES
        path.parent.mkdir(parents=True, exist_ok=True)
        saved = path.read_text(encoding="utf-8") if path.exists() else None
        try:
            path.write_text("".join(json.dumps(r) + "\n" for r in self.rows()), encoding="utf-8")
            doc = gov.rebuild_weekly_summary()
            self.assertEqual(doc["cumulative"]["closed_trades"], 2)
            path.write_text("".join(json.dumps(r) + "\n" for r in self.rows()[:2]), encoding="utf-8")
            ref = gov.rebuild_weekly_summary()
            for k in ("cumulative", "week"):
                self.assertEqual(doc[k], ref[k], k)
        finally:
            if saved is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(saved, encoding="utf-8")
            gov.rebuild_weekly_summary()

class SitOutScoreAndTag(unittest.TestCase):
    """Sit-out score (display and record-keeping only): each day's realized P&L vs $0 for staying flat, a running total,
    and the A-grade / quota tag. The tag rule is documented at pm.entry_grade."""
    NOW = datetime(2030, 11, 8, 15, 0, tzinfo=T.CT)       # a Friday

    def trade(self, day, pnl, tag=None, hh=10):
        r = {"outcome": "win" if pnl > 0 else "loss" if pnl < 0 else "flat", "realized_pnl_dollars": pnl,
             "closed_ct": f"{day}T{hh:02d}:00:00-0600", "setup_type": "S", "regime_tags": ["x"], "specialist": "D",
             "active_rule_factors": [], "realized_r": 0.1 if pnl > 0 else -0.1}
        if tag:
            r["entry_tag"] = tag
        return r

    # ---- the tag rule
    def test_constants_mirror_the_runner_gates(self):
        import _composite as C, _entry_gates as G
        self.assertEqual(pm.A_GRADE_COMPOSITE, C.LEAN_CUT)
        self.assertEqual(pm.A_GRADE_COMPOSITE, G.TREND_GRADE_COMPOSITE)
        self.assertEqual((pm.DAILY_TARGET_MIN, pm.DAILY_TARGET_MAX), (2, 4))

    def test_a_grade_needs_aligned_composite_at_or_above_cut_and_trend(self):
        g = pm.entry_grade(0.95, "long", True)
        self.assertEqual((g["entry_tag"], g["entry_gate_margin"], g["entry_composite"], g["entry_trend_confirmed"]), ("a_grade", 0.06, 0.95, True))
        self.assertEqual(pm.entry_grade(0.89, "long", True)["entry_tag"], "a_grade")           # exactly at the cut counts
        self.assertEqual(pm.entry_grade(-1.2, "short", True)["entry_tag"], "a_grade")           # short: negative composite is aligned
        self.assertEqual(pm.entry_grade(-1.2, "short", True)["entry_gate_margin"], 0.31)

    def test_quota_when_weak_opposed_or_trend_unconfirmed(self):
        q = pm.entry_grade(0.5, "long", True)
        self.assertEqual((q["entry_tag"], q["entry_gate_margin"]), ("quota", -0.39))
        self.assertEqual(pm.entry_grade(0.8899, "long", True)["entry_tag"], "quota")
        self.assertEqual(pm.entry_grade(1.4, "long", False)["entry_tag"], "quota")              # strong but trend not confirmed
        self.assertEqual(pm.entry_grade(1.4, "long", None)["entry_tag"], "quota")
        o = pm.entry_grade(1.4, "short", True)                                                  # strong but pointing the other way
        self.assertEqual((o["entry_tag"], o["entry_gate_margin"]), ("quota", -2.29))

    def test_not_graded_when_nothing_was_recorded(self):
        for c, d in ((None, "long"), ("x", "long"), (float("nan"), "long"), (0.9, None), (0.9, "sideways")):
            self.assertEqual(pm.entry_grade(c, d, True)["entry_tag"], "ungraded", (c, d))
        self.assertEqual(pm.row_tag({}), "ungraded"); self.assertEqual(pm.row_tag({"entry_tag": "bogus"}), "ungraded")
        self.assertEqual(pm.row_tag({"entry_tag": "quota"}), "quota")

    def test_tagging_is_deterministic(self):
        self.assertEqual(pm.entry_grade(0.93, "long", True), pm.entry_grade(0.93, "long", True))

    # ---- the sit-out math
    def test_empty_has_no_days(self):
        s = pm.build_scorecard([], self.NOW)["week"]["sitout"]
        self.assertEqual((s["days"], s["totals"]["trades"], s["totals"]["pnl"], s["totals"]["vs_flat"]), ([], 0, 0, 0))

    def test_day_vs_flat_and_running_total(self):
        rows = [self.trade("2030-11-04", -262.0), self.trade("2030-11-05", 100.0, "a_grade"),
                self.trade("2030-11-05", -30.0, "quota", hh=11), self.trade("2030-11-06", 0.0, "quota"),
                self.trade("2030-11-07", 50.0, "a_grade")]
        so = pm.build_scorecard(rows, self.NOW)["week"]["sitout"]
        d = {x["date"]: x for x in so["days"]}
        self.assertEqual([x["date"] for x in so["days"]], ["2030-11-04", "2030-11-05", "2030-11-06", "2030-11-07"])
        self.assertEqual((d["2030-11-04"]["pnl"], d["2030-11-04"]["flat"], d["2030-11-04"]["vs_flat"], d["2030-11-04"]["result"]), (-262.0, 0.0, -262.0, "behind"))
        self.assertEqual((d["2030-11-05"]["pnl"], d["2030-11-05"]["result"], d["2030-11-05"]["trades"]), (70.0, "ahead", 2))
        self.assertEqual(d["2030-11-06"]["result"], "even")          # a zero-P&L ("flat") trade counts as a closed trade
        self.assertEqual([x["running"] for x in so["days"]], [-262.0, -192.0, -192.0, -142.0])
        self.assertTrue(all(x["running_flat"] == 0.0 for x in so["days"]))
        t = so["totals"]
        self.assertEqual((t["days"], t["trades"], t["pnl"], t["vs_flat"], t["days_ahead"], t["days_behind"], t["days_even"]), (4, 5, -142.0, -142.0, 2, 1, 1))
        self.assertEqual(so["days"][-1]["running"], t["pnl"])

    def test_target_band_counts_two_to_four_a_day(self):
        rows = [self.trade("2030-11-04", 1.0)] + [self.trade("2030-11-05", 1.0, hh=h) for h in (9, 10)] \
            + [self.trade("2030-11-06", 1.0, hh=h) for h in (9, 10, 11, 12)] + [self.trade("2030-11-07", 1.0, hh=h) for h in range(8, 13)]
        so = pm.build_scorecard(rows, self.NOW)["week"]["sitout"]
        self.assertEqual([x["target"] for x in so["days"]], ["under", "in", "in", "over"])
        self.assertEqual(so["totals"]["days_on_target"], 2)

    def test_tag_split_and_ungraded_older_records(self):
        rows = [self.trade("2030-11-05", 100.0, "a_grade"), self.trade("2030-11-05", -40.0, "quota"),
                self.trade("2030-11-05", -10.0, "quota"), self.trade("2030-11-05", -5.0)]
        so = pm.build_scorecard(rows, self.NOW)["week"]["sitout"]
        bt = {b["tag"]: b for b in so["by_tag"]}
        self.assertEqual((bt["a_grade"]["trades"], bt["a_grade"]["pnl"], bt["a_grade"]["wins"]), (1, 100.0, 1))
        self.assertEqual((bt["quota"]["trades"], bt["quota"]["pnl"]), (2, -50.0))
        self.assertEqual((bt["ungraded"]["trades"], bt["ungraded"]["pnl"]), (1, -5.0))
        self.assertEqual(sum(b["pnl"] for b in so["by_tag"]), so["totals"]["pnl"])
        day = so["days"][0]
        self.assertEqual((day["a_grade"], day["quota"], day["ungraded"]), (1, 2, 1))
        self.assertEqual({b["label"] for b in so["by_tag"]}, {"A-grade trigger", "Taken to meet the quota", "Not graded (older record)"})

    def test_day_is_the_chicago_close_date_and_unpriced_rows_are_not_scored(self):
        late = self.trade("2030-11-05", 10.0); late["closed_ct"] = "2030-11-05T23:30:00-0600"
        utc = self.trade("2030-11-05", 10.0); utc["closed_ct"] = "2030-11-06T04:30:00+00:00"       # 22:30 Nov 5 in Chicago
        nop = self.trade("2030-11-05", 0.0); nop.pop("realized_pnl_dollars")
        so = pm.build_scorecard([late, utc, nop], self.NOW)["week"]["sitout"]
        self.assertEqual([x["date"] for x in so["days"]], ["2030-11-05"]); self.assertEqual(so["unpriced"], 1)
        self.assertEqual(so["days"][0]["trades"], 2)

    def test_open_trades_and_ops_errors_are_left_out(self):
        op = {"outcome": "open", "realized_pnl_dollars": 99.0, "closed_ct": "2030-11-05T10:00:00-0600"}
        ops = dict(self.trade("2030-11-05", -14.0), ops_error=True)
        so = pm.build_scorecard([op, ops, self.trade("2030-11-05", 5.0)], self.NOW)["week"]["sitout"]
        self.assertEqual((so["totals"]["trades"], so["totals"]["pnl"]), (1, 5.0))

    def test_week_and_all_time_split(self):
        now = datetime(2030, 11, 12, 16, 0, tzinfo=T.CT)                                         # Tuesday of the next week
        rows = [self.trade("2030-11-05", -262.0), self.trade("2030-11-11", 30.0, "a_grade")]
        sc = pm.build_scorecard(rows, now)
        self.assertEqual((sc["week"]["sitout"]["totals"]["pnl"], sc["all"]["sitout"]["totals"]["pnl"]), (30.0, -232.0))
        self.assertEqual(sc["all"]["sitout"]["totals"]["days_behind"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
