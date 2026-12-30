#!/usr/bin/env python3
"""Tests for the daily paper runner's trigger-bar freshness limit (ENTRY_BLOCKED_STALE_TRIGGER).
Offline, synthetic fixtures only, temp folders. Paper only."""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _ticket_integrity as TI   # noqa: E402
import daily_paper_runner as D   # noqa: E402
from test_daily_paper_runner import FakeData, armed_cand, ct, CT, DAY  # noqa: E402

# The synthetic FakeData builds bars on its own fixed day (DAY); the replay sequences keep the real clock times
# (arming, trigger-bar close, pause, resume) of Dec 29 / Dec 30 on that synthetic day.
from test_duplicate_entry_guard import Broker  # noqa: E402

LIMIT = TI.TRIGGER_MAX_AGE_SEC


def bar(day, h, m, c, hi=None, lo=None):
    t0 = datetime(day.year, day.month, day.day, h, m, tzinfo=CT)
    return {"t": t0.astimezone(timezone.utc).isoformat(), "o": c, "h": hi if hi is not None else c + 0.05,
            "l": lo if lo is not None else c - 0.05, "c": c, "v": 1000, "tf": 5}


def ts(day, h, m, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=CT)


class TestFreshnessUnit(unittest.TestCase):
    day = date(2026, 12, 30)

    def auth(self, b, now, limit=LIMIT):
        ev = TI.make_evidence(b, True, op="<", level=263.48)
        ident = {"underlying": "IWM", "expiry": "2026-12-31", "right": "P", "structure": "single",
                 "legs": ["IWM261231P00263000"], "direction": "short", "strike": 263.0}
        return TI.authorize_entry(tid="T", original=ident, proposed=ident, evidence=ev, now_ts=now.timestamp(),
                                  max_trigger_age_sec=limit)

    def test_limit_constant(self):
        self.assertEqual(LIMIT, 390)

    def test_fresh(self):
        d = self.auth(bar(self.day, 10, 10, 263.19), ts(self.day, 10, 15, 30))
        self.assertTrue(d.ok, d.reason)

    def test_boundary_equal_limit_allowed(self):
        close = ts(self.day, 10, 15)
        self.assertTrue(self.auth(bar(self.day, 10, 10, 263.19), close + timedelta(seconds=LIMIT)).ok)

    def test_boundary_just_over_limit_blocked(self):
        close = ts(self.day, 10, 15)
        d = self.auth(bar(self.day, 10, 10, 263.19), close + timedelta(seconds=LIMIT + 1))
        self.assertFalse(d.ok)
        self.assertEqual(d.code, "ENTRY_BLOCKED_STALE_TRIGGER")

    def test_stale(self):
        logs = []
        ev = TI.make_evidence(bar(self.day, 10, 10, 263.19), True, op="<", level=263.48)
        ident = {"underlying": "IWM"}
        d = TI.authorize_entry(tid="T", original=ident, proposed=ident, evidence=ev,
                               now_ts=ts(self.day, 10, 39, 34).timestamp(), max_trigger_age_sec=LIMIT,
                               log=lambda e, **k: logs.append((e, k)))
        self.assertFalse(d.ok)
        self.assertEqual(logs[0][0], "ENTRY_BLOCKED_STALE_TRIGGER")
        k = logs[0][1]
        self.assertEqual(k["bar_close_ct"], "2026-12-30T10:15:00-06:00")
        self.assertAlmostEqual(k["age_sec"], 1474.0)
        self.assertEqual(k["limit_sec"], 390.0)
        self.assertEqual(k["tid"], "T")

    def test_missing_timestamp_fails_closed(self):
        b = bar(self.day, 10, 10, 263.19)
        del b["t"]
        ok, info = TI.trigger_bar_freshness(b, ts(self.day, 10, 15, 20).timestamp())
        self.assertFalse(ok)
        self.assertIsNone(info["bar_close_ct"])
        d = self.auth(b, ts(self.day, 10, 15, 20))
        self.assertFalse(d.ok)

    def test_unparseable_timestamp_fails_closed(self):
        b = bar(self.day, 10, 10, 263.19)
        b["t"] = "not-a-time"
        ok, info = TI.trigger_bar_freshness(b, ts(self.day, 10, 15, 20).timestamp())
        self.assertFalse(ok)
        self.assertFalse(self.auth(b, ts(self.day, 10, 15, 20)).ok)

    def test_early_close_day_same_limit(self):
        day = date(2026, 12, 24)
        self.assertTrue(self.auth(bar(day, 11, 0, 263.0), ts(day, 11, 6)).ok)
        self.assertFalse(self.auth(bar(day, 11, 0, 263.0), ts(day, 11, 30)).ok)

    def test_engine_path_unchanged_without_limit(self):
        ev = TI.make_evidence(bar(self.day, 10, 10, 263.19), True, op="<", level=263.48)
        ident = {"underlying": "IWM"}
        d = TI.authorize_entry(tid="T", original=ident, proposed=ident, evidence=ev,
                               now_ts=ts(self.day, 10, 39, 34).timestamp())
        self.assertTrue(d.ok)


