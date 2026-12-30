#!/usr/bin/env python3
"""Futures feed fallbacks for Yahoo responses missing tradingPeriods (Dec 30 2026).
SYNTHETIC fixtures only; no network, git or live repo state.
Run: /workspace/spy_gamma_venv/bin/python -m unittest test_gamma_futures_feed   (from scripts/)
"""
import datetime as dt
import importlib.util
import json
import math
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
spec = importlib.util.spec_from_file_location("sgm_futures_under_test", HERE / "spy_gamma_monitor.py")
mon = importlib.util.module_from_spec(spec); spec.loader.exec_module(mon)

NOW = dt.datetime(2026, 12, 31, 8, 0, tzinfo=CT)


def bars(start="2026-12-30 15:58", end="2026-12-31 08:49", base=7400.0):
    idx = pd.date_range(start, end, freq="1min", tz=NY, name="Datetime")
    # Exclude the daily 17:00-18:00 ET maintenance break.
    idx = idx[~((idx.time >= dt.time(17, 0)) & (idx.time < dt.time(18, 0)))]
    n = len(idx)
    c = np.full(n, float(base))
    df = pd.DataFrame({"Open": c, "High": c + 2, "Low": c - 2, "Close": c, "Volume": np.full(n, 10)}, index=idx)
    return df


def daily():
    idx = pd.DatetimeIndex(["2026-12-29", "2026-12-30", "2026-12-31"], tz=NY, name="Date")
    return pd.DataFrame({"Open": [7400., 7440., 7410.], "High": [7460., 7470., 7420.],
                         "Low": [7390., 7380., 7395.], "Close": [7450., 7400., 7405.],
                         "Adj Close": [7450., 7400., 7405.], "Volume": [1000, 1100, 1200]}, index=idx)


class Meta:
    def __init__(self, values, broken=("tradingPeriods",)):
        self.values = dict(values); self.broken = set(broken)
    def keys(self):
        return list(self.values) + [k for k in self.broken if k not in self.values]
    def __iter__(self):
        return iter(self.keys())
    def __getitem__(self, k):
        if k in self.broken:
            raise KeyError(k)
        return self.values[k]


def meta(price=7400.0, when=NOW):
    return {"regularMarketPrice": price, "regularMarketTime": pd.Timestamp(when) - pd.Timedelta(minutes=10),
            "fulldayChange": -10.0, "regularMarketChangePercent": -0.13}


def factory(plan):
    calls = []
    class T:
        def __init__(self, sym):
            self.sym = sym
            self.history_metadata = Meta(meta())
        def history(self, period=None, interval="1d", prepost=False, **kw):
            calls.append((self.sym, period, interval, prepost))
            key = (self.sym, period, interval)
            p = plan.get(self.sym, {})
            if interval == "1d":
                v = p.get("daily", daily())
            else:
                v = p.get(period, pd.DataFrame())
            if isinstance(v, Exception):
                raise v
            return v.copy()
    return T, calls


def payload(df, sym="ES=F", interval="1m"):
    return {"chart": {"error": None, "result": [{
        "meta": {"symbol": sym, "exchangeTimezoneName": "America/New_York", "dataGranularity": interval,
                 "regularMarketPrice": 7400.0, "regularMarketTime": int((NOW - dt.timedelta(minutes=10)).timestamp())},
        "timestamp": [int(t.timestamp()) for t in df.index],
        "indicators": {"quote": [{k.lower(): [None if pd.isna(v) else float(v) for v in df[k]]
                                  for k in ["Open", "High", "Low", "Close", "Volume"]}]}
    }]}}


