#!/usr/bin/env python3
"""Unit tests for holiday & early-close safety in daily_paper_runner.py."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import daily_paper_runner as DPR  # noqa: E402


class _FakeCalendarBroker:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path, params))
        if path == "/v2/calendar":
            return self.rows
        return []


class _MinimalData:
    pass


class TestDailyPaperRunnerHolidayAndEarlyClose(unittest.TestCase):
    def test_normal_session_schedule_matches_legacy_constants_exactly(self):
        sched = DPR.build_session_schedule(date(2026, 12, 23), close_ct=(15, 0))
        self.assertFalse(sched["is_early_close"])
        self.assertEqual(sched["no_new_risk"], DPR.NO_NEW_RISK)
        self.assertEqual(sched["zero_dte_flat"], DPR.ZERO_DTE_FLAT)
        self.assertEqual(sched["exits_in"], DPR.EXITS_IN)
        self.assertEqual(sched["hard_flat"], DPR.HARD_FLAT)
        self.assertEqual(sched["session_end"], DPR.SESSION_END)
        self.assertEqual(sched["loop_hard_stop"], (15, 10))
        self.assertEqual(sched["afternoon"], DPR.AFTERNOON)
        self.assertEqual(sched["checkpoints"], DPR.CHECKPOINTS)

    def test_dec24_early_close_schedule_via_alpaca_calendar(self):
        broker = _FakeCalendarBroker([{"date": "2026-12-24", "open": "09:30", "close": "13:00"}])
        cal = DPR.resolve_session_calendar(date(2026, 12, 24), broker=broker)
        self.assertTrue(cal["is_trading_day"])
        self.assertEqual(cal["source"], "alpaca_calendar")
        s = cal["schedule"]
        self.assertTrue(s["is_early_close"])
        self.assertEqual(s["open_ct"], (8, 30))
        self.assertEqual(s["no_new_risk"], (11, 30))
        self.assertEqual(s["zero_dte_flat"], (11, 45))
        self.assertEqual(s["exits_in"], (11, 49))
        self.assertEqual(s["hard_flat"], (11, 55))
        self.assertEqual(s["session_end"], (12, 0))
        self.assertEqual(s["loop_hard_stop"], (12, 10))
        self.assertEqual(s["checkpoints"], ("09:00", "10:30"))

    def test_dec25_holiday_skips_cleanly_via_alpaca_calendar(self):
        broker = _FakeCalendarBroker([])
        cal = DPR.resolve_session_calendar(date(2026, 12, 25), broker=broker)
        self.assertFalse(cal["is_trading_day"])
        self.assertIsNone(cal["schedule"])
        self.assertEqual(cal["source"], "alpaca_calendar")

    def test_fallback_calendar_knows_dec24_early_close_and_dec25_holiday(self):
        cal24 = DPR.resolve_session_calendar(date(2026, 12, 24), broker=None)
        self.assertTrue(cal24["is_trading_day"])
        self.assertTrue(cal24["schedule"]["is_early_close"])
        self.assertEqual(cal24["schedule"]["session_end"], (12, 0))
        self.assertEqual(cal24["schedule"]["hard_flat"], (11, 55))

        cal25 = DPR.resolve_session_calendar(date(2026, 12, 25), broker=None)
        self.assertFalse(cal25["is_trading_day"])
        self.assertIsNone(cal25["schedule"])

    def test_exit_reasons_shift_on_dec24_early_close_and_preserve_normal_day(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pos_0dte = {
                "cid": "t1", "symbol": "SPY", "entry_net": 2.0, "filled_ts": 0.0,
                "dte0": True, "mae_mfe": {"low": 2.0, "high": 2.0}, "plan": {"structure": "vertical", "width": 5.0, "legs": []},
            }
            pos_1dte = dict(pos_0dte, cid="t2", dte0=False)

            # Dec 24 early close (12:00 CT)
            r24 = DPR.DailyPaperRunner(
                date(2026, 12, 24), _MinimalData(), _FakeCalendarBroker([]),
                run_dir=tdp / "d24", track_path=tdp / "trades.jsonl",
                echo=False, session_close_ct=(12, 0),
            )
            # Before 11:45: no time stop (set filled_ts near now to avoid 75m no-progress)
            now_1140 = datetime(2026, 12, 24, 11, 40, tzinfo=DPR.CT)
            pos_0dte["filled_ts"] = now_1140.timestamp() - 60
            pos_1dte["filled_ts"] = now_1140.timestamp() - 60
            self.assertIsNone(r24.exit_reason(pos_0dte, 2.1, [], now_1140))

            # 11:45 -> 0DTE flat, 1DTE still open
            now_1145 = datetime(2026, 12, 24, 11, 45, tzinfo=DPR.CT)
            self.assertIn("11:45 AM", r24.exit_reason(pos_0dte, 2.1, [], now_1145))
            self.assertIsNone(r24.exit_reason(pos_1dte, 2.1, [], now_1145))

            # 11:49 -> exits in
            now_1149 = datetime(2026, 12, 24, 11, 49, tzinfo=DPR.CT)
            self.assertIn("11:49 AM", r24.exit_reason(pos_1dte, 2.1, [], now_1149))

            # 11:55 -> hard flat
            now_1155 = datetime(2026, 12, 24, 11, 55, tzinfo=DPR.CT)
            self.assertIn("11:55 AM", r24.exit_reason(pos_1dte, 2.1, [], now_1155))

            # Checkpoints on Dec 24 stop after 10:30 (12:00 does not trigger)
            r24.st["checkpoints_done"] = ["09:00", "10:30"]
            self.assertIsNone(r24.due_checkpoint(datetime(2026, 12, 24, 12, 0, tzinfo=DPR.CT)))

            # Normal day (15:00 CT) preserves exact strings and cutoffs
            r23 = DPR.DailyPaperRunner(
                date(2026, 12, 23), _MinimalData(), _FakeCalendarBroker([]),
                run_dir=tdp / "d23", track_path=tdp / "trades.jsonl",
                echo=False, session_close_ct=(15, 0),
            )
            now_1445 = datetime(2026, 12, 23, 14, 45, tzinfo=DPR.CT)
            pos_0dte["filled_ts"] = now_1445.timestamp() - 60
            pos_1dte["filled_ts"] = now_1445.timestamp() - 60
            self.assertEqual(r23.exit_reason(pos_0dte, 2.1, [], now_1445), "same-day contract flat by 2:45 PM")
            self.assertEqual(r23.exit_reason(pos_1dte, 2.1, [], datetime(2026, 12, 23, 14, 49, tzinfo=DPR.CT)), "exits in by 2:49 PM")
            self.assertEqual(r23.exit_reason(pos_1dte, 2.1, [], datetime(2026, 12, 23, 14, 55, tzinfo=DPR.CT)), "hard flat 2:55 PM")

    def test_run_live_exits_0_with_zero_orders_on_dec25_holiday(self):
        fake_broker = _FakeCalendarBroker([])
        class _FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 25, 9, 0, tzinfo=tz or DPR.CT)

        with patch.object(DPR, "PaperBroker", return_value=fake_broker), patch.object(DPR, "datetime", _FakeDT):
            rc = DPR.run_live(type("Args", (), {"no_tickets": False})())
        self.assertEqual(rc, 0)
        # Only /v2/calendar was called; zero orders submitted
        self.assertEqual([c[1] for c in fake_broker.calls], ["/v2/calendar"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
