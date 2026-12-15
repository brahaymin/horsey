#!/usr/bin/env python3
"""Manual paper-order gate (CIO, Dec 15): alpaca-stage-ticket --submit-paper and alpaca-rth-tick --ticket-orders refuse while the
kill flag is set or the daily paper runner is active, unless --ceo-directed (logged). Offline: no network, no broker."""
import fcntl, json, os, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
_TMP = tempfile.mkdtemp(prefix="gate_root_")
os.environ["HORSEY_ROOT"] = _TMP
import _order_gate as OG
import _reduce_only as RO


def fresh_root():
    d = tempfile.mkdtemp(prefix="gate_")
    return Path(d)


def log_rows(root):
    p = root / "pod" / "runner_control" / OG.LOG_NAME
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


class TestGateHelper(unittest.TestCase):
    def setUp(self):
        self.root = fresh_root()
        self.lock = str(self.root / "runner.lock")
        self.kw = {"lock_path": self.lock, "today": "2026-12-16"}

    def run_dir(self):
        d = self.root / "pod" / "paper_runs" / "2026-12-16"; d.mkdir(parents=True, exist_ok=True); return d

    def test_free_to_run_when_no_kill_and_no_runner(self):
        self.assertEqual(OG.blocked_reasons(self.root, **self.kw), [])
        self.assertTrue(OG.enforce("manual order", root=self.root, **self.kw)["allowed"])
        self.assertEqual(log_rows(self.root), [], "nothing logged for an ordinary unblocked use")

    def test_refuses_while_kill_flag_is_set_and_logs_the_refusal(self):
        RO.set_kill("test", "test", root=self.root)
        with self.assertRaises(SystemExit) as cm:
            OG.enforce("manual order", root=self.root, **self.kw)
        self.assertIn("kill flag is set", str(cm.exception)); self.assertIn("Nothing was sent", str(cm.exception))
        self.assertEqual(log_rows(self.root)[-1]["outcome"], "refused")

    def test_refuses_while_runner_lock_is_held(self):
        f = open(self.lock, "a"); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(SystemExit) as cm:
                OG.enforce("manual order", root=self.root, **self.kw)
            self.assertIn("daily paper runner is running", str(cm.exception))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN); f.close()
        self.assertEqual(OG.blocked_reasons(self.root, **self.kw), [], "released lock: free again")

    def test_refuses_while_todays_run_is_live_by_status_and_allows_after_scorecard(self):
        rd = self.run_dir(); (rd / "state.json").write_text("{}")
        with self.assertRaises(SystemExit):
            OG.enforce("manual order", root=self.root, **self.kw)
        (rd / "scorecard.json").write_text("{}")
        self.assertEqual(OG.blocked_reasons(self.root, **self.kw), [])
        os.remove(rd / "scorecard.json")
        old = time.time() - 3600; os.utime(rd / "state.json", (old, old))
        self.assertEqual(OG.blocked_reasons(self.root, **self.kw), [], "stale status is not a live runner")

    def test_ceo_directed_overrides_and_every_use_is_logged(self):
        RO.set_kill("test", "test", root=self.root)
        r = OG.enforce("manual order", ceo_directed=True, detail="ticket T", root=self.root, **self.kw)
        self.assertTrue(r["allowed"]); self.assertTrue(r["override"])
        rows = log_rows(self.root)
        self.assertEqual(rows[-1]["outcome"], "ceo_directed_override"); self.assertIn("the kill flag is set", rows[-1]["blocking"])
        RO.clear_kill(root=self.root)
        OG.enforce("manual order", ceo_directed=True, root=self.root, **self.kw)          # nothing blocking: still logged
        self.assertEqual([x["outcome"] for x in log_rows(self.root)], ["ceo_directed_override", "ceo_directed_allowed"])

    def test_log_has_no_secrets_or_keys(self):
        RO.set_kill("test", "test", root=self.root)
        OG.enforce("manual order", ceo_directed=True, root=self.root, **self.kw)
        txt = (self.root / "pod" / "runner_control" / OG.LOG_NAME).read_text().lower()
        for bad in ("key", "secret", "token"):
            self.assertNotIn(bad, txt)


