#!/usr/bin/env python3
"""Yahoo daily-bar NaN/missing completed-session Close repair (Dec 23 2026 pre-open rc 2).
SYNTHETIC fixtures only; no network, git or live repo state.
Run: /workspace/spy_gamma_venv/bin/python -m unittest test_gamma_nan_close   (from scripts/)
"""
import datetime as dt
import importlib.util
import json
import math
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

HERE = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
spec = importlib.util.spec_from_file_location("sgm_nan_under_test", HERE / "spy_gamma_monitor.py")
mon = importlib.util.module_from_spec(spec); spec.loader.exec_module(mon)

SESSION = dt.date(2026, 12, 22)


def hist(rows, tz="America/New_York"):
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, *_ in rows]).tz_localize(tz)
    return pd.DataFrame({"Open": [r[1] for r in rows], "High": [r[2] for r in rows], "Low": [r[3] for r in rows],
                         "Close": [r[4] for r in rows], "Adj Close": [r[4] for r in rows], "Volume": [r[5] for r in rows]}, index=idx)


BASE_ROWS = [("2026-12-%02d" % d, 700 + i, 705 + i, 695 + i, 701.0 + i, 50_000_000) for i, d in enumerate(range(1, 22) if False else [1])]
def spy_like(close22=float("nan"), with22=True):
    rows = []
    px = 700.0
    days = pd.bdate_range("2026-06-01", "2026-12-21")
    for d in days:
        px += 0.1
        rows.append((d.date().isoformat(), px - 0.5, px + 1, px - 1, px, 50_000_000))
    rows[-1] = ("2026-12-21", 731.34, 733.45, 728.35, 731.48, 49_968_900)
    if with22:
        rows.append(("2026-12-22", 728.90, 729.05, 724.55, close22, 41_289_498))
    return hist(rows)


META_OK = {"regularMarketPrice": 728.7, "regularMarketTime": "2026-12-22 16:00:00-05:00"}
CBOE_OK = {"data": {"close": 728.7, "open": 728.85, "high": 729.06, "low": 724.55, "last_trade_time": "2026-12-22T15:59:59"}}


class RepairTests(unittest.TestCase):
    def test_nan_close_backfilled_from_yahoo_quote_stamped_on_session(self):
        h = spy_like()
        before = mon.metrics(h, SESSION)
        self.assertEqual(before["status"], "stale"); self.assertEqual(before["session"], "2026-12-21")
        h2, note = mon.repair_completed_close("SPY", h, META_OK, SESSION, CBOE_OK, None)
        self.assertTrue(note["repaired"]); self.assertEqual(note["problem"], "nan_close")
        m = mon.metrics(h2, SESSION)
        self.assertEqual(m["status"], "ok"); self.assertEqual(m["session"], "2026-12-22")
        self.assertAlmostEqual(m["close"], 728.7, places=4)
        self.assertAlmostEqual(m["previous_close"], 731.48, places=4)
        self.assertAlmostEqual(m["change_dollars"], 728.7 - 731.48, places=4)
        self.assertEqual(m["volume"], 41_289_498)
        self.assertEqual((m["open"], m["high"], m["low"]), (728.9, 729.05, 724.55))
        closes = [round(float(v), 4) for v in h2.Close]
        self.assertAlmostEqual(m["sma"]["20"]["value"], sum(closes[-20:]) / 20, places=3)
        self.assertEqual(note["close_source"], "yahoo_regularMarketPrice_stamped_on_session")
        self.assertIn({"source": "cboe_quote_close_last_trade_on_session", "close": 728.7}, note["crosschecks"])
        json.dumps(mon.clean(m), allow_nan=False)

    def test_cboe_used_when_yahoo_quote_is_dated_next_day(self):
        meta_today = {"regularMarketPrice": 17.26, "regularMarketTime": "2026-12-23 07:50:31-06:00"}
        h = spy_like(with22=False)
        cq = {"data": {"close": 17.35, "open": 17.46, "high": 18.22, "low": 17.08, "last_trade_time": "2026-12-22T16:15:01"}}
        h2, note = mon.repair_completed_close("^VIX", h, meta_today, SESSION, cq, None)
        self.assertTrue(note["repaired"]); self.assertEqual(note["problem"], "missing_row")
        self.assertEqual(note["close_source"], "cboe_quote_close_last_trade_on_session")
        m = mon.metrics(h2, SESSION)
        self.assertEqual((m["status"], m["session"]), ("ok", "2026-12-22"))
        self.assertAlmostEqual(m["close"], 17.35); self.assertEqual((m["open"], m["high"], m["low"]), (17.46, 18.22, 17.08))

    def test_intraday_fallback_only_when_last_bar_near_close(self):
        idx = pd.date_range("2026-12-22 09:30", "2026-12-22 15:55", freq="5min", tz=NY)
        intra = pd.DataFrame({"Open": 728.9, "High": 729.06, "Low": 724.55, "Close": 728.68, "Volume": 1000}, index=idx)
        h2, note = mon.repair_completed_close("SPY", spy_like(), {}, SESSION, None, intra)
        self.assertTrue(note["repaired"]); self.assertEqual(note["close_source"], "yahoo_intraday_last_regular_bar_on_session")
        partial = intra[intra.index.time <= dt.time(12, 0)]
        h3, note3 = mon.repair_completed_close("SPY", spy_like(), {}, SESSION, None, partial)
        self.assertFalse(note3["repaired"]); self.assertEqual(mon.metrics(h3, SESSION)["status"], "stale")

    def test_date_mismatch_on_fallbacks_not_accepted_fail_closed(self):
        meta_prev = {"regularMarketPrice": 731.48, "regularMarketTime": "2026-12-21 16:00:00-05:00"}
        cboe_prev = {"data": {"close": 731.48, "last_trade_time": "2026-12-21T15:59:59"}}
        cboe_stale_feed = {"data": {"close": 172.493, "last_trade_time": "2026-11-16T16:14:59"}}
        for cq in (cboe_prev, cboe_stale_feed, None):
            h2, note = mon.repair_completed_close("SPY", spy_like(), meta_prev, SESSION, cq, None)
            self.assertFalse(note["repaired"])
            m = mon.metrics(h2, SESSION)
            self.assertEqual(m["status"], "stale"); self.assertEqual(m["session"], "2026-12-21")

    def test_intraday_quote_before_close_not_accepted(self):
        meta_mid = {"regularMarketPrice": 727.0, "regularMarketTime": "2026-12-22 11:30:00-05:00"}
        h2, note = mon.repair_completed_close("SPY", spy_like(), meta_mid, SESSION, None, None)
        self.assertFalse(note["repaired"])

    def test_all_fallbacks_unavailable_fail_closed(self):
        h2, note = mon.repair_completed_close("SPY", spy_like(), {}, SESSION, None, None)
        self.assertFalse(note["repaired"]); self.assertIn("no verified source", note["reason"])
        self.assertEqual(mon.metrics(h2, SESSION)["status"], "stale")

    def test_finite_close_untouched(self):
        h = spy_like(close22=728.5)
        h2, note = mon.repair_completed_close("SPY", h, META_OK, SESSION, CBOE_OK, None)
        self.assertIsNone(note); self.assertAlmostEqual(float(h2.Close.iloc[-1]), 728.5)

    def test_futures_untouched(self):
        h2, note = mon.repair_completed_close("ES=F", spy_like(), META_OK, SESSION, None, None)
        self.assertIsNone(note)

    def test_weekend_rolls_back_to_prior_session(self):
        self.assertEqual(mon.previous_session(dt.date(2026, 12, 20)), dt.date(2026, 12, 18))
        self.assertEqual(mon.previous_session(dt.date(2026, 12, 22)), dt.date(2026, 12, 22))
        self.assertEqual(mon.previous_session(dt.date(2026, 12, 25)), dt.date(2026, 12, 24))


