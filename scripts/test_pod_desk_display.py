#!/usr/bin/env python3
"""Tests for the display-only Pod Desk builder (scripts/pod_desk_display.py).

Runs the builder against a throwaway fixture repo (never the real pod/ or runner files) and checks:
- today's tickets render with plain-words contracts and the CEO status vocabulary
- no raw OCC symbols, UUIDs, order ids, file paths or snake_case in the output
- the builder writes only pod/pod_desk_today.json (nothing outside pod/, runner files untouched)
- the builder imports no order / sizing modules
"""
import hashlib, importlib.util, json, os, re, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
OCC = re.compile(r"\b[A-Z]{1,6}\d{6}[CP]\d{8}\b")
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def snapshot(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def make_fixture(root):
    ex = Path(root) / "pod" / "exec_1211"; ex.mkdir(parents=True)
    tk = Path(root) / "pod" / "intraday_tape_gamma"; tk.mkdir(parents=True)
    led = Path(root) / "pod" / "ledger"; led.mkdir(parents=True)
    (Path(root) / "scripts").mkdir()
    (ex / "state2.json").write_text(json.dumps({
        "entries": 2,
        "positions": [{"tid": "ITGT-0611-2", "sym": "SPY261214C00712000", "u": "SPY", "qty": 1,
                       "entry": 4.2, "entry_time": "2026-12-11T12:30:00-06:00", "stop": 3.5, "fallback": False,
                       "entry_order_ids": ["0f8fad5b-d9cb-469f-a165-70867728950e"],
                       "stop": 1.68, "ustop": 710.0, "stop_policy": "v2", "right": "C"}],
        "closed": [{"tid": "ITGT-0611-1", "sym": "IWM261214P00264000", "u": "IWM", "qty": 3, "entry": 1.8,
                    "entry_time": "2026-12-11T12:10:00-06:00", "exit": 1.5, "exit_time": "2026-12-11T12:40:00-06:00",
                    "exit_reason": "premium_stop", "pnl": -90.0, "fallback": False},
                   {"tid": "FB-SPY-261215-C710", "sym": "SPY261215C00710000", "u": "SPY", "qty": 2, "entry": 2.0,
                    "entry_time": "2026-12-11T13:46:00-06:00", "exit": 2.6, "exit_time": "2026-12-11T14:20:00-06:00",
                    "exit_reason": "premium_target", "pnl": 120.0, "fallback": True, "stop": 1.3, "target_premium": 3.4}],
        "done": ["ITGT-0611-1", "ITGT-0611-2"], "skips": [],
        "tstate": {"ITGT-0611-4": {"dead": True}, "ITGT-0611-5": {}},
    }))
    log = [
        {"ev": "runner3_start", "ts_ct": "2026-12-11T12:02:40-06:00"},
        {"ev": "entered", "tid": "ITGT-0611-1", "sym": "IWM261214P00264000", "qty": 3, "entry": 1.8,
         "entry_time": "2026-12-11T12:10:00-06:00", "ts_ct": "2026-12-11T12:10:05-06:00"},
        {"ev": "exited", "tid": "ITGT-0611-1", "sym": "IWM261214P00264000", "qty": 3, "exit": 1.5,
         "exit_reason": "premium_stop", "exit_time": "2026-12-11T12:40:00-06:00", "ts_ct": "2026-12-11T12:40:01-06:00"},
        {"ev": "entered", "tid": "ITGT-0611-2", "sym": "SPY261214C00712000", "qty": 1, "entry": 4.2,
         "entry_time": "2026-12-11T12:30:00-06:00", "ts_ct": "2026-12-11T12:30:05-06:00"},
        {"tag": "ITGT-0611-1", "sym": "IWM261214P00264000", "qty": 3, "limit": 1.49, "ev": "exit_submitted",
         "ts_ct": "2026-12-11T12:39:50-06:00"},
        {"positions": [{"tid": "ITGT-0611-2", "sym": "SPY261214C00712000", "qty": 1, "entry": 4.2,
                        "old_stop": 3.5, "new_catastrophe_stop": 1.68, "ustop": 710.0, "right": "C"}],
         "ev": "open_positions_migrated_v2", "ts_ct": "2026-12-11T13:10:42-06:00"},
        {"catastrophe_premium_stop": "-60% of entry premium, mid (intrabar ok)", "ev": "stop_policy_v2",
         "ts_ct": "2026-12-11T13:10:42-06:00"},
        {"stop_policy": "v2", "ev": "runner4_start", "ts_ct": "2026-12-11T13:10:42-06:00"},
        {"ev": "some_future_runner_event", "ts_ct": "2026-12-11T13:11:00-06:00"},
    ]
    (ex / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in log))
    (tk / "2026-12-11_paper_tickets.json").write_text(json.dumps({"tickets": [
        {"ticket_id": "ITGT-0611-1", "symbol": "IWM", "contract": "IWM 264P exp 2026-12-14 (put)", "contracts": 3,
         "instrument_id": "43fd7e35-21a0-4f9d-9c8e-6aea113cc323",
         "underlying_trigger": "IWM 5-min bar CLOSES below 264.00", "invalidation": "Underlying reclaims 264.75",
         "entry_limit_premium": 1.8, "premium_stop": 1.48, "underlying_stop": 264.75, "target_underlying": 262.0,
         "target_premium_est": 2.8, "worst_case_loss_usd": 540.0, "notes": "Max chase 1.85."},
        {"ticket_id": "ITGT-0611-2", "symbol": "SPY", "contract": "SPY 712C exp 2026-12-14 (call)", "contracts": 1,
         "underlying_trigger": "SPY 5-min bar CLOSES above 711.45", "invalidation": "SPY 5-min close back below 710.00",
         "entry_limit_premium": 4.15, "premium_stop": 3.45, "underlying_stop": 710.0, "target_underlying": 719.08,
         "target_premium_est": 8.3, "worst_case_loss_usd": 415.0, "notes": "Max chase 4.30."},
        {"ticket_id": "ITGT-0611-3", "symbol": "SPY", "contract": "SPY 706P exp 2026-12-14 (put)", "contracts": 1,
         "underlying_trigger": "SPY 5-min bar CLOSES below 706.75", "invalidation": "SPY 5-min close back above 708.25",
         "entry_limit_premium": 4.3, "premium_stop": 3.64, "underlying_stop": 708.25, "target_underlying": 700.0,
         "target_premium_est": 7.8, "worst_case_loss_usd": 430.0, "notes": "Max chase 4.45."},
    ]}))
    (tk / "2026-12-11_paper_tickets_4_5.json").write_text(json.dumps({"tickets": [
        {"ticket_id": "ITGT-0611-4", "symbol": "IWM", "contract": "IWM 265C exp 2026-12-14 (call)", "contracts": 2,
         "underlying_trigger": "IWM trades down into 264.70-264.90, then a 5-min bar CLOSES back above 264.90",
         "invalidation": "IWM 5-min close below 264.40", "entry_limit_premium": 1.75, "premium_stop": 1.41,
         "underlying_stop": 264.4, "target_underlying": 266.0, "target_premium_est": 2.55, "worst_case_loss_usd": 350.0,
         "notes": "Max chase 1.85."},
        {"ticket_id": "ITGT-0611-5", "symbol": "SPY", "contract": "SPY 709P exp 2026-12-11 (put)", "contracts": 3,
         "underlying_trigger": "SPY trades into 710.00-710.40 and a 5-min bar then CLOSES back below 709.80",
         "invalidation": "SPY 5-min close above 710.60", "entry_limit_premium": 1.05, "premium_stop": 0.65,
         "underlying_stop": 710.6, "target_underlying": 708.0, "target_premium_est": 1.95, "worst_case_loss_usd": 315.0,
         "notes": "Max chase 1.12."},
    ]}))
    rows = [
        {"ticket_id": "CARD-20261113-1A", "symbol": "SPY", "instrument": "option_put", "option_expiration": "2026-11-13", "strike": 761.0, "right": "put", "quantity": 1},
        {"ticket_id": "CARD-20261113-3A", "symbol": "SPY", "instrument": "option_call", "option_expiration": "2026-11-13", "strike": 755.0, "right": "call", "quantity": 1},
    ]
    (led / "paper_blotter.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def load_builder(root):
    os.environ["HORSEY_ROOT"] = str(root)
    spec = importlib.util.spec_from_file_location("pod_desk_display_fixture", str(HERE / "pod_desk_display.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


class PodDeskDisplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_fixture(self.root)
        self.before = snapshot(self.root)
        self.mod = load_builder(self.root)
        self.out = self.mod.build()

    def tearDown(self):
        os.environ.pop("HORSEY_ROOT", None)
        self.tmp.cleanup()

    def rows(self):
        return {t["ticket"]: t for t in self.out["tickets"]}

    def test_all_tickets_and_fallback_present(self):
        r = self.rows()
        for i in range(1, 6):
            self.assertIn(f"ITGT-0611-{i}", r)
        self.assertIn("Afternoon fallback", r)

    def test_status_vocabulary(self):
        r = self.rows()
        self.assertTrue(r["ITGT-0611-1"]["status"].startswith("Exited (-"));
        self.assertEqual(r["ITGT-0611-2"]["status"], "Triggered / Filled")
        self.assertEqual(r["ITGT-0611-3"]["status"], "Armed")
        self.assertEqual(r["ITGT-0611-4"]["status"], "Skipped / Disarmed")
        self.assertTrue(r["Afternoon fallback"]["status"].startswith("Exited (+"))

    def test_spec_fields_present(self):
        for t in self.out["tickets"]:
            for k in ("contract", "trigger", "disarm", "entry_chase", "stop_target", "worst_case", "status"):
                self.assertIn(k, t, f"{t.get('ticket')} missing {k}")
        self.assertEqual(self.rows()["ITGT-0611-1"]["contract"], "IWM Dec 14 $264 Put")
        self.assertIn("max chase $1.85", self.rows()["ITGT-0611-1"]["entry_chase"])

    def test_no_leaks_in_output(self):
        blob = json.dumps(self.out, ensure_ascii=False)
        self.assertEqual(OCC.findall(blob), [])
        self.assertEqual(UUID.findall(blob), [])
        self.assertNotIn("order_id", blob)
        self.assertNotIn("/workspace", blob)
        self.assertNotIn("exec_1211", blob)
        for t in self.out["tickets"]:
            for v in t.values():
                if isinstance(v, str):
                    self.assertNotRegex(v, r"\b[a-z]+_[a-z0-9_]+\b")

    def test_expired_nov13(self):
        xs = self.out["expired"]
        self.assertTrue(xs and all(x["status"] == "Expired" for x in xs))
        self.assertIn("SPY Nov 13 $761 Put", [x["contract"] for x in xs])

    def test_writes_only_inside_pod(self):
        after = snapshot(self.root)
        changed = {k for k in set(self.before) | set(after) if self.before.get(k) != after.get(k)}
        self.assertTrue(changed, "builder should write its output")
        self.assertTrue(all(k.startswith("pod/") for k in changed), changed)
        self.assertEqual(changed, {"pod/pod_desk_today.json"})
        for k in self.before:
            if k.startswith("pod/exec_1211/"):
                self.assertEqual(self.before[k], after[k], f"runner file modified: {k}")

    def test_no_order_or_sizing_imports(self):
        src = (HERE / "pod_desk_display.py").read_text()
        for bad in ("_alpaca_rth", "pod_engine", "_pod_governance", "_paper_mode", "runner", "subprocess", "requests", "urllib"):
            self.assertNotIn("import " + bad, src)
            self.assertNotIn("from " + bad, src)

    def test_runner4_and_stop_policy_labels(self):
        labels = [a["event"] for a in self.out["activity"]]
        self.assertIn("Paper runner restarted (stop policy v2)", labels)
        self.assertIn("Exit order submitted", labels)
        self.assertIn("Stop policy updated (5-minute close stop + catastrophe stop)", labels)
        self.assertIn("Open positions moved to new stop policy", labels)
        for raw in ("runner4_start", "exit_submitted", "stop_policy_v2", "open_positions_migrated_v2",
                    "Runner4 Start", "Exit Submitted", "Stop Policy V2", "Open Positions Migrated V2",
                    "some_future_runner_event", "Some Future Runner Event"):
            self.assertNotIn(raw, labels)
        exit_rows = [a for a in self.out["activity"] if a["event"] == "Exit order submitted"]
        self.assertTrue(exit_rows and "ITGT-0611-1" in exit_rows[0]["detail"])
        self.assertFalse(self.out["runner"]["finished"])

    def test_generic_runner_done_detection(self):
        logp = self.root / "pod" / "exec_1211" / "log.jsonl"
        with open(logp, "a") as f:
            f.write(json.dumps({"ev": "runner4_done", "ts_ct": "2026-12-11T14:56:00-06:00"}) + "\n")
        out = self.mod.build()
        self.assertTrue(out["runner"]["finished"])
        self.assertEqual(out["activity"][-1]["event"], "Paper runner finished")
        with open(logp, "a") as f:
            f.write(json.dumps({"ev": "runner7_start", "ts_ct": "2026-12-11T14:57:00-06:00"}) + "\n")
        out = self.mod.build()
        self.assertFalse(out["runner"]["finished"])
        self.assertEqual(out["activity"][-1]["event"], "Paper runner started")

    def test_open_position_shows_current_v2_stop(self):
        pos = self.out["open_positions"]
        self.assertEqual(len(pos), 1)
        self.assertIn("5-minute close below SPY 710.0", pos[0]["stop"])
        self.assertIn("catastrophe stop $1.68", pos[0]["stop"])
        self.assertIn("-60% of entry", pos[0]["stop"])
        self.assertIn("Current stop: 5-minute close below SPY 710.0", self.rows()["ITGT-0611-2"]["stop_target"])



class PaperRunnerSectionTest(unittest.TestCase):
    """Checkpoint snapshot + candidates from the daily paper runner: plain labels only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_fixture(self.root)
        self.mod = load_builder(self.root)
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _Z
        self.now = _dt(2026, 12, 16, 10, 40, tzinfo=_Z("America/Chicago"))

    def tearDown(self):
        os.environ.pop("HORSEY_ROOT", None)
        self.tmp.cleanup()

    def write_run(self):
        rd = self.root / "pod" / "paper_runs" / "2026-12-16"
        rd.mkdir(parents=True)
        (rd / "state.json").write_text(json.dumps({"checkpoints_done": ["09:00", "10:30"]}))
        snap = {"label": "checkpoint 10:30", "ct": "2026-12-16T10:30:05-06:00",
                "regime": {"gamma": {"sign": "negative", "date": "2026-12-15"}, "vol_term": {"vix": 17.1, "vix3m": 19.2, "state": "contango"}},
                "symbols": {"SPY": {"price": 700.1, "composite": 0.95, "grade": "LEAN", "trend_confirmed": True,
                                    "expected_move": {"em": 6.2}, "em_bounds": {"lower": 694.0, "upper": 706.4},
                                    "walls": {"call_wall": 705, "put_wall": 695}, "unavailable": ["nyse_tick", "cum_delta"]}},
                "kill_flag": True}
        cands = {"label": "event: SPY composite crossed +0.89", "ct": "2026-12-16T10:35:05-06:00", "candidates": [
            {"cid": "OPENING-RANGE-BREAK-SPY-LONG-1216-1", "label": "Opening-range break with trend", "symbol": "SPY", "direction": "long",
             "status": "armed", "plan": "SPY Dec 17 $700/$705 Call debit spread", "trigger": {"op": ">", "level": 701.2}, "reasons": [], "flags": []},
            {"cid": "VWAP-2SD-CONTINUATION-SPY-LONG-1216-1", "label": "VWAP 2-sigma continuation", "symbol": "SPY", "direction": "long",
             "status": "refused", "plan": "", "trigger": {"op": ">", "level": 703.0},
             "reasons": ["Already have a bullish SPY trade open (OPENING-RANGE-BREAK-SPY-LONG-1216-1); one expression per view.",
                         "leg SPY261217C00700000 at /workspace/horsey/pod/x.json had premium_stop_gate fail"], "flags": []}]}
        (rd / "snapshot_1030.json").write_text(json.dumps(snap))
        (rd / "candidates_1035_event.json").write_text(json.dumps(cands))

    def test_no_session_yet(self):
        sec = self.mod.paper_runner_section(str(self.root), self.now)
        self.assertTrue(sec["status"].startswith("No runner session yet"))

    def test_snapshot_and_candidates_plain_labels(self):
        self.write_run()
        sec = self.mod.paper_runner_section(str(self.root), self.now)
        self.assertEqual(sec["checkpoints_done"], ["9:00 AM CT checkpoint", "10:30 AM CT checkpoint"])
        self.assertEqual(sec["kill_flag"], "Set: no orders")
        self.assertEqual([c["status"] for c in sec["candidates"]], ["Armed", "Refused"])
        self.assertIn("Opening-range break with trend", sec["candidates"][1]["why"])
        blob = json.dumps(sec, ensure_ascii=False)
        self.assertEqual(OCC.findall(blob), []); self.assertEqual(UUID.findall(blob), [])
        self.assertNotIn("/workspace", blob); self.assertNotIn("pod/", blob)
        self.assertNotIn("OPENING-RANGE-BREAK", blob)
        def vals(o):
            if isinstance(o, dict):
                for v in o.values():
                    yield from vals(v)
            elif isinstance(o, list):
                for v in o:
                    yield from vals(v)
            elif isinstance(o, str):
                yield o
        for v in vals(sec):                                   # visible values only (keys are not shown)
            self.assertNotRegex(v, r"\b[a-z]+_[a-z0-9_]+\b")
        self.assertIn("NYSE TICK", sec["symbols"][0]["missing_inputs"])

    def test_build_includes_section(self):
        self.write_run()
        out = self.mod.build()
        self.assertIn("paper_runner", out)

if __name__ == "__main__":
    unittest.main(verbosity=2)
