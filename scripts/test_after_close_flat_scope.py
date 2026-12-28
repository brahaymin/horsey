#!/usr/bin/env python3
"""Tests for the after-close flat check scope (scripts/after_close_flat_check.py). Paper only, offline."""
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import after_close_flat_check as AC  # noqa: E402

CT = ZoneInfo("America/Chicago")


def cal_open(close=(15, 0)):
    return {"is_trading_day": True, "source": "test", "reason": "ok",
            "schedule": {"session_end": close, "is_early_close": close < (15, 0)}}


CAL_HOLIDAY = {"is_trading_day": False, "source": "test", "reason": "holiday", "schedule": None}

IWM_PUT = {"symbol": "IWM261229P00267000", "asset_class": "us_option", "qty": "3", "side": "long"}
P3_IWM = {"symbol": "IWM", "asset_class": "us_equity", "qty": "37", "side": "long"}
P3_QQQ = {"symbol": "QQQ", "asset_class": "us_equity", "qty": "14", "side": "long"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pod" / "runner_control").mkdir(parents=True)
        self.p3(37, 14)

    def tearDown(self):
        self.tmp.cleanup()

    def p3(self, iwm=0, qqq=0, with_order=True):
        d = self.root / "pod" / "paper_runs" / "p3_etf_pullback"
        d.mkdir(parents=True, exist_ok=True)
        pos, orders = {}, {}
        for sym, q in (("IWM", iwm), ("QQQ", qqq)):
            if q:
                pos[sym] = {"symbol": sym, "qty": q, "order_status": "pending_new"}
                if with_order:
                    orders[f"horsey-p3-20261228-{sym}-buy-1"] = {"symbol": sym, "side": "buy", "qty": q}
        (d / "state.json").write_text(json.dumps({"positions": pos, "orders_by_date": {"2026-12-28": orders}}))

    def runner(self, session="2026-12-28", positions=None, closed=None):
        d = self.root / "pod" / "paper_runs" / session
        d.mkdir(parents=True, exist_ok=True)
        (d / "state.json").write_text(json.dumps({"positions": positions or [], "closed": closed or []}))

    def check(self, positions, now="2026-12-28T15:27:00", calendar=None, dry_run=False, env=None, reader=None):
        return AC.run_check(root=self.root, now=datetime.fromisoformat(now).replace(tzinfo=CT),
                            calendar=calendar or cal_open(), dry_run=dry_run, env=env or {},
                            positions_reader=reader or (lambda: positions))

    @property
    def kill(self):
        return self.root / "pod" / "runner_control" / "KILL"

    def alerts(self):
        p = self.root / "pod" / "runner_control" / AC.ALERTS_FILE
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


class TestSkips(Base):
    def test_holiday_skip_no_kill(self):
        r = self.check([P3_IWM, P3_QQQ, IWM_PUT], now="2026-12-25T15:27:00", calendar=CAL_HOLIDAY)
        self.assertEqual(r["outcome"], "skipped_non_session_day")
        self.assertFalse(self.kill.exists())
        self.assertEqual(self.alerts(), [])

    def test_weekend_skip_via_real_calendar_helper(self):
        D = AC._load("daily_paper_runner")
        cal = D.resolve_session_calendar(datetime(2026, 12, 26).date(), broker=None)
        r = self.check([P3_IWM], now="2026-12-26T15:27:00", calendar=cal)
        self.assertEqual(r["outcome"], "skipped_non_session_day")
        self.assertFalse(self.kill.exists())

    def test_holiday_skip_via_real_calendar_helper(self):
        D = AC._load("daily_paper_runner")
        cal = D.resolve_session_calendar(datetime(2026, 12, 25).date(), broker=None)
        self.assertFalse(cal["is_trading_day"])
        r = self.check([IWM_PUT], now="2026-12-25T15:27:00", calendar=cal)
        self.assertEqual(r["outcome"], "skipped_non_session_day")
        self.assertFalse(self.kill.exists())

    def test_early_close_before_close_skips(self):
        r = self.check([IWM_PUT], now="2026-12-24T11:30:00", calendar=cal_open((12, 0)))
        self.assertEqual(r["outcome"], "skipped_before_close")
        self.assertTrue(r["early_close"])
        self.assertFalse(self.kill.exists())

    def test_early_close_after_close_evaluates(self):
        self.runner("2026-12-24")
        r = self.check([IWM_PUT], now="2026-12-24T13:27:00", calendar=cal_open((12, 0)))
        self.assertEqual(r["outcome"], "not_flat")
        self.assertTrue(self.kill.exists())

    def test_normal_day_before_close_skips(self):
        r = self.check([IWM_PUT], now="2026-12-28T14:50:00")
        self.assertEqual(r["outcome"], "skipped_before_close")
        self.assertFalse(self.kill.exists())


class TestP3(Base):
    def test_p3_holdings_ignored(self):
        self.runner()
        r = self.check([P3_IWM, P3_QQQ])
        self.assertEqual(r["outcome"], "flat")
        self.assertEqual(sorted(x["symbol"] for x in r["p3_ignored"]), ["IWM", "QQQ"])
        self.assertFalse(r["would_set_kill"])
        self.assertFalse(self.kill.exists())

    def test_p3_excess_qty_kills(self):
        self.runner()
        r = self.check([dict(P3_IWM, qty="40"), P3_QQQ])
        self.assertTrue(r["would_set_kill"])
        self.assertEqual(r["p3_excess"][0]["qty"], 3)
        self.assertTrue(self.kill.exists())
        self.assertEqual(json.loads(self.kill.read_text())["reason"], "after-close not flat")

    def test_p3_position_without_p3_order_not_ignored(self):
        self.runner()
        self.p3(37, 14, with_order=False)
        r = self.check([P3_IWM])
        self.assertEqual(r["p3_ignored"], [])
        self.assertEqual(r["untracked"][0]["symbol"], "IWM")
        self.assertTrue(self.kill.exists())

    def test_equity_not_held_by_p3_not_ignored(self):
        self.runner()
        self.p3(0, 14)
        r = self.check([P3_IWM])
        self.assertEqual(r["p3_ignored"], [])
        self.assertTrue(self.kill.exists())


class TestRunnerTracked(Base):
    def tracked_put(self):
        return {"cid": "T1", "symbol": "IWM", "qty": 3,
                "plan": {"legs": [{"occ": "IWM261229P00267000", "side": "buy"}]}}

    def test_runner_tracked_open_still_kills(self):
        self.runner(positions=[self.tracked_put()])
        r = self.check([P3_IWM, P3_QQQ, IWM_PUT])
        self.assertTrue(r["would_set_kill"])
        self.assertEqual(r["runner_tracked_open"][0]["symbol"], "IWM261229P00267000")
        self.assertEqual(r["untracked"], [])
        self.assertTrue(self.kill.exists())

    def test_runner_tracked_open_kills_even_in_report_only(self):
        self.runner(positions=[self.tracked_put()])
        r = self.check([IWM_PUT], env={AC.REPORT_ONLY_ENV: "1"})
        self.assertTrue(r["would_set_kill"])
        self.assertTrue(self.kill.exists())

    def test_runner_state_open_but_broker_flat_kills(self):
        self.runner(positions=[self.tracked_put()])
        r = self.check([])
        self.assertTrue(r["would_set_kill"])
        self.assertTrue(self.kill.exists())


class TestUntracked(Base):
    def test_untracked_option_reports_and_kills_by_default(self):
        self.runner()
        r = self.check([P3_IWM, P3_QQQ, IWM_PUT])
        self.assertEqual(r["untracked_mode"], "report_and_kill")
        self.assertTrue(r["would_set_kill"])
        self.assertTrue(r["kill_set"])
        self.assertTrue(self.kill.exists())
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["symbol"], "IWM261229P00267000")
        self.assertEqual(a[0]["qty"], 3)
        self.assertEqual(a[0]["type"], "us_option")
        self.assertEqual(a[0]["reason"], "untracked broker position")
        self.assertIn("ALERT untracked broker position: IWM261229P00267000 qty 3 type us_option", AC.format_report(r))

    def test_report_only_when_flag_on(self):
        self.runner()
        r = self.check([P3_IWM, P3_QQQ, IWM_PUT], env={AC.REPORT_ONLY_ENV: "1"})
        self.assertEqual(r["untracked_mode"], "report_only")
        self.assertFalse(r["would_set_kill"])
        self.assertFalse(self.kill.exists())
        self.assertEqual(len(self.alerts()), 1)
        self.assertFalse(self.alerts()[0]["kill_set_for_untracked"])

    def test_flag_default_off(self):
        self.assertFalse(AC.report_only_enabled({}))
        self.assertFalse(AC.report_only_enabled({AC.REPORT_ONLY_ENV: "0"}))
        self.assertFalse(AC.report_only_enabled({AC.REPORT_ONLY_ENV: ""}))
        self.assertTrue(AC.report_only_enabled({AC.REPORT_ONLY_ENV: "true"}))

    def test_report_only_does_not_excuse_p3_excess(self):
        self.runner()
        r = self.check([dict(P3_QQQ, qty="20"), IWM_PUT], env={AC.REPORT_ONLY_ENV: "1"})
        self.assertTrue(r["would_set_kill"])
        self.assertTrue(self.kill.exists())

    def test_runner_closed_contract_still_at_broker_is_untracked(self):
        self.runner(closed=[{"cid": "T1", "plan": {"legs": [{"occ": "IWM261229P00267000", "side": "buy"}]}}])
        r = self.check([IWM_PUT])
        self.assertIn("closed", r["untracked"][0]["reason"])
        self.assertTrue(self.kill.exists())