def make(tmp, day, path_iwm, path_spy=None):
    data = FakeData(iwm_path=path_iwm, path=path_spy or (lambda i: 737.0))
    clock = {"now": ts(day, 8, 30)}
    br = Broker(data, lambda: clock["now"])
    r = D.DailyPaperRunner(day, data, br, run_dir=Path(tmp) / "run", track_path=Path(tmp) / "trades.jsonl",
                           root=Path(tmp) / "sandbox", echo=False, wait_fill_sec=0, sleep=lambda s: None, mode="test",
                           wake=lambda p: {"status": "recorded"})
    return r, br, data


def isolate(r, br):
    """Drop positions/orders the synthetic scoring opened earlier, so the replayed candidate is judged on its own."""
    r.st["positions"] = []
    r.st["closed"] = []
    r.st["entries"] = 0
    br.pos.clear()
    br.orders.clear()
    br.posts.clear()


def events(r):
    return [json.loads(l) for l in r.log_path.read_text().splitlines()] if r.log_path.exists() else []


def run_until(r, day, start, end, step_s=20):
    t = start
    while t <= end:
        r.tick(t)
        t += timedelta(seconds=step_s)


class TestReplays(unittest.TestCase):
    def test_dec30_iwm_stale_entry_blocked_after_pause(self):
        day = DAY
        # synthetic IWM path: drifts down; the 10:10 bar closes 263.19 < 263.48
        def path(i):
            # minute index from 8:30
            sched = {100: 263.19, 101: 263.19}
            return 264.6 - 0.012 * i
        with tempfile.TemporaryDirectory() as tmp:
            r, br, data = make(tmp, day, path)
            data.quote_override["IWM261231P00263000"] = 1.10
            r.start(ts(day, 9, 3))
            run_until(r, day, ts(day, 9, 4), ts(day, 10, 14, 44))
            isolate(r, br)
            plan = {"structure": "single", "underlying": "IWM", "expiry": "2026-12-31", "right": "P",
                    "legs": [{"occ": "IWM261231P00263000", "strike": 263.0, "side": "buy"}]}
            c = armed_cand(r, sym="IWM", direction="short", cid="COMPOSITE-SWING-IWM-SHORT-1230-1", plan=plan,
                           now=ts(day, 10, 10, 7), invalidate={"op": ">", "level": 264.96})
            c["trigger"] = {"op": "<", "level": 263.48, "kind": "close"}
            # confirm the synthetic 10:10 bar closes below the trigger
            b = [x for x in data.bars("IWM", "5Min", ts(day, 10, 39)) if x["t"][11:16] == "16:10"][0]
            self.assertLess(b["c"], 263.48)
            # loop pause 10:14:44 -> 10:39:35, resume
            r.tick(ts(day, 10, 39, 35))
            evs = [e["ev"] for e in events(r)]
            self.assertEqual(br.posts, [], "stale trigger must not send an entry")
            self.assertEqual(r.st["positions"], [])
            self.assertIn("ENTRY_BLOCKED_STALE_TRIGGER", evs)
            self.assertIn(c["cid"], r.st["armed"], "candidate stays armed for a fresh trigger bar")
            blocked = [e for e in events(r) if e["ev"] == "ENTRY_BLOCKED_STALE_TRIGGER"][0]
            self.assertEqual(blocked["limit_sec"], 390.0)
            self.assertGreater(blocked["age_sec"], 390.0)

    def test_dec29_spy_stale_entry_blocked(self):
        day = DAY
        with tempfile.TemporaryDirectory() as tmp:
            r, br, data = make(tmp, day, lambda i: 267.0, path_spy=lambda i: 737.6 - 0.004 * i)
            r.start(ts(day, 8, 30))
            run_until(r, day, ts(day, 8, 31), ts(day, 9, 19, 5))
            isolate(r, br)
            plan = {"structure": "vertical", "underlying": "SPY", "expiry": "2026-12-30", "right": "P", "width": 5.0,
                    "legs": [{"occ": "SPY261230P00737000", "strike": 737.0, "side": "buy"},
                             {"occ": "SPY261230P00732000", "strike": 732.0, "side": "sell"}]}
            c = armed_cand(r, sym="SPY", direction="short", cid="OPENING-RANGE-BREAK-SPY-SHORT-1229-1", plan=plan,
                           now=ts(day, 9, 15, 10), invalidate={"op": ">", "level": 738.02})
            c["trigger"] = {"op": "<", "level": 737.57, "kind": "close"}
            b = [x for x in data.bars("SPY", "5Min", ts(day, 10, 8)) if x["t"][11:16] == "15:15"][0]
            self.assertLess(b["c"], 737.57)
            run_until(r, day, ts(day, 9, 19, 25), ts(day, 9, 19, 5) + timedelta(minutes=0))  # no-op
            # pause 9:19:05 -> 10:08:37
            r.tick(ts(day, 10, 8, 37))
            evs = [e["ev"] for e in events(r)]
            self.assertEqual(br.posts, [])
            self.assertEqual(r.st["positions"], [])
            self.assertIn("ENTRY_BLOCKED_STALE_TRIGGER", evs)
            blocked = [e for e in events(r) if e["ev"] == "ENTRY_BLOCKED_STALE_TRIGGER"]
            self.assertEqual(blocked[0]["bar_close_ct"], f"{DAY.isoformat()}T09:20:00-06:00")

    def test_fresh_trigger_still_enters(self):
        day = DAY
        with tempfile.TemporaryDirectory() as tmp:
            r, br, data = make(tmp, day, lambda i: 264.6 - 0.012 * i)
            data.quote_override["IWM261231P00263000"] = 1.10
            r.start(ts(day, 9, 3))
            run_until(r, day, ts(day, 9, 4), ts(day, 10, 14, 44))
            isolate(r, br)
            plan = {"structure": "single", "underlying": "IWM", "expiry": "2026-12-31", "right": "P",
                    "legs": [{"occ": "IWM261231P00263000", "strike": 263.0, "side": "buy"}]}
            c = armed_cand(r, sym="IWM", direction="short", cid="FRESH-1", plan=plan,
                           now=ts(day, 10, 10, 7), invalidate={"op": ">", "level": 264.96})
            c["trigger"] = {"op": "<", "level": 263.48, "kind": "close"}
            r.tick(ts(day, 10, 15, 25))     # 25 s after the 10:15 close: fresh
            self.assertEqual(len(br.posts), 1)
            self.assertEqual(len(r.st["positions"]), 1)

    def test_after_pause_candidate_enters_on_bar_closing_after_resume(self):
        day = DAY
        with tempfile.TemporaryDirectory() as tmp:
            r, br, data = make(tmp, day, lambda i: 264.6 - 0.012 * i)
            data.quote_override["IWM261231P00263000"] = 1.10
            r.start(ts(day, 9, 3))
            run_until(r, day, ts(day, 9, 4), ts(day, 10, 14, 44))
            isolate(r, br)
            plan = {"structure": "single", "underlying": "IWM", "expiry": "2026-12-31", "right": "P",
                    "legs": [{"occ": "IWM261231P00263000", "strike": 263.0, "side": "buy"}]}
            c = armed_cand(r, sym="IWM", direction="short", cid="REARM-1", plan=plan,
                           now=ts(day, 10, 10, 7), invalidate={"op": ">", "level": 264.96})
            c["trigger"] = {"op": "<", "level": 263.48, "kind": "close"}
            r.tick(ts(day, 10, 39, 35))
            self.assertEqual(br.posts, [])
            self.assertIn(c["cid"], r.st["armed"])
            self.assertIn("LOOP_PAUSE_DETECTED", [e["ev"] for e in events(r)])
            # 10:35 bar closed 10:40, before resume? resume is 10:39:35, so 10:40 close is after resume
            run_until(r, day, ts(day, 10, 39, 55), ts(day, 10, 40, 35))
            self.assertEqual(len(br.posts), 1, "a trigger bar that closed after the resume may enter")
            pos = r.st["positions"][0]
            self.assertGreaterEqual(pos["evidence_bar"]["t"][11:16], "16:35")



if __name__ == "__main__":
    unittest.main()