class TestStageCommand(unittest.TestCase):
    """alpaca_stage_ticket itself: the gate sits right before the POST; dry runs are never gated."""

    @classmethod
    def setUpClass(cls):
        import pod_engine as pe
        cls.pe = pe

    def setUp(self):
        pe = self.pe
        self.root = Path(pe.ROOT)
        self.sent = []
        self._saved = {k: getattr(pe, k) for k in ("alpaca_request", "_blotter_ticket", "build_alpaca_paper_order", "alpaca_status", "wj", "ajl")}
        pe._blotter_ticket = lambda tid: ({"ticket_id": tid}, [{"ticket_id": tid}])
        pe.build_alpaca_paper_order = lambda t, **k: {"host": pe.ALPACA_PAPER_HOST, "order": {"symbol": "SPY", "qty": "1"}}
        pe.alpaca_request = lambda *a, **k: self.sent.append((a, k)) or {"id": "o1", "status": "accepted"}
        pe.alpaca_status = lambda *a, **k: {}
        pe.wj = lambda *a, **k: None
        pe.ajl = lambda *a, **k: None
        self._blot = pe.BLOTTER
        pe.BLOTTER = str(self.root / "blotter_test.jsonl")
        self._gate = pe._order_gate
        self.real_gate = self._gate

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(self.pe, k, v)
        self.pe.BLOTTER = self._blot
        for f in (self.root / "pod" / "runner_control").glob("*"):
            f.unlink()
        (self.root / "blotter_test.jsonl").unlink(missing_ok=True)

    def test_submit_paper_refused_under_kill_sends_nothing(self):
        RO.set_kill("test", "test", root=self.root)
        with self.assertRaises(SystemExit):
            self.pe.alpaca_stage_ticket("T-1", dry_run=False, submit_paper=True)
        self.assertEqual(self.sent, [])

    def test_ceo_directed_submit_goes_through_and_is_logged(self):
        RO.set_kill("test", "test", root=self.root)
        res = self.pe.alpaca_stage_ticket("T-1", dry_run=False, submit_paper=True, ceo_directed=True)
        self.assertEqual(res["mode"], "submitted_paper"); self.assertEqual(len(self.sent), 1)
        self.assertEqual(log_rows(self.root)[-1]["outcome"], "ceo_directed_override")

    def test_dry_run_is_never_gated(self):
        RO.set_kill("test", "test", root=self.root)
        res = self.pe.alpaca_stage_ticket("T-1", dry_run=True, submit_paper=False)
        self.assertEqual(res["mode"], "dry_run"); self.assertEqual(self.sent, [])
        self.assertEqual(log_rows(self.root), [])

    def test_submit_refused_while_runner_lock_held(self):
        f = open(OG.LOCK_PATH, "a")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close(); self.skipTest("a real runner is holding the lock right now")
        try:
            with self.assertRaises(SystemExit):
                self.pe.alpaca_stage_ticket("T-1", dry_run=False, submit_paper=True)
            self.assertEqual(self.sent, [])
        finally:
            fcntl.flock(f, fcntl.LOCK_UN); f.close()

    def test_cli_flags_exist_and_gate_is_wired_in_source(self):
        src = (HERE / "pod_engine.py").read_text()
        self.assertIn('"--ceo-directed"', src)
        self.assertGreaterEqual(src.count("_order_gate("), 3)           # definition + staging + rth-tick --ticket-orders
        stage = src.split("def alpaca_stage_ticket")[1].split("\ndef ")[0]
        self.assertLess(stage.index("_order_gate("), stage.index('alpaca_request("POST"'))

    def test_only_one_manual_order_post_exists_in_pod_engine(self):
        src = (HERE / "pod_engine.py").read_text()
        self.assertEqual(src.count('"/v2/orders", body='), 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
