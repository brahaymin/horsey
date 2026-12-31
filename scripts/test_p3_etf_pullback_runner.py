#!/usr/bin/env python3
"""Unit tests for G-HYP-02 (P3) Three-ETF Pullback Paper Runner."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import p3_etf_pullback_runner as P3  # noqa: E402


def _make_business_dates(n: int, start: date = date(2025, 1, 2)) -> List[date]:
    out: List[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _make_bars(
    closes: List[float],
    start: date = date(2025, 1, 2),
    high_pad: float = 1.0,
    low_pad: float = 1.0,
    overrides: Dict[int, Dict[str, float]] | None = None,
) -> List[Dict[str, Any]]:
    dates = _make_business_dates(len(closes), start=start)
    bars: List[Dict[str, Any]] = []
    for idx, (d, c) in enumerate(zip(dates, closes)):
        row = {
            "t": f"{d.isoformat()}T05:00:00Z",
            "o": c,
            "h": c + high_pad,
            "l": max(0.5, c - low_pad),
            "c": c,
            "v": 100000,
        }
        if overrides and idx in overrides:
            row.update(overrides[idx])
        bars.append(row)
    return bars


class FakeBrokerClient(P3.AlpacaPaperClient):
    """In-memory paper broker client for deterministic unit tests (zero network)."""

    def __init__(self, positions: List[Dict[str, Any]] | None = None, orders: List[Dict[str, Any]] | None = None):
        super().__init__(key_id="PKTESTFAKE0000000000", secret="testsecret", base_url=P3.ALPACA_PAPER_HOST)
        self.fake_positions = list(positions or [])
        self.fake_orders = list(orders or [])
        self.submitted: List[Dict[str, Any]] = []

    def get_positions(self) -> List[Dict[str, Any]]:
        return list(self.fake_positions)

    def get_orders(self, status: str = "all", after: str | None = None, limit: int = 200) -> List[Dict[str, Any]]:
        return list(self.fake_orders)

    def submit_market_order(self, symbol: str, qty: int, side: str, client_order_id: str) -> Dict[str, Any]:
        # Still run parent validation checks
        P3.validate_paper_base_url(self.base_url)
        if symbol not in P3.UNIVERSE:
            raise P3.PaperOnlyError(f"Non-universe: {symbol}")
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
            raise P3.PaperOnlyError(f"Bad qty: {qty}")
        order = {
            "id": f"ord-{len(self.submitted) + 1}",
            "symbol": symbol,
            "qty": str(qty),
            "side": side,
            "status": "accepted",
            "client_order_id": client_order_id,
            "asset_class": "us_equity",
        }
        self.submitted.append(order)
        self.fake_orders.append(order)
        return order


class TestPaperOnlyAndGuards(unittest.TestCase):
    def test_paper_host_guard_accepts_paper_and_rejects_live(self):
        self.assertEqual(P3.validate_paper_base_url("https://paper-api.alpaca.markets"), P3.ALPACA_PAPER_HOST)
        self.assertEqual(P3.validate_paper_base_url("https://paper-api.alpaca.markets/"), P3.ALPACA_PAPER_HOST)
        for bad in (
            "",
            "https://api.alpaca.markets",
            "https://api.alpaca.markets/",
            "http://paper-api.alpaca.markets",
            "https://paper-api.alpaca.markets.evil.com",
            "https://broker-api.alpaca.markets",
        ):
            with self.assertRaises(P3.PaperOnlyError):
                P3.validate_paper_base_url(bad)

    def test_client_rejects_non_universe_and_fractional_qty(self):
        client = FakeBrokerClient()
        with self.assertRaises(P3.PaperOnlyError):
            client.submit_market_order("AAPL", 10, "buy", "horsey-p3-20261221-AAPL-buy-1")
        with self.assertRaises(P3.PaperOnlyError):
            client.submit_market_order("SPY261222C00730000", 1, "buy", "horsey-p3-20261221-OPT-buy-1")
        with self.assertRaises(P3.PaperOnlyError):
            client.submit_market_order("SPY", 0, "buy", "horsey-p3-20261221-SPY-buy-1")
        with self.assertRaises(P3.PaperOnlyError):
            client.submit_market_order("SPY", 1.5, "buy", "horsey-p3-20261221-SPY-buy-1")  # type: ignore[arg-type]

    def test_kill_flag_blocks_all_orders_and_never_clears(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = P3.default_run_dir(root)
            kill_file = root / "pod" / "runner_control" / "KILL"
            kill_file.parent.mkdir(parents=True, exist_ok=True)
            kill_file.write_text(json.dumps({"reason": "cio halt"}), encoding="utf-8")

            client = FakeBrokerClient()
            eval_stub = {
                "session_date": "2026-12-21",
                "planned_exits": [{"symbol": "SPY", "sleeve": "S1", "rule": "pdh", "qty": 10, "entry_date": "2026-12-18", "entry_price": 700.0, "close_price": 710.0, "reason": "pdh_hit"}],
                "planned_entries": [{"symbol": "QQQ", "sleeve": "S2", "label": "BB20", "rule": "pdh", "qty": 14, "close_price": 680.0, "est_notional": 9520.0}],
                "sw60_paused_skips": [],
                "entry_skips": [],
                "sw60_table": [],
                "bar_summary": {},
            }
            state = P3.load_state(run_dir)
            res = P3.execute_p3_session(client, eval_stub, state, run_dir, root=root, execute=True)
            self.assertEqual(res["mode"], "execute_blocked_kill")
            self.assertTrue(res["kill_flag_set"])
            self.assertEqual(res["orders_submitted"], 0)
            self.assertEqual(len(client.submitted), 0)
            self.assertTrue(kill_file.exists(), "Runner must NEVER clear the KILL flag")

            # Also verify per-run KILL flag
            kill_file.unlink()
            run_kill = run_dir / "KILL"
            run_kill.parent.mkdir(parents=True, exist_ok=True)
            run_kill.write_text("{}", encoding="utf-8")
            res2 = P3.execute_p3_session(client, eval_stub, state, run_dir, root=root, execute=True)
            self.assertEqual(res2["mode"], "execute_blocked_kill")
            self.assertEqual(len(client.submitted), 0)
            self.assertTrue(run_kill.exists())


class TestSignalsExitsAndPriority(unittest.TestCase):
    def test_all_six_signals_and_exits(self):
        # 265 bars trending gently up from 100 -> 130 so C > 200 SMA
        n = 265
        closes = [100.0 + 0.1 * i for i in range(n)]
        # Make final 3 bars down days with low IBS, RSI(2) < 10, BB20 -2SD breach
        # Keep close above 200 SMA (~116)
        closes[-3] = 126.0
        closes[-2] = 125.0
        closes[-1] = 120.0  # sharp dip below BB20 -2SD, 3 down days, RSI(2) < 10, still > SMA200 (~116)
        overrides = {
            n - 1: {"o": 124.0, "h": 125.0, "l": 119.9, "c": 120.0},  # IBS = 0.1 / 5.1 = 0.0196 < 0.15
        }
        raw = _make_bars(closes, start=date(2025, 1, 2), overrides=overrides)
        dates = [date.fromisoformat(b["t"][:10]) for b in raw]
        # Build calendar so last bar has bleft == 3 (add 2 extra days in same month if needed)
        last_d = dates[-1]
        cal = list(dates)
        # Ensure exactly 2 more trading days in last_d's month -> bleft == 3
        d_next = last_d + timedelta(days=1)
        added = 0
        while added < 2 and d_next.month == last_d.month:
            if d_next.weekday() < 5:
                cal.append(d_next)
                added += 1
            d_next += timedelta(days=1)

        df = P3.prepare_bars_df(raw, calendar_dates=cal)
        masks = P3.compute_signal_masks(df)

        self.assertTrue(bool(masks["bb"][-1]), "S2 BB20 -2SD should fire")
        self.assertTrue(bool(masks["ibs"][-1]), "S1 IBS < 0.15 should fire")
        self.assertTrue(bool(masks["down3"][-1]), "S5 3 down days & C > 200 SMA should fire")
        self.assertTrue(bool(masks["rsi2"][-1]), "S6 RSI(2) < 10 & C > 200 SMA should fire")
        if added == 2:
            self.assertEqual(int(df.iloc[-1]["bleft"]), 3)
            self.assertTrue(bool(masks["tom"][-1]), "S3 TOM 3d dip should fire when bleft==3 and ret5<0")

        # Test Red Monday explicitly on a Monday bar with ret1 < 0
        mon_idx = next(i for i in range(210, n) if df.iloc[i]["dow"] == 0)
        closes_mon = list(closes)
        closes_mon[mon_idx] = closes_mon[mon_idx - 1] - 1.5
        df_mon = P3.prepare_bars_df(_make_bars(closes_mon, start=date(2025, 1, 2)))
        masks_mon = P3.compute_signal_masks(df_mon)
        self.assertTrue(bool(masks_mon["mon"][mon_idx]), "S4 Red Monday should fire on negative Monday")

        # Test exits: PDH, SMA5, TOM, max_hold
        pos_pdh = {"symbol": "SPY", "sleeve": "S1", "rule": "pdh", "qty": 10, "entry_date": df.iloc[-5]["date"].isoformat(), "entry_price": 120.0}
        df_pdh = df.copy()
        df_pdh.loc[df_pdh.index[-2], "h"] = 119.0
        df_pdh.loc[df_pdh.index[-1], "c"] = 120.5
        hit, reason = P3.evaluate_exit_for_position(pos_pdh, df_pdh)
        self.assertTrue(hit)
        self.assertIn("pdh_hit", reason)

        pos_sma5 = {"symbol": "SPY", "sleeve": "S6", "rule": "sma5", "qty": 10, "entry_date": df.iloc[-5]["date"].isoformat(), "entry_price": 120.0}
        df_sma5 = df.copy()
        df_sma5.loc[df_sma5.index[-1], "c"] = float(df_sma5.iloc[-1]["sma5"]) + 2.0
        hit2, reason2 = P3.evaluate_exit_for_position(pos_sma5, df_sma5)
        self.assertTrue(hit2)
        self.assertIn("sma5_hit", reason2)

        # TOM exit: entry in prior month, today is bday >= 3 in new month
        tom_dates = _make_business_dates(265, start=date(2025, 1, 2))
        df_tom = P3.prepare_bars_df(_make_bars([100.0] * 265, start=date(2025, 1, 2)), calendar_dates=tom_dates)
        # Find a bar where bday == 3 and pick entry_date in previous month
        idx_b3 = next(i for i in range(210, 265) if int(df_tom.iloc[i]["bday"]) == 3)
        sub_df = df_tom.iloc[: idx_b3 + 1].copy()
        pos_tom = {"symbol": "SPY", "sleeve": "S3", "rule": "tom", "qty": 10, "entry_date": sub_df.iloc[-5]["date"].isoformat(), "entry_price": 100.0}
        hit3, reason3 = P3.evaluate_exit_for_position(pos_tom, sub_df)
        self.assertTrue(hit3)
        self.assertIn("tom_exit", reason3)

    def test_priority_tie_break_and_slot_caps(self):
        # Construct 3 symbols where multiple sleeves fire on the same bar
        n = 265
        base = [100.0 + 0.1 * i for i in range(n)]
        # SPY triggers S5 (down3) + S6 (rsi2) + S1 (ibs) + S2 (bb) -> S2 (BB20) must win!
        c_spy = list(base)
        c_spy[-3], c_spy[-2], c_spy[-1] = 126.0, 125.0, 120.0
        o_spy = {n - 1: {"o": 124.0, "h": 125.0, "l": 119.9, "c": 120.0}}

        # QQQ triggers S1 (ibs) only (not BB20)
        c_qqq = list(base)
        c_qqq[-1] = c_qqq[-2] - 0.1
        o_qqq = {n - 1: {"o": c_qqq[-1] + 2.0, "h": c_qqq[-1] + 2.0, "l": c_qqq[-1] - 0.05, "c": c_qqq[-1]}}

        # IWM triggers S5 (down3) + S6 (rsi2) -> S6 (RSI2) must beat S5 (Down3)!
        c_iwm = list(base)
        c_iwm[-3], c_iwm[-2], c_iwm[-1] = 126.2, 126.0, 125.2
        o_iwm = {n - 1: {"o": 125.2, "h": 126.0, "l": 124.5, "c": 125.2}}  # IBS ~0.47 (no IBS, no BB20)

        bars_by_sym = {
            "SPY": P3.prepare_bars_df(_make_bars(c_spy, overrides=o_spy)),
            "QQQ": P3.prepare_bars_df(_make_bars(c_qqq, overrides=o_qqq)),
            "IWM": P3.prepare_bars_df(_make_bars(c_iwm, overrides=o_iwm)),
        }
        ev = P3.evaluate_p3_session(bars_by_sym, open_positions={})
        entries = ev["planned_entries"]
        self.assertEqual(len(entries), 3)
        # Priority order: S2 (SPY) -> S1 (QQQ) -> S6 (IWM)
        self.assertEqual([(e["symbol"], e["sleeve"]) for e in entries], [("SPY", "S2"), ("QQQ", "S1"), ("IWM", "S6")])
        # Verify exact integer shares and <= $10,000 notional per slot
        for e in entries:
            self.assertIsInstance(e["qty"], int)
            self.assertLessEqual(e["qty"] * e["close_price"], P3.NOTIONAL_PER_SLOT + 1e-9)
            self.assertEqual(e["qty"], int(P3.NOTIONAL_PER_SLOT // e["close_price"]))


class TestSW60CausalSwitch(unittest.TestCase):
    def test_sw60_warmup_pause_resume_and_zero_lookahead(self):
        # Build 300 bars where S1 (IBS < 0.15) fires repeatedly in the last 60 sessions and LOSES money
        n = 300
        closes = [100.0] * n
        overrides: Dict[int, Dict[str, float]] = {}
        # Create 6 losing S1 trades between bar 245 and bar 295:
        # Entry on bar k (low IBS), next bar k+1 closes slightly above k's high ONLY by making k's high small,
        # OR even simpler: bar k closes at 100 (h=102, l=99.95 -> IBS=0.024), bar k+1 closes at 99.0, ...,
        # wait: pdh exits when c[j] > h[j-1]. To make a losing PDH trade:
        # bar k: c=100, h=105, l=99.95 (IBS < 0.15, enters at 100)
        # bar k+1: c=95, h=96, l=94 (drops to 95, does not exceed h[k]=105)
        # bar k+2: c=97, h=98, l=95 (exceeds h[k+1]=96 -> exits at 97! PnL = -3/sh -> LOSS!)
        # bar k+3: c=100, h=101, l=99 (reset)
        for idx_start in (245, 252, 259, 266, 273, 280):
            closes[idx_start] = 100.0
            overrides[idx_start] = {"o": 104.0, "h": 105.0, "l": 99.95, "c": 100.0}
            closes[idx_start + 1] = 95.0
            overrides[idx_start + 1] = {"o": 96.0, "h": 96.0, "l": 94.0, "c": 95.0}
            closes[idx_start + 2] = 97.0
            overrides[idx_start + 2] = {"o": 95.5, "h": 98.0, "l": 95.0, "c": 97.0}
            closes[idx_start + 3] = 100.0
            overrides[idx_start + 3] = {"o": 99.5, "h": 101.0, "l": 99.0, "c": 100.0}

        df = P3.prepare_bars_df(_make_bars(closes, overrides=overrides))

        # At bar 265: only 3 completed prior trades (< 5) -> MUST stay ACTIVE (warmup_lt_5)
        st_early = P3.evaluate_sw60_for_bar("SPY", df, eval_idx=265)["S1"]
        self.assertLess(st_early.prior_completed_total, 5)
        self.assertTrue(st_early.active)
        self.assertEqual(st_early.reason, "warmup_lt_5")

        # At bar 295: 6 completed losing trades in trailing 60 sessions -> MUST be PAUSED
        st_late = P3.evaluate_sw60_for_bar("SPY", df, eval_idx=295)["S1"]
        self.assertGreaterEqual(st_late.prior_completed_total, 5)
        self.assertEqual(st_late.window_60_count, 6)
        self.assertLess(st_late.window_60_avg_pnl, 0.0)
        self.assertFalse(st_late.active)
        self.assertEqual(st_late.reason, "sw60_paused_le_zero")

        # Zero lookahead check: mutate bars 296..299 wildly -> status at 295 must be 100% identical
        closes_mut = list(closes)
        for k in range(296, 300):
            closes_mut[k] = 500.0
        df_mut = P3.prepare_bars_df(_make_bars(closes_mut, overrides=overrides))
        st_late_mut = P3.evaluate_sw60_for_bar("SPY", df_mut, eval_idx=295)["S1"]
        self.assertEqual(st_late, st_late_mut)


class TestExecutionIdempotencyAndSanitization(unittest.TestCase):
    def test_dry_run_and_idempotency_and_options_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = P3.default_run_dir(root)
            # Broker holds an SPY option position (must be ignored!) and 10 shares of IWM (to be exited)
            client = FakeBrokerClient(
                positions=[
                    {"symbol": "SPY261222C00730000", "asset_class": "us_option", "qty": "2", "side": "long"},
                    {"symbol": "IWM", "asset_class": "us_equity", "qty": "37", "side": "long"},
                ]
            )
            eval_stub = {
                "session_date": "2026-12-22",
                "bar_summary": {
                    s: {"date": "2026-12-22", "bars_loaded": 495, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
                        "sma5": 100.0, "sma20": 100.0, "sma200": 95.0, "rsi2": 5.0, "ibs": 0.1,
                        "ret1_pct": -1.0, "ret5_pct": -2.0, "dow": 1, "bday": 16, "bleft": 7, "down3": False}
                    for s in P3.UNIVERSE
                },
                "held_positions": [],
                "planned_exits": [
                    {"symbol": "IWM", "sleeve": "S1", "rule": "pdh", "qty": 37, "entry_date": "2026-12-18",
                     "entry_price": 265.0, "close_price": 270.0, "est_pnl": 185.0, "reason": "pdh_hit"}
                ],
                "planned_entries": [
                    {"symbol": "SPY", "sleeve": "S2", "label": "BB20 -2SD -> C > PDH", "rule": "pdh",
                     "qty": 13, "close_price": 730.0, "est_notional": 9490.0}
                ],
                "sw60_paused_skips": [],
                "entry_skips": [],
                "sw60_table": [],
            }
            state = P3.load_state(run_dir)
            state["positions"]["IWM"] = {
                "symbol": "IWM", "sleeve": "S1", "rule": "pdh", "qty": 37,
                "entry_date": "2026-12-18", "entry_price": 265.0,
            }

            # 1. Dry-run submits ZERO orders and does not write state.json
            dry = P3.execute_p3_session(client, eval_stub, state, run_dir, root=root, execute=False)
            self.assertEqual(dry["mode"], "dry_run")
            self.assertEqual(dry["orders_submitted"], 0)
            self.assertEqual(len(client.submitted), 0)
            self.assertFalse((run_dir / "state.json").exists())

            # 2. First --execute submits 1 exit (IWM sell 37) + 1 entry (SPY buy 13)
            ex1 = P3.execute_p3_session(client, eval_stub, state, run_dir, root=root, execute=True)
            self.assertEqual(ex1["orders_submitted"], 2)
            self.assertEqual([(o["symbol"], o["side"], o["qty"]) for o in client.submitted],
                             [("IWM", "sell", "37"), ("SPY", "buy", "13")])

            # 3. Same-day re-run MUST submit 0 additional orders (idempotent)
            state2 = P3.load_state(run_dir)
            ex2 = P3.execute_p3_session(client, eval_stub, state2, run_dir, root=root, execute=True)
            self.assertEqual(ex2["orders_submitted"], 0)
            self.assertEqual(len(client.submitted), 2)

            # 4. Sanitized shared payload passes PII scan cleanly
            clean_json, md_text = P3.build_sanitized_shared_payload(ex1, state2)
            self.assertEqual(P3.scan_for_forbidden_content(json.dumps(clean_json)), [])
            self.assertEqual(P3.scan_for_forbidden_content(md_text), [])

    def test_sanitizer_catches_pii_and_secrets(self):
        for bad_sample in (
            "account 5831 balance",
            "key=PKABCDEFGHIJKLMNOP12",
            "user@example.com",
            "Robinhood account",
            "7ad52fe7-3d09-4438-bfa9-552a13aef8b6",
        ):
            hits = P3.scan_for_forbidden_content(bad_sample)
            self.assertTrue(len(hits) > 0, f"Sanitizer should catch: {bad_sample}")


class TestHolidayAndEarlyCloseGuards(unittest.TestCase):
    CAL_DEC = [
        {"date": "2026-12-23", "open": "09:30", "close": "16:00"},
        {"date": "2026-12-24", "open": "09:30", "close": "13:00"},
        {"date": "2026-12-28", "open": "09:30", "close": "16:00"},
    ]

    def test_dec25_holiday_skips_with_zero_orders(self):
        for execute in (False, True):
            g = P3.check_market_session_guard(
                as_of_date=date(2026, 12, 25),
                calendar_entries=self.CAL_DEC,
                execute=execute,
                now_ct=datetime(2026, 12, 25, 14, 52, tzinfo=P3.CT),
                clock={"is_open": False, "timestamp": "2026-12-25T15:52:00-05:00"},
            )
            self.assertFalse(g["allowed"])
            self.assertEqual(g["status"], "skipped_market_closed_holiday")
            self.assertFalse(g["is_trading_day"])

    def test_dec24_early_close_window_parsed_and_allowed_at_1152_ct(self):
        g = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 24),
            calendar_entries=self.CAL_DEC,
            execute=True,
            now_ct=datetime(2026, 12, 24, 11, 52, tzinfo=P3.CT),
            clock={"is_open": True, "timestamp": "2026-12-24T12:52:00-05:00"},
        )
        self.assertTrue(g["allowed"])
        self.assertEqual(g["status"], "ok")
        self.assertTrue(g["is_early_close"])
        self.assertEqual(g["session_open_ct"], "08:30")
        self.assertEqual(g["session_close_ct"], "12:00")

    def test_dec24_early_close_skips_at_1200_ct_and_1452_ct(self):
        for hh, mm in ((12, 0), (14, 52)):
            g = P3.check_market_session_guard(
                as_of_date=date(2026, 12, 24),
                calendar_entries=self.CAL_DEC,
                execute=True,
                now_ct=datetime(2026, 12, 24, hh, mm, tzinfo=P3.CT),
                clock={"is_open": True, "timestamp": f"2026-12-24T{hh+1:02d}:{mm:02d}:00-05:00"},
            )
            self.assertFalse(g["allowed"])
            self.assertEqual(g["status"], "skipped_after_early_close")
            self.assertTrue(g["is_early_close"])

    def test_normal_day_allowed_at_1452_ct(self):
        g = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 23),
            calendar_entries=self.CAL_DEC,
            execute=True,
            now_ct=datetime(2026, 12, 23, 14, 52, tzinfo=P3.CT),
            clock={"is_open": True, "timestamp": "2026-12-23T15:52:00-05:00"},
        )
        self.assertTrue(g["allowed"])
        self.assertFalse(g["is_early_close"])
        self.assertEqual(g["session_close_ct"], "15:00")

    def test_clock_closed_or_api_errors_fail_closed_on_execute(self):
        g_closed = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 24),
            calendar_entries=self.CAL_DEC,
            execute=True,
            now_ct=datetime(2026, 12, 24, 11, 52, tzinfo=P3.CT),
            clock={"is_open": False, "timestamp": "2026-12-24T12:52:00-05:00"},
        )
        self.assertFalse(g_closed["allowed"])
        self.assertEqual(g_closed["status"], "skipped_market_closed")

        g_cal_err = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 24),
            calendar_entries=None,
            execute=True,
            calendar_error="HTTP 503",
        )
        self.assertFalse(g_cal_err["allowed"])
        self.assertEqual(g_cal_err["status"], "skipped_calendar_error")

        g_clk_err = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 24),
            calendar_entries=self.CAL_DEC,
            execute=True,
            clock_error="timeout",
        )
        self.assertFalse(g_clk_err["allowed"])
        self.assertEqual(g_clk_err["status"], "skipped_clock_error")

    def test_dry_run_dec24_reports_early_close_metadata(self):
        g = P3.check_market_session_guard(
            as_of_date=date(2026, 12, 24),
            calendar_entries=self.CAL_DEC,
            execute=False,
        )
        self.assertTrue(g["allowed"])
        self.assertTrue(g["is_early_close"])
        self.assertEqual(g["session_close_ct"], "12:00")



# ---------------------------------------------------------------------------
# Fill reconciliation tests (synthetic fixtures only)
# ---------------------------------------------------------------------------
def _synthetic_state():
    return {
        "strategy": "G-HYP-02-P3",
        "positions": {
            "IWM": {"symbol": "IWM", "sleeve": "S1", "rule": "pdh", "qty": 10, "entry_date": "2026-12-28",
                    "entry_price": 100.00, "est_notional": 1000.0, "order_status": "pending_new"},
            "QQQ": {"symbol": "QQQ", "sleeve": "S4", "rule": "pdh", "qty": 5, "entry_date": "2026-12-28",
                    "entry_price": 200.00, "est_notional": 1000.0, "order_status": "pending_new"},
        },
        "orders_by_date": {
            "2026-12-28": {
                "horsey-p3-20261228-IWM-buy-1": {"symbol": "IWM", "side": "buy", "qty": 10, "status": "pending_new"},
                "horsey-p3-20261228-QQQ-buy-1": {"symbol": "QQQ", "side": "buy", "qty": 5, "status": "pending_new"},
            }
        },
        "realized_pnl": 0.0,
        "closed_trades_count": 0,
    }


def _border(coid, sym, side, qty, status, filled_qty=0, avg=None):
    return {"client_order_id": coid, "symbol": sym, "side": side, "qty": str(qty), "status": status,
            "filled_qty": str(filled_qty), "filled_avg_price": None if avg is None else str(avg),
            "asset_class": "us_equity"}


class ReconcileBroker:
    base_url = P3.ALPACA_PAPER_HOST

    def __init__(self, orders, positions=None, fail=False):
        self.orders = list(orders)
        self.positions = list(positions or [])
        self.fail = fail
        self.writes = []

    def get_orders(self, status="all", after=None, limit=500):
        if self.fail:
            raise RuntimeError("synthetic broker read failure")
        return list(self.orders)

    def get_order_by_client_order_id(self, coid):
        if self.fail:
            raise RuntimeError("synthetic broker read failure")
        return next((o for o in self.orders if o["client_order_id"] == coid), None)

    def get_positions(self):
        if self.fail:
            raise RuntimeError("synthetic broker read failure")
        return list(self.positions)

    def submit_market_order(self, *a, **k):
        self.writes.append(("submit", a, k))
        raise AssertionError("order submitted during reconciliation")


class TestFillReconciliation(unittest.TestCase):
    def test_filled_entries_take_actual_fill_and_keep_estimate(self):
        st = _synthetic_state()
        orders = {
            "horsey-p3-20261228-IWM-buy-1": _border("horsey-p3-20261228-IWM-buy-1", "IWM", "buy", 10, "filled", 10, 100.25),
            "horsey-p3-20261228-QQQ-buy-1": _border("horsey-p3-20261228-QQQ-buy-1", "QQQ", "buy", 5, "filled", 5, 201.5),
        }
        P3.reconcile_state_with_broker(st, orders, [
            {"symbol": "IWM", "asset_class": "us_equity", "qty": "10", "side": "long"},
            {"symbol": "QQQ", "asset_class": "us_equity", "qty": "5", "side": "long"},
        ])
        iwm, qqq = st["positions"]["IWM"], st["positions"]["QQQ"]
        self.assertEqual(iwm["order_status"], "filled")
        self.assertEqual(iwm["entry_price"], 100.25)
        self.assertEqual(iwm["entry_price_est"], 100.00)
        self.assertEqual(iwm["filled_qty"], 10)
        self.assertEqual(iwm["cost_basis"], 1002.5)
        self.assertEqual(qqq["entry_price"], 201.5)
        self.assertEqual(qqq["entry_price_est"], 200.00)
        self.assertEqual(st["orders_by_date"]["2026-12-28"]["horsey-p3-20261228-IWM-buy-1"]["status"], "filled")
        # Idempotent: second pass changes nothing material.
        snap = json.loads(json.dumps(st))
        P3.reconcile_state_with_broker(st, orders, [])
        for sym in ("IWM", "QQQ"):
            self.assertEqual(st["positions"][sym], snap["positions"][sym])
        self.assertEqual(st["realized_pnl"], 0.0)

    def test_partial_working_canceled_and_rejected_entries(self):
        st = _synthetic_state()
        st["positions"]["SPY"] = {"symbol": "SPY", "sleeve": "S2", "rule": "pdh", "qty": 3,
                                  "entry_date": "2026-12-28", "entry_price": 300.0, "order_status": "pending_new"}
        st["orders_by_date"]["2026-12-28"]["horsey-p3-20261228-SPY-buy-1"] = {
            "symbol": "SPY", "side": "buy", "qty": 3, "status": "pending_new"}
        orders = {
            # partial fill still working
            "horsey-p3-20261228-IWM-buy-1": _border("horsey-p3-20261228-IWM-buy-1", "IWM", "buy", 10, "partially_filled", 4, 100.1),
            # still working, nothing filled -> keep estimate
            "horsey-p3-20261228-QQQ-buy-1": _border("horsey-p3-20261228-QQQ-buy-1", "QQQ", "buy", 5, "accepted", 0, None),
            # rejected with zero fill -> removed
            "horsey-p3-20261228-SPY-buy-1": _border("horsey-p3-20261228-SPY-buy-1", "SPY", "buy", 3, "rejected", 0, None),
        }
        P3.reconcile_state_with_broker(st, orders, None)
        self.assertEqual(st["positions"]["IWM"]["qty"], 4)
        self.assertEqual(st["positions"]["IWM"]["entry_price"], 100.1)
        self.assertEqual(st["positions"]["IWM"]["order_status"], "partially_filled")
        self.assertEqual(st["positions"]["QQQ"]["qty"], 5)
        self.assertEqual(st["positions"]["QQQ"]["entry_price"], 200.00)
        self.assertEqual(st["positions"]["QQQ"]["order_status"], "accepted")
        self.assertNotIn("SPY", st["positions"])

    def test_canceled_after_partial_fill_keeps_filled_shares(self):
        st = _synthetic_state()
        orders = {
            "horsey-p3-20261228-IWM-buy-1": _border("horsey-p3-20261228-IWM-buy-1", "IWM", "buy", 10, "canceled", 6, 100.3),
            "horsey-p3-20261228-QQQ-buy-1": _border("horsey-p3-20261228-QQQ-buy-1", "QQQ", "buy", 5, "expired", 0, None),
        }
        P3.reconcile_state_with_broker(st, orders, None)
        self.assertEqual(st["positions"]["IWM"]["qty"], 6)
        self.assertEqual(st["positions"]["IWM"]["entry_price"], 100.3)
        self.assertNotIn("QQQ", st["positions"])

    def test_exit_fill_updates_realized_pnl_and_failed_exit_restores(self):
        st = _synthetic_state()
        st["positions"] = {}
        st["orders_by_date"]["2026-12-29"] = {
            "horsey-p3-20261229-IWM-sell-1": {"symbol": "IWM", "side": "sell", "qty": 10, "status": "pending_new"},
            "horsey-p3-20261229-QQQ-sell-1": {"symbol": "QQQ", "side": "sell", "qty": 5, "status": "pending_new"},
        }
        st["pending_exits"] = {
            "horsey-p3-20261229-IWM-sell-1": {"client_order_id": "horsey-p3-20261229-IWM-sell-1", "symbol": "IWM",
                "qty": 10, "entry_price": 100.25, "pnl_booked_est": 5.0,
                "position": {"symbol": "IWM", "qty": 10, "entry_price": 100.25, "entry_date": "2026-12-28", "rule": "pdh", "sleeve": "S1"}},
            "horsey-p3-20261229-QQQ-sell-1": {"client_order_id": "horsey-p3-20261229-QQQ-sell-1", "symbol": "QQQ",
                "qty": 5, "entry_price": 201.5, "pnl_booked_est": -2.0,
                "position": {"symbol": "QQQ", "qty": 5, "entry_price": 201.5, "entry_date": "2026-12-28", "rule": "pdh", "sleeve": "S4"}},
        }
        st["realized_pnl"] = 3.0
        st["closed_trades_count"] = 2
        orders = {
            "horsey-p3-20261229-IWM-sell-1": _border("horsey-p3-20261229-IWM-sell-1", "IWM", "sell", 10, "filled", 10, 101.25),
            "horsey-p3-20261229-QQQ-sell-1": _border("horsey-p3-20261229-QQQ-sell-1", "QQQ", "sell", 5, "canceled", 0, None),
        }
        P3.reconcile_state_with_broker(st, orders, None)
        # IWM exit: actual pnl = 10 * (101.25 - 100.25) = 10.00 vs booked 5.00 -> +5
        # QQQ exit canceled unfilled: booked -2.00 reversed -> +2; position restored
        self.assertAlmostEqual(st["realized_pnl"], 10.0)
        self.assertIn("QQQ", st["positions"])
        self.assertEqual(st["positions"]["QQQ"]["qty"], 5)
        self.assertNotIn("IWM", st["positions"])
        self.assertEqual(st["closed_trades_count"], 1)
        snap = json.loads(json.dumps(st))
        P3.reconcile_state_with_broker(st, orders, None)
        self.assertEqual(st["realized_pnl"], snap["realized_pnl"])
        self.assertEqual(st["positions"], snap["positions"])
        self.assertEqual(st["closed_trades_count"], snap["closed_trades_count"])

    def test_lookup_failure_raises_and_readonly_wrapper_blocks_orders(self):
        b = ReconcileBroker([], fail=True)
        with self.assertRaises(P3.BrokerLookupError):
            P3.reconcile_from_broker(P3.ReadOnlyPaperBroker(b), _synthetic_state())
        ro = P3.ReadOnlyPaperBroker(ReconcileBroker([]))
        with self.assertRaises(P3.PaperOnlyError):
            ro.submit_market_order("IWM", 1, "buy", "horsey-p3-20261229-IWM-buy-1")
        with self.assertRaises(P3.PaperOnlyError):
            ro.cancel_order("x")

    def test_reconcile_only_cli_writes_state_and_never_orders(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = P3.default_run_dir(root)
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps(_synthetic_state()), encoding="utf-8")
            broker = ReconcileBroker(
                [
                    _border("horsey-p3-20261228-IWM-buy-1", "IWM", "buy", 10, "filled", 10, 100.25),
                    _border("horsey-p3-20261228-QQQ-buy-1", "QQQ", "buy", 5, "filled", 5, 201.5),
                ],
                positions=[{"symbol": "IWM", "asset_class": "us_equity", "qty": "10", "side": "long"},
                           {"symbol": "QQQ", "asset_class": "us_equity", "qty": "5", "side": "long"}],
            )
            orig_load, orig_client = P3.load_alpaca_env, P3.AlpacaPaperClient
            P3.load_alpaca_env = lambda root=None: {"key_id": "x", "secret": "y", "base_url": P3.ALPACA_PAPER_HOST}
            P3.AlpacaPaperClient = lambda *a, **k: broker
            try:
                rc = P3.run_cli(["--reconcile-only", "--root", str(root)])
            finally:
                P3.load_alpaca_env, P3.AlpacaPaperClient = orig_load, orig_client
            self.assertEqual(rc, 0)
            self.assertEqual(broker.writes, [])
            st = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(st["positions"]["IWM"]["entry_price"], 100.25)
            self.assertEqual(st["positions"]["IWM"]["order_status"], "filled")
            self.assertEqual(st["positions"]["QQQ"]["entry_price_est"], 200.00)

    def test_reconcile_runs_before_exit_evaluation_and_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = P3.default_run_dir(root)
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps(_synthetic_state()), encoding="utf-8")
            before = (run_dir / "state.json").read_text()
            seen = {}
            orig_eval = P3.evaluate_p3_session

            def spy_eval(bars, positions):
                seen["positions"] = json.loads(json.dumps(positions))
                return {"session_date": "2026-12-29", "bar_summary": {}, "held_positions": [], "planned_exits": [],
                        "planned_entries": [], "sw60_paused_skips": [], "entry_skips": [], "sw60_table": []}

            broker = ReconcileBroker([
                _border("horsey-p3-20261228-IWM-buy-1", "IWM", "buy", 10, "filled", 10, 100.25),
                _border("horsey-p3-20261228-QQQ-buy-1", "QQQ", "buy", 5, "filled", 5, 201.5),
            ])
            import pandas as pd
            patches = {
                "load_alpaca_env": lambda root=None: {"key_id": "x", "secret": "y", "base_url": P3.ALPACA_PAPER_HOST},
                "AlpacaPaperClient": lambda *a, **k: broker,
                "evaluate_p3_session": spy_eval,
                "check_market_session_guard": lambda **k: {"allowed": True, "status": "ok", "session_open_ct": "08:30",
                                                           "session_close_ct": "15:00", "is_early_close": False, "reason": "t"},
            }
            broker.get_calendar_entries = lambda s, e: [{"date": "2026-12-29"}]
            broker.get_snapshots = lambda syms, feed="iex": {}
            broker.get_daily_bars = lambda sym, start, end, feed="iex": []
            saved = {k: getattr(P3, k) for k in patches}
            orig_prep = P3.prepare_bars_df
            P3.prepare_bars_df = lambda *a, **k: pd.DataFrame()
            for k, v in patches.items():
                setattr(P3, k, v)
            try:
                rc = P3.run_cli(["--dry-run", "--json", "--as-of", "2026-12-29", "--root", str(root)])
            finally:
                for k, v in saved.items():
                    setattr(P3, k, v)
                P3.prepare_bars_df = orig_prep
            self.assertEqual(rc, 0)
            self.assertEqual(seen["positions"]["IWM"]["entry_price"], 100.25)
            self.assertEqual(seen["positions"]["IWM"]["order_status"], "filled")
            self.assertEqual((run_dir / "state.json").read_text(), before, "dry-run must not mutate state")
            self.assertEqual(broker.writes, [])

    def test_reconcile_failure_fails_closed_in_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = P3.default_run_dir(root)
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps(_synthetic_state()), encoding="utf-8")
            before = (run_dir / "state.json").read_text()
            broker = ReconcileBroker([], fail=True)
            broker.get_calendar_entries = lambda s, e: [{"date": "2026-12-29"}]
            broker.get_snapshots = lambda syms, feed="iex": {}
            broker.get_daily_bars = lambda sym, start, end, feed="iex": []
            saved = {k: getattr(P3, k) for k in ("load_alpaca_env", "AlpacaPaperClient", "check_market_session_guard", "prepare_bars_df")}
            import pandas as pd
            P3.load_alpaca_env = lambda root=None: {"key_id": "x", "secret": "y", "base_url": P3.ALPACA_PAPER_HOST}
            P3.AlpacaPaperClient = lambda *a, **k: broker
            P3.check_market_session_guard = lambda **k: {"allowed": True, "status": "ok", "session_open_ct": None,
                                                         "session_close_ct": None, "is_early_close": False, "reason": "t"}
            P3.prepare_bars_df = lambda *a, **k: pd.DataFrame()
            try:
                rc = P3.run_cli(["--dry-run", "--as-of", "2026-12-29", "--root", str(root)])
                rc2 = P3.run_cli(["--reconcile-only", "--root", str(root)])
            finally:
                for k, v in saved.items():
                    setattr(P3, k, v)
            self.assertEqual(rc, 2)
            self.assertEqual(rc2, 2)
            self.assertEqual((run_dir / "state.json").read_text(), before)
            self.assertEqual(broker.writes, [])



class TestExecuteRunRecords(unittest.TestCase):
    """Skipped/blocked/failed --execute runs must leave a record. Synthetic fixtures only."""

    def _root(self, td):
        root = Path(td)
        run_dir = P3.default_run_dir(root)
        run_dir.mkdir(parents=True)
        (run_dir / "state.json").write_text(json.dumps(_synthetic_state()), encoding="utf-8")
        return root, run_dir

    def _records(self, run_dir):
        runs = run_dir / "runs"
        return sorted(p.name for p in runs.iterdir()) if runs.exists() else []

    def test_session_guard_skip_on_execute_writes_record(self):
        with tempfile.TemporaryDirectory() as td:
            root, run_dir = self._root(td)
            broker = ReconcileBroker([])
            broker.get_calendar_entries = lambda s, e: [{"date": "2026-12-30"}]
            broker.get_clock = lambda: {"is_open": False}
            saved = {k: getattr(P3, k) for k in ("load_alpaca_env", "AlpacaPaperClient", "check_market_session_guard")}
            P3.load_alpaca_env = lambda root=None: {"key_id": "x", "secret": "y", "base_url": P3.ALPACA_PAPER_HOST}
            P3.AlpacaPaperClient = lambda *a, **k: broker
            P3.check_market_session_guard = lambda **k: {"allowed": False, "status": "skipped_market_closed",
                "session_open_ct": "08:30", "session_close_ct": "15:00", "is_early_close": False,
                "reason": "synthetic after close"}
            state_before = (run_dir / "state.json").read_text()
            try:
                rc = P3.run_cli(["--execute", "--as-of", "2026-12-30", "--root", str(root)])
                names_exec = self._records(run_dir)
                latest = json.loads((run_dir / "latest.json").read_text())
                rc_dry = P3.run_cli(["--dry-run", "--as-of", "2026-12-30", "--root", str(root)])
                names_after_dry = self._records(run_dir)
            finally:
                for k, v in saved.items():
                    setattr(P3, k, v)
            self.assertEqual(rc, 0)
            self.assertEqual(len(names_exec), 1)
            self.assertIn("SKIPPED_MARKET_CLOSED", names_exec[0])
            self.assertEqual(latest["status"], "SKIPPED_MARKET_CLOSED")
            self.assertEqual(latest["orders_submitted"], 0)
            self.assertEqual(names_after_dry, names_exec, "dry-run skip must not write records")
            self.assertEqual((run_dir / "state.json").read_text(), state_before)
            self.assertEqual(broker.writes, [])

    def test_kill_block_writes_record_and_keeps_state(self):
        with tempfile.TemporaryDirectory() as td:
            root, run_dir = self._root(td)
            kill = root / "pod" / "runner_control" / "KILL"
            kill.parent.mkdir(parents=True, exist_ok=True)
            kill.write_text("{}", encoding="utf-8")
            broker = ReconcileBroker([])
            state = P3.load_state(run_dir)
            before = (run_dir / "state.json").read_text()
            ev = {"session_date": "2026-12-31", "planned_exits": [], "planned_entries": [],
                  "sw60_paused_skips": [], "entry_skips": [], "sw60_table": [], "bar_summary": {}}
            res = P3.execute_p3_session(broker, ev, state, run_dir, root=root, execute=True)
            self.assertEqual(res["mode"], "execute_blocked_kill")
            names = self._records(run_dir)
            self.assertEqual(len(names), 1)
            self.assertIn("SKIPPED_KILL", names[0])
            self.assertEqual(json.loads((run_dir / "latest.json").read_text())["status"], "SKIPPED_KILL")
            self.assertEqual((run_dir / "state.json").read_text(), before)
            self.assertTrue(kill.exists())
            self.assertEqual(broker.writes, [])

    def test_reconcile_failure_on_execute_writes_record(self):
        with tempfile.TemporaryDirectory() as td:
            root, run_dir = self._root(td)
            broker = ReconcileBroker([], fail=True)
            broker.get_calendar_entries = lambda s, e: [{"date": "2026-12-31"}]
            broker.get_clock = lambda: {"is_open": True}
            broker.get_snapshots = lambda syms, feed="iex": {}
            broker.get_daily_bars = lambda sym, start, end, feed="iex": []
            import pandas as pd
            saved = {k: getattr(P3, k) for k in ("load_alpaca_env", "AlpacaPaperClient", "check_market_session_guard", "prepare_bars_df")}
            P3.load_alpaca_env = lambda root=None: {"key_id": "x", "secret": "y", "base_url": P3.ALPACA_PAPER_HOST}
            P3.AlpacaPaperClient = lambda *a, **k: broker
            P3.check_market_session_guard = lambda **k: {"allowed": True, "status": "ok", "session_open_ct": None,
                                                         "session_close_ct": None, "is_early_close": False, "reason": "t"}
            P3.prepare_bars_df = lambda *a, **k: pd.DataFrame()
            before = (run_dir / "state.json").read_text()
            try:
                rc = P3.run_cli(["--execute", "--as-of", "2026-12-31", "--root", str(root)])
            finally:
                for k, v in saved.items():
                    setattr(P3, k, v)
            self.assertEqual(rc, 2)
            names = self._records(run_dir)
            self.assertEqual(len(names), 1)
            self.assertIn("RECONCILE_FAILED", names[0])
            self.assertEqual(json.loads((run_dir / "latest.json").read_text())["status"], "RECONCILE_FAILED")
            self.assertEqual((run_dir / "state.json").read_text(), before)
            self.assertEqual(broker.writes, [])

    def test_unexpected_error_on_execute_writes_error_record(self):
        with tempfile.TemporaryDirectory() as td:
            root, run_dir = self._root(td)
            saved = P3.run_cli
            def boom(argv=None):
                raise RuntimeError("synthetic crash")
            P3.run_cli = boom
            try:
                with self.assertRaises(RuntimeError):
                    P3.main(["--execute", "--as-of", "2026-12-31", "--root", str(root)])
            finally:
                P3.run_cli = saved
            names = self._records(run_dir)
            self.assertEqual(len(names), 1)
            self.assertIn("_ERROR_", names[0])
            self.assertEqual(json.loads((run_dir / "latest.json").read_text())["status"], "ERROR")



if __name__ == "__main__":
    unittest.main(verbosity=2)