class FuturesFeedTests(unittest.TestCase):
    def fetch(self, plan, direct=None, sym="ES=F", now=NOW):
        T, calls = factory(plan)
        notes, errors = [], []
        if direct is None:
            direct = mock.Mock(side_effect=ValueError("no direct data"))
        with mock.patch.object(mon.yf, "Ticker", T), mock.patch.object(mon, "yahoo_chart_direct", direct):
            out = mon.fetch_futures_live(sym, now, notes, errors)
        return out, notes, errors, calls, direct

    def test_missing_trading_periods_preserves_other_metadata(self):
        t = mock.Mock(); t.history_metadata = Meta(meta())
        notes = []
        m = mon.copy_history_metadata(t, notes, "ES=F")
        self.assertEqual(m["regularMarketPrice"], 7400.0)
        self.assertNotIn("tradingPeriods", m)
        self.assertEqual(notes[0]["part"], "metadata")

    def test_other_metadata_errors_are_not_hidden(self):
        t = mock.Mock(); t.history_metadata = Meta(meta(), broken=("somethingElse",))
        with self.assertRaises(KeyError):
            mon.copy_history_metadata(t)

    def test_normal_metadata_unchanged(self):
        t = mock.Mock(); t.history_metadata = meta()
        self.assertEqual(mon.copy_history_metadata(t), meta())

    def test_primary_five_day_request_used_when_available(self):
        out, notes, errors, calls, direct = self.fetch({"ES=F": {"5d": bars()}})
        self.assertIsNotNone(out[1].get("regularMarketPrice"))
        self.assertEqual(len(out[2]), len(bars()))
        self.assertNotIn("7d", [c[1] for c in calls if c[2] == "1m"])
        direct.assert_not_called()
        self.assertEqual(errors, [])

    def test_empty_five_day_uses_seven_day_full_globex_bars(self):
        b = bars()
        b.loc[pd.Timestamp("2026-12-30 22:00", tz=NY), "Low"] = 7350.0
        b.loc[pd.Timestamp("2026-12-31 06:00", tz=NY), "High"] = 7480.0
        (h, m, intra), notes, errors, calls, direct = self.fetch({"ES=F": {"7d": b}})
        self.assertEqual(errors, [])
        self.assertEqual(m["regularMarketPrice"], 7400.0)
        self.assertEqual(len(h), 3)
        self.assertIn(("ES=F", "7d", "1m", True), calls)
        self.assertIn("yfinance 7d 1m prepost", [n["source"] for n in notes])
        o = mon.overnight_futures(intra, NOW.date(), now=NOW)
        self.assertEqual(o["status"], "partial_before_0820")
        self.assertEqual((o["ref"], o["high"], o["low"]), (7400.0, 7480.0, 7350.0))
        self.assertEqual(o["window_start_ct"], "2026-12-30T17:00:00-06:00")
        self.assertEqual(o["classification"], "flat_or_green")
        direct.assert_not_called()

    def test_direct_daily_and_intraday_fallbacks(self):
        d = daily()
        def direct(sym, interval, period):
            if interval == "1d":
                return mon.parse_yahoo_chart(payload(d, sym, "1d"), sym, "1d")
            return mon.parse_yahoo_chart(payload(bars(), sym, "1m"), sym, "1m")
        (h, m, intra), notes, errors, _, _ = self.fetch(
            {"ES=F": {"5d": KeyError("tradingPeriods"), "7d": KeyError("tradingPeriods"), "daily": RuntimeError("daily down")}},
            direct=mock.Mock(side_effect=direct))
        self.assertEqual(errors, [])
        self.assertEqual(list(h.Close), list(d.Close))
        self.assertEqual(m["regularMarketPrice"], 7400.0)
        self.assertEqual({n["part"] for n in notes}, {"daily", "intraday"})
        self.assertEqual(mon.overnight_futures(intra, NOW.date(), now=NOW)["status"], "partial_before_0820")

    def test_direct_parser_does_not_fill_missing_values(self):
        b = bars("2026-12-30 18:00", "2026-12-30 18:03")
        b.loc[b.index[1], ["Open", "High", "Low", "Close", "Volume"]] = np.nan
        df, m = mon.parse_yahoo_chart(payload(b), "ES=F", "1m")
        self.assertEqual(len(df), 3)
        self.assertNotIn(b.index[1], df.index)
        self.assertEqual(str(df.index.tz), "America/New_York")
        p = payload(b, "NQ=F")
        with self.assertRaises(ValueError):
            mon.parse_yahoo_chart(p, "ES=F", "1m")
        with self.assertRaises(ValueError):
            mon.parse_yahoo_chart(payload(b, interval="5m"), "ES=F", "1m")

    def test_direct_transport_tries_second_host(self):
        r = mock.Mock(); r.json.return_value = payload(bars())
        first = mock.Mock(); first.raise_for_status.side_effect = RuntimeError("HTTP 500")
        yd = mock.Mock(); yd.return_value.get_raw_json.return_value = r.json.return_value
        with mock.patch.object(mon.requests, "get", return_value=first), mock.patch("yfinance.data.YfData", yd):
            df, _ = mon.yahoo_chart_direct("ES=F", "1m", "7d")
        self.assertEqual(len(df), len(bars()))
        self.assertEqual(yd.return_value.get_raw_json.call_args.kwargs["params"]["includePrePost"], "true")

    def test_all_sources_fail_explicitly(self):
        (h, m, intra), notes, errors, _, _ = self.fetch(
            {"ES=F": {"5d": KeyError("tradingPeriods"), "7d": RuntimeError("down"), "daily": RuntimeError("daily down")}})
        self.assertIsNone(h); self.assertIsNone(intra)
        self.assertIsNone(m.get("regularMarketPrice"))
        self.assertTrue(errors)
        o = mon.overnight_futures(intra, NOW.date(), now=NOW)
        self.assertEqual(o["status"], "unavailable_no_bars")
        self.assertIsNone(o["high"]); self.assertIsNone(o["classification"])
        json.dumps(mon.clean({"m": m, "o": o, "e": errors}), allow_nan=False)

    def test_intraday_failure_keeps_daily_and_quote(self):
        (h, m, intra), _, errors, _, _ = self.fetch({"ES=F": {}})
        self.assertEqual(len(h), 3)
        self.assertEqual(m["regularMarketPrice"], 7400.0)
        self.assertIsNone(intra)
        self.assertEqual([e["source"] for e in errors], ["futures intraday"])

    def test_daily_failure_keeps_intraday(self):
        (h, m, intra), _, errors, _, _ = self.fetch({"ES=F": {"daily": RuntimeError("daily down"), "5d": bars()}})
        self.assertIsNone(h)
        self.assertIsNotNone(intra)
        self.assertEqual(m["regularMarketPrice"], 7400.0)
        self.assertEqual(errors[0]["part"], "daily")

    def test_stale_primary_falls_back_and_future_bars_are_excluded(self):
        stale = bars("2026-12-29 15:58", "2026-12-30 10:00")
        fresh = bars(end="2026-12-31 10:00")
        (_, _, intra), notes, errors, _, _ = self.fetch({"ES=F": {"5d": stale, "7d": fresh}})
        self.assertEqual(errors, [])
        self.assertLessEqual(intra.index[-1], pd.Timestamp(NOW))
        self.assertTrue(any(n["source"] == "yfinance 7d 1m prepost" for n in notes))

    def test_all_stale_data_is_flagged(self):
        stale = bars("2026-12-29 15:58", "2026-12-30 10:00")
        (_, _, intra), _, errors, _, _ = self.fetch({"ES=F": {"5d": stale}})
        self.assertTrue(errors)
        self.assertIn("incomplete", errors[0]["error"])

    def test_one_failed_symbol_does_not_affect_others(self):
        plan = {"ES=F": {"7d": bars(base=7400)}, "NQ=F": {"5d": RuntimeError("down")}, "RTY=F": {"5d": bars(base=2600)}}
        T, _ = factory(plan); notes, errors, ys = [], [], {}
        with mock.patch.object(mon.yf, "Ticker", T), mock.patch.object(mon, "yahoo_chart_direct", side_effect=ValueError("none")):
            for s in plan:
                ys[s] = mon.fetch_futures_live(s, NOW, notes, errors)
        self.assertEqual({e["symbol"] for e in errors}, {"NQ=F"})
        for s in ["ES=F", "RTY=F"]:
            self.assertEqual(mon.overnight_futures(ys[s][2], NOW.date(), now=NOW)["status"], "partial_before_0820")
        self.assertIsNone(ys["NQ=F"][2])

    def test_weekend_and_monday_preopen(self):
        # Sunday reopen is 17:00 CT; Monday pre-open references Friday's cash close.
        now = dt.datetime(2027, 1, 4, 8, 0, tzinfo=CT)
        fri = bars("2027-01-01 15:50", "2027-01-01 16:59")
        sun = bars("2027-01-03 18:00", "2027-01-04 08:49")
        both = pd.concat([fri, sun])
        self.assertTrue(mon.futures_intraday_current(both, now))
        self.assertFalse(mon.futures_intraday_current(fri, now))

    def test_zero_daily_fields_derived_only_from_same_session(self):
        d = daily()
        d.loc[d.index[-1], ["Open", "High", "Low", "Volume"]] = [0, 0, 0, 0]
        b = bars(base=7410)
        h, notes = mon.sanitize_futures_daily(d, b, dt.date(2026, 12, 31))
        self.assertEqual((h.Open.iloc[-1], h.High.iloc[-1], h.Low.iloc[-1]), (7410.0, 7412.0, 7408.0))
        self.assertGreater(h.Volume.iloc[-1], 0)
        self.assertEqual(h.Close.iloc[-1], 7405.0)
        self.assertIn("Volume", notes[0]["derived_from_minute_bars"])
        h2, notes2 = mon.sanitize_futures_daily(d, None, dt.date(2026, 12, 31))
        self.assertTrue(math.isnan(h2.High.iloc[-1]))
        self.assertIn("High", notes2[0]["unavailable"])

    def test_overnight_without_valid_high_low_is_null(self):
        b = bars()
        b["High"] = np.nan; b["Low"] = 0.0
        o = mon.overnight_futures(b, NOW.date(), now=NOW)
        self.assertEqual(o["status"], "unavailable_no_valid_overnight_range")
        self.assertIsNone(o["high"]); self.assertIsNone(o["low"]); self.assertIsNone(o["classification"])


if __name__ == "__main__":
    unittest.main()
