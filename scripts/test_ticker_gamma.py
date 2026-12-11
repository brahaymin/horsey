#!/usr/bin/env python3
"""Tests for the ticker gamma monitor core (IWM parity), the sync hook and the Pod Desk guard labels.
System Python (no scipy). Run: python3 scripts/test_ticker_gamma.py"""
import datetime as dt, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _ticker_gamma_core as core  # noqa: E402

NY, CT = ZoneInfo("America/New_York"), ZoneInfo("America/Chicago")
NOW = dt.datetime(2026, 12, 11, 20, 0, tzinfo=dt.timezone.utc)  # Fri 2:00 PM CT


def opt(root, exp, cp, strike, oi=100, g=0.05, vol=10, iv=0.2, bid=1.0, ask=1.2):
    return {"option": "%s%s%s%08d" % (root, exp, cp, int(strike * 1000)), "open_interest": oi, "gamma": g, "volume": vol,
            "iv": iv, "delta": 0.5 if cp == "C" else -0.5, "bid": bid, "ask": ask}


def chain(opts, price=264.0):
    return {"timestamp": "2026-12-11 20:00:00", "data": {"current_price": price, "options": opts}}


class Core(unittest.TestCase):
    def test_parse_chain_root_and_expiry_filters(self):
        j = chain([opt("IWM", "261211", "C", 265), opt("IWM", "261214", "C", 265), opt("B1I", "261214", "C", 265),
                   opt("IWM", "261210", "P", 260), opt("IWM", "261214", "P", 260, g=None)])
        rows, ex = core.parse_chain(j, NOW, "IWM")
        self.assertEqual([r["expiry"] for r in rows], ["2026-12-11", "2026-12-14"])  # today's expiry still live at 2 PM CT
        self.assertEqual(ex["nonstandard_roots_excluded"], {"B1I": 1})
        self.assertEqual(ex["expired_contracts_excluded"], 1)
        self.assertEqual(rows[0]["dte"], 0)
        spy, _ = core.parse_chain(j, NOW, "SPY")
        self.assertEqual(spy, [])  # an IWM chain never yields SPY rows and vice versa

    def test_monthly_opex(self):
        self.assertEqual(core.monthly_opex(dt.date(2026, 12, 11)), dt.date(2026, 12, 18))
        self.assertEqual(core.monthly_opex(dt.date(2026, 12, 19)), dt.date(2027, 1, 15))
        self.assertEqual(core.monthly_opex(dt.date(2026, 12, 18)), dt.date(2026, 12, 18))

    def test_groups_and_walls(self):
        j = chain([opt("IWM", "261214", "C", 270, oi=5000), opt("IWM", "261214", "C", 266, oi=100),
                   opt("IWM", "261214", "P", 258, oi=4000), opt("IWM", "261214", "P", 262, oi=50),
                   opt("IWM", "261215", "C", 268), opt("IWM", "261218", "P", 255, oi=900), opt("IWM", "270320", "C", 300)])
        rows, _ = core.parse_chain(j, NOW, "IWM")
        g, meta = core.build_groups(rows, dt.date(2026, 12, 11))
        self.assertEqual(meta["next_session_expiry"], "2026-12-14")
        self.assertEqual(meta["second_expiry"], "2026-12-15")
        self.assertEqual(meta["monthly_opex_expiry"], "2026-12-18")
        self.assertNotIn("2027-03-20", {o["expiry"] for o in g["upcoming_45d"]})
        self.assertIn("2027-03-20", {o["expiry"] for o in g["upcoming_all"]})
        s = core.scope_summary(g["next_session"], 264.0, zero_gamma=263.5)
        self.assertEqual(s["call_wall"], 270)
        self.assertEqual(s["put_wall"], 258)
        self.assertGreater(s["totals"]["call_gex"], 0)
        self.assertLess(s["totals"]["put_gex"], 0)
        self.assertNotIn("regime", s["totals"])  # levels only: our GEX sign never sets the regime
        self.assertAlmostEqual(s["totals"]["net_gex"], s["totals"]["call_gex"] + s["totals"]["put_gex"])

    def test_aggregate_matches_spy_monitor_math(self):
        try:
            import spy_gamma_monitor as m
        except Exception:
            self.skipTest("monitor venv (scipy) not on this interpreter")
        j = chain([opt("IWM", "261214", c, k, oi=oi, g=gg) for c, k, oi, gg in
                   [("C", 265, 10, .04), ("P", 265, 30, .05), ("C", 270, 7, .02), ("P", 255, 9, .01)]])
        rows, _ = core.parse_chain(j, NOW, "IWM")
        a, b = core.aggregate(rows, 264.0), m.aggregate(rows, 264.0)
        for x, y in zip(a, b):
            for k in ("call_gex", "put_gex", "net_gex", "call_oi", "put_oi"):
                self.assertAlmostEqual(x[k], y[k])

    def test_expected_move_from_atm_straddle(self):
        rows, _ = core.parse_chain(chain([opt("IWM", "261214", "C", 264, bid=1.3, ask=1.5), opt("IWM", "261214", "P", 264, bid=1.6, ask=1.8),
                                          opt("IWM", "261214", "C", 270, bid=.1, ask=.2), opt("IWM", "261214", "P", 270, bid=6, ask=6.4)]), NOW, "IWM")
        em = core.atm_straddle_em(rows, 263.8)
        self.assertEqual(em["strike"], 264)
        self.assertAlmostEqual(em["straddle"], 3.1)
        self.assertAlmostEqual(em["em_1sigma"], 3.875)
        self.assertAlmostEqual(core.dist_em(267.675, 263.8, 3.875), 1.0)
        self.assertIsNone(core.atm_straddle_em([], 263.8))

    def test_pin_candidate_expiry_day_only(self):
        rows, _ = core.parse_chain(chain([opt("IWM", "261211", "C", 264, oi=5000), opt("IWM", "261211", "P", 264, oi=1000),
                                          opt("IWM", "261211", "C", 266, oi=2000)]), NOW, "IWM")
        self.assertEqual(core.pin_candidate(rows, 264.2, 2.0, "2026-12-11")["strike"], 264)
        self.assertIsNone(core.pin_candidate(rows, 264.2, 2.0, "2026-12-10"))
        self.assertIsNone(core.pin_candidate(rows, 266.0, 2.0, "2026-12-11"))  # 2.0 > 0.3 em away

    def test_skew_from_chain_ivs(self):
        j = chain([dict(opt("IWM", "261214", "C", 264, iv=.16), delta=.5), dict(opt("IWM", "261214", "P", 264, iv=.17), delta=-.5),
                   dict(opt("IWM", "261214", "P", 260, iv=.20), delta=-.24), dict(opt("IWM", "261214", "C", 268, iv=.15), delta=.26)])
        rows, _ = core.parse_chain(j, NOW, "IWM")
        sk = core.skew(rows, 264.1)
        self.assertEqual((sk["atm_strike"], sk["put25_strike"], sk["call25_strike"]), (264, 260, 268))
        self.assertAlmostEqual(sk["atm_iv"], .165); self.assertAlmostEqual(sk["put25_minus_atm"], .035)
        self.assertAlmostEqual(sk["put25_minus_call25"], .05)
        self.assertEqual(core.nearest_dte_expiry(rows, 30), "2026-12-14")
        self.assertIsNone(core.skew([], 264))

    def test_fixed_slots(self):
        f = lambda h, m: core.fixed_slot(dt.datetime(2026, 12, 11, h, m, tzinfo=CT))
        self.assertEqual(f(13, 30), "13:30"); self.assertEqual(f(14, 6), "14:00"); self.assertEqual(f(14, 44), "14:45")
        self.assertEqual(f(14, 38), "14:45"); self.assertEqual(f(15, 9), None); self.assertEqual(f(11, 4), None)
        self.assertEqual(core.FIXED_SLOTS_CT, ("13:30", "14:00", "14:30", "14:45", "15:00"))

    def test_oi_rows_45d_only(self):
        rows, _ = core.parse_chain(chain([opt("IWM", "261214", "C", 265), opt("IWM", "270320", "C", 300)]), NOW, "IWM")
        out = core.oi_rows(rows)
        self.assertEqual(len(out), 1)
        self.assertNotIn("contract", out[0])

    def test_breadth_and_tags(self):
        self.assertEqual(core.direction_agreement(0.3, 0.1), "Both up")
        self.assertEqual(core.direction_agreement(-0.3, -0.1), "Both down")
        self.assertEqual(core.direction_agreement(0.3, -0.1), "Split")
        self.assertIsNone(core.direction_agreement(None, 1))
        self.assertEqual(core.run_tag(dt.datetime(2026, 12, 11, 8, 2, tzinfo=CT)), "pre-open")
        self.assertEqual(core.run_tag(dt.datetime(2026, 12, 11, 15, 8, tzinfo=CT)), "post-close")

    def test_flat_row(self):
        doc = {"ticker": "IWM", "timestamp_ct": "t", "spot": 264, "expected_move": {"em_1sigma": 3.9},
               "scopes": {"next_session": {"call_wall": 266, "put_wall": 262, "zero_gamma": 265, "totals": {"net_gex": -1}},
                          "upcoming_45d": None}, "rvol": {"tod_rvol": 1.1}}
        r = core.flat_row(doc)
        self.assertEqual((r["call_wall_0dte"], r["put_wall_0dte"], r["net_gex_0dte"], r["call_wall_45d"]), (266, 262, -1, None))