class TestSafety(Base):
    def test_dry_run_writes_nothing(self):
        self.runner()
        r = self.check([P3_IWM, P3_QQQ, IWM_PUT], dry_run=True)
        self.assertTrue(r["would_set_kill"])
        self.assertFalse(r["kill_set"])
        self.assertFalse(self.kill.exists())
        self.assertEqual(self.alerts(), [])

    def test_broker_read_failure_fails_closed(self):
        def boom():
            raise RuntimeError("timeout")
        r = self.check([], reader=boom)
        self.assertEqual(r["outcome"], "read_failed_fail_closed")
        self.assertTrue(self.kill.exists())

    def test_existing_kill_not_overwritten(self):
        self.runner()
        self.kill.write_text(json.dumps({"reason": "manual close"}))
        r = self.check([IWM_PUT])
        self.assertTrue(r.get("kill_already_set"))
        self.assertEqual(json.loads(self.kill.read_text())["reason"], "manual close")

    def test_short_position_untracked(self):
        self.runner()
        r = self.check([{"symbol": "SPY", "asset_class": "us_equity", "qty": "-5", "side": "short"}])
        self.assertEqual(r["untracked"][0]["qty"], -5)
        self.assertTrue(self.kill.exists())


if __name__ == "__main__":
    unittest.main()