class EsOvernightSpyTermsTests(unittest.TestCase):
    ES = {"ref": 7386.25, "ref_time_ct": "2026-12-22T15:00:00-06:00", "high": 7406.5, "low": 7353.75, "p0820": 7385.5}

    def test_nan_spy_close_gives_null_not_nan(self):
        h = spy_like()  # Dec 22 close NaN
        out = mon.es_overnight_spy_terms(self.ES, h)
        self.assertEqual(out["status"], "unavailable_nonfinite_spy_close_for_reference_date")
        for k in ("spy_equiv_high", "spy_equiv_low", "spy_equiv_p0820", "ratio_spy_per_es"):
            self.assertIsNone(out[k])
        json.dumps(mon.clean(out), allow_nan=False)

    def test_repaired_spy_close_gives_finite_levels(self):
        h2, _ = mon.repair_completed_close("SPY", spy_like(), META_OK, SESSION, CBOE_OK, None)
        out = mon.es_overnight_spy_terms(self.ES, h2)
        self.assertEqual(out["status"], "estimate")
        self.assertAlmostEqual(out["spy_reference_close"], 728.7, places=4)
        self.assertAlmostEqual(out["spy_equiv_high"], 7406.5 * 728.7 / 7386.25, places=6)

    def test_preopen_before_0820_partial_window_is_clean(self):
        idx = pd.date_range("2026-12-22 17:00", "2026-12-23 07:53", freq="1min", tz="America/Chicago").tz_convert(NY)
        intra = pd.DataFrame({"Open": 7380.0, "High": 7406.5, "Low": 7353.75, "Close": 7385.5, "Volume": 10}, index=idx)
        now = dt.datetime(2026, 12, 23, 8, 3, tzinfo=ZoneInfo("America/Chicago"))
        # add prior cash-close bar on Dec 22
        prior_idx = pd.DatetimeIndex([pd.Timestamp("2026-12-22 14:59", tz="America/Chicago").tz_convert(NY)])
        prior = pd.DataFrame({"Open": 7386.0, "High": 7387.0, "Low": 7385.0, "Close": 7386.25, "Volume": 10}, index=prior_idx)
        intra = pd.concat([prior, intra]).sort_index()
        es = mon.overnight_futures(intra, dt.date(2026, 12, 23), now=now)
        self.assertEqual(es["status"], "partial_before_0820")
        h2, _ = mon.repair_completed_close("SPY", spy_like(), META_OK, SESSION, CBOE_OK, None)
        out = mon.clean(mon.es_overnight_spy_terms(es, h2))
        for k in ("spy_equiv_high", "spy_equiv_low", "spy_equiv_p0820"):
            self.assertTrue(out[k] is None or math.isfinite(out[k]))
        json.dumps(out, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