class Integration(unittest.TestCase):
    def test_sync_hook_present_and_fail_safe(self):
        src = (HERE / "sync_github_archive.py").read_text()
        self.assertIn("run_ticker_monitor()", src)
        self.assertIn('"--mode", "auto"', src)
        ws = Path("/workspace/sync_github_archive.py")
        if ws.exists():
            self.assertEqual(ws.read_text(), src, "the routine's /workspace copy must match scripts/ (it is mirrored on every run)")
        import importlib.util as ilu
        spec = ilu.spec_from_file_location("_sga", str(HERE / "sync_github_archive.py")); m = ilu.module_from_spec(spec); spec.loader.exec_module(m)
        with tempfile.TemporaryDirectory() as td:
            m.REPO_DIR = td  # no script there -> returns None, never raises
            self.assertIsNone(m.run_ticker_monitor())

    def test_pod_desk_guard_labels(self):
        import importlib.util as ilu
        spec = ilu.spec_from_file_location("_pdd", str(HERE / "pod_desk_display.py")); m = ilu.module_from_spec(spec); spec.loader.exec_module(m)
        src = (HERE / "pod_desk_display.py").read_text()
        for ev, lab in (("EXIT_SKIPPED_NOT_LONG", "Exit skipped: no position"), ("RECON_MISMATCH", "Position check mismatch"),
                        ("RUNNER_KILLED", "Runner stopped by kill switch")):
            self.assertIn('"%s": "%s"' % (ev, lab), src)
            emap = {ev: lab}
            self.assertEqual(m.event_label(ev, emap), lab)
            self.assertEqual(m.event_label(ev.lower(), emap), lab)

    def test_iwm_never_on_spy_data(self):
        import _paper_mode as pm
        if "IWM" not in pm.FEED_READY:
            self.assertTrue(pm.feed_pending("IWM", None))  # held until the engine routes IWM tickets to IWM data

    def test_monitor_docstring_free_sources(self):
        s = (HERE / "ticker_gamma_monitor.py").read_text()
        for src in ("Cboe", "Yahoo", "FRED", "Alpaca IEX", "RTY=F"):
            self.assertIn(src, s)
        self.assertNotIn("/v2/orders", s)  # data API only, never orders


if __name__ == "__main__":
    unittest.main(verbosity=1)
