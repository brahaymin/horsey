#!/usr/bin/env python3
"""One order path (CIO decision, Dec 15): the engine tick (pod_engine.py alpaca-rth-tick -> _alpaca_rth.py) places NO paper
ticket orders unless an explicit switch is on (default OFF); the daily paper runner is the order path.
Synthetic, no network, no secrets, isolated HORSEY_ROOT."""
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
_TMP = tempfile.mkdtemp(prefix="eng_flag_root_")
os.environ["HORSEY_ROOT"] = _TMP
os.environ.pop("HORSEY_ENGINE_TICKET_ORDERS", None)
sys.path.insert(0, str(HERE))
import _engine_flag as EF  # noqa: E402

_spec = importlib.util.spec_from_file_location("_alpaca_rth_flag_test", str(HERE / "_alpaca_rth.py"))
rth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rth)
CT = rth.CT


class PE:
    ALPACA_PAPER_HOST = "https://paper-api.alpaca.markets"
    posts = []

    @staticmethod
    def assert_paper_host(h): assert "paper-api" in h
    @staticmethod
    def alpaca_status(): return {"status": "ok"}
    @staticmethod
    def alpaca_request(method, host, path, **k):
        if method == "POST":
            PE.posts.append(path)
        return {"is_open": True}


class Base(unittest.TestCase):
    def setUp(self):
        os.environ.pop("HORSEY_ENGINE_TICKET_ORDERS", None)
        self.flag_file = EF.flag_file(Path(_TMP))
        if self.flag_file.exists():
            self.flag_file.unlink()

    def tearDown(self):
        os.environ.pop("HORSEY_ENGINE_TICKET_ORDERS", None)
        if self.flag_file.exists():
            self.flag_file.unlink()


class TestFlag(Base):
    def test_default_off(self):
        self.assertFalse(EF.enabled(Path(_TMP))); self.assertEqual(EF.how(Path(_TMP)), "")

    def test_env_values(self):
        for v, want in (("1", True), ("true", True), ("ON", True), ("yes", True), ("0", False), ("", False), ("no", False)):
            os.environ["HORSEY_ENGINE_TICKET_ORDERS"] = v
            self.assertEqual(EF.enabled(Path(_TMP)), want, v)

    def test_switch_file(self):
        self.flag_file.parent.mkdir(parents=True, exist_ok=True); self.flag_file.write_text("on")
        self.assertTrue(EF.enabled(Path(_TMP)))
        self.assertIn("switch file", EF.how(Path(_TMP)))

    def test_pod_engine_cli_flag_defaults_to_off(self):
        src = (HERE / "pod_engine.py").read_text()
        self.assertIn('"--ticket-orders", action="store_true"', src)
        self.assertIn('getattr(a, "ticket_orders", False)', src)


class TestTick(Base):
    def run_tick(self):
        ticket = {"ticket_id": "T1", "symbol": "SPY", "session_target": "2030-01-08", "status": "armed"}
        submits = []
        patches = {
            "_now_ct": lambda: datetime(2030, 1, 8, 9, 6, tzinfo=CT),
            "armed_tickets": lambda: [ticket], "load_events": lambda: {"events": []}, "save_events": lambda d: None,
            "rewrite_blotter_ticket": lambda tid, fn: None, "fetch_alpaca_bars": lambda pe, tf, start: [],
            "manage_open_positions": lambda *a, **k: [], "push_vault_if_changed": lambda pe, c, p: {},
            "already_submitted": lambda pe, t, d: (False, "clear"),
            "submit_ticket": lambda *a, **k: submits.append(a[1]["ticket_id"]),
        }
        saved = {k: getattr(rth, k) for k in patches}
        for k, v in patches.items():
            setattr(rth, k, v)
        PE.posts = []
        try:
            res = rth.alpaca_rth_tick(PE)
        finally:
            for k, v in saved.items():
                setattr(rth, k, v)
        return res, submits

    def test_default_tick_evaluates_no_ticket_and_places_no_order(self):
        res, submits = self.run_tick()
        self.assertEqual(submits, []); self.assertEqual(PE.posts, [])
        self.assertFalse(res["engine_ticket_orders"])
        self.assertTrue(any("engine_ticket_orders_off" in str(a) for a in res["actions"]))
        self.assertFalse(any("T1" in str(a) for a in res["actions"]))          # the ticket loop never ran

    def test_switch_on_restores_the_legacy_loop(self):
        os.environ["HORSEY_ENGINE_TICKET_ORDERS"] = "1"
        res, _ = self.run_tick()
        self.assertTrue(res["engine_ticket_orders"])
        self.assertTrue(any("T1" in str(a) for a in res["actions"]))
        self.assertFalse(any("engine_ticket_orders_off" in str(a) for a in res["actions"]))

    def test_submit_ticket_is_blocked_when_off_even_if_called_directly(self):
        t = {"ticket_id": "S1", "symbol": "SPY", "direction": "long", "entry": 700.0, "quantity": 1}
        out = rth.submit_ticket(PE, t, "trigger", {}, {"events": []}, force_sim=False)
        self.assertFalse(out["submitted"]); self.assertEqual(out["mode"], "blocked")
        self.assertIn("engine ticket orders are off", out["reason"]); self.assertEqual(PE.posts, [])

    def test_force_sim_never_transmits_either_way(self):
        t = {"ticket_id": "S1", "symbol": "SPY", "direction": "long", "entry": 700.0, "quantity": 1}
        PE.posts = []
        try:
            rth.submit_ticket(PE, t, "trigger", {}, {"events": []}, force_sim=True)
        except Exception:
            pass
        self.assertEqual(PE.posts, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
