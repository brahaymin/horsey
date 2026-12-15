#!/usr/bin/env python3
"""Playwright: the Pod Desk "Daily Paper Runner · Checkpoints" block renders AFTER vault unlock with plain labels
(no snake_case, path, UUID, OCC or CLI leaks in its visible text) and 0 console errors.

Local mode only: builds a throwaway encrypted site in a temp dir from a SYNTHETIC runner folder (snapshot,
candidates, replay report) with a throwaway password. The live repo, its vault and its password are never touched.
Run: /workspace/pw_venv/bin/python scripts/test_dashboard_paper_runner_pw.py
"""
import http.server, json, os, re, shutil, socket, subprocess, sys, tempfile, threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("HORSEY_UI_ROOT") or Path(__file__).resolve().parents[1])
HERE = Path(__file__).resolve().parent
VENV_PY = "/workspace/spy_gamma_venv/bin/python"
SNAKE_RE = re.compile(r"\b[a-z]+_[a-z0-9_]+\b")
PATH_RE = re.compile(r"(/workspace|/home/|/tmp/|\bpod/|\bhistory/|\.jsonl?\b|\.png\b|\.csv\b|\.gz\b)")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
OCC_RE = re.compile(r"\b[A-Z]{1,6}\d{6}[CP]\d{8}\b")
CLI_RE = re.compile(r"(python3?\s|--[a-z]{3,}|\bgit\s|scripts/)")
PW = "synthetic-test-only-pass"
CT = ZoneInfo("America/Chicago")


def write_runner(pod: Path):
    day = datetime.now(CT).date().isoformat()
    rd = pod / "paper_runs" / day
    rd.mkdir(parents=True)
    (rd / "state.json").write_text(json.dumps({"checkpoints_done": ["09:00", "10:30"]}))
    snap = {"label": "checkpoint 10:30", "ct": day + "T10:30:05-06:00",
            "regime": {"gamma": {"sign": "negative", "date": day}, "vol_term": {"vix": 17.1, "vix3m": 19.2, "state": "contango"}},
            "symbols": {"SPY": {"price": 700.1, "composite": 0.95, "grade": "LEAN", "trend_confirmed": True, "expected_move": {"em": 6.2},
                                "em_bounds": {"lower": 694.0, "upper": 706.4}, "walls": {"call_wall": 705, "put_wall": 695},
                                "unavailable": ["nyse_tick", "cum_delta"]},
                        "IWM": {"price": 250.2, "composite": -0.2, "grade": "NO_EDGE", "trend_confirmed": False, "expected_move": {"em": 2.1},
                                "em_bounds": {"lower": 248.0, "upper": 252.2}, "walls": {"call_wall": 252, "put_wall": 248},
                                "unavailable": ["breadth_proxy"]}},
            "kill_flag": True}
    cands = {"label": "event: SPY composite crossed +0.89", "ct": day + "T10:35:05-06:00", "candidates": [
        {"cid": "OPENING-RANGE-BREAK-SPY-LONG-1216-1", "label": "Opening-range break with trend", "symbol": "SPY", "direction": "long",
         "status": "armed", "plan": "SPY Dec 17 $700/$705 Call debit spread", "trigger": {"op": ">", "level": 701.2}, "reasons": [], "flags": []},
        {"cid": "ITGT-1216-1", "label": "Tactician ticket", "symbol": "IWM", "direction": "short", "status": "refused", "plan": "",
         "trigger": {"op": "<", "level": 249.0},
         "reasons": ["Single-leg option refused: composite -0.20 is below the 0.89 trend grade.", "leg IWM261217P00249000 premium_stop_gate"],
         "flags": ["negative gamma: fades capped at 1 contract"]}]}
    (rd / "snapshot_1030.json").write_text(json.dumps(snap))
    (rd / "candidates_1035_event.json").write_text(json.dumps(cands))
    rp = pod / "paper_runs" / "replay_2026-12-11"
    rp.mkdir(parents=True)
    (rp / "replay_report.json").write_text(json.dumps({
        "session": "2026-12-11", "pnl": -18.0, "actual": {"strategy_pnl": -262.0, "trades": 5},
        "trades": [{"strategy": "Opening-range break with trend", "contract": "SPY Dec 14 $707/$712 Call debit spread", "qty": 2,
                    "entry_net": 2.32, "entry_ct": "09:40", "exit_net": 2.23, "exit_ct": "14:05", "exit_reason": "no progress in 75 minutes", "pnl": -18.0}],
        "checks": {"no_swaps": True, "no_pre_trigger_entries": True, "window_holds": True, "all_flat_by_1455": True, "itgt_0611_4_disarmed": True}}))


def build_local(tmp: Path):
    src = tmp / "src"; src.mkdir()
    shutil.copy2(ROOT / "app_unlocked.html", src / "app_unlocked.html")
    shutil.copy2(ROOT / "vault_gate.html", src / "vault_gate.html")
    for name in ("js", "snapshots"):
        if (ROOT / name).exists():
            shutil.copytree(ROOT / name, src / name, symlinks=False)
    (src / "history").mkdir()
    for fn in ("timeseries.jsonl", "timeseries.csv"):
        if (ROOT / "history" / fn).exists():
            shutil.copy2(ROOT / "history" / fn, src / "history" / fn)
    shutil.copy2(ROOT / "latest.json", src / "latest.json")
    if (ROOT / "latest.md").exists():
        shutil.copy2(ROOT / "latest.md", src / "latest.md")
    pod = src / "pod"
    for d in ("ledger", "risk", "signals", "reviews", "track_record", "ceo_decisions", "market_data/gamma/IWM", "market_data/walls_fixed"):
        (pod / d).mkdir(parents=True, exist_ok=True)
    minimal = {"roster.json": {"agents": []}, "scorecard.json": {"agents": {}}, "memos_index.json": {"memos": []},
               "ceo_questions.json": {"questions": []}, "ceo_decisions/latest_decisions.json": {},
               "signals/latest_pod_state.json": {"agents": {}, "cio_synthesis": {"summary": "Synthetic"}},
               "risk/limits.json": {"limits": {}, "kill_switch": {"breached": False}}, "risk/portfolio_snapshot.json": {},
               "reviews/reviews_index.json": {"reviews": []}, "track_record/weekly_summary.json": {},
               "paper_execution_events.json": {"events": []},
               "paper_account_state.json": {"status": "connected", "broker": "Simulated Paper Account", "mode": "paper_only",
                                            "equity": 100000, "buying_power": 200000, "cash": 100000, "positions": [], "orders": []}}
    for rel, obj in minimal.items():
        (pod / rel).write_text(json.dumps(obj))
    (pod / "ledger" / "paper_blotter.jsonl").write_text("")
    write_runner(pod)
    env = dict(os.environ, HORSEY_ROOT=str(src), HORSEY_VAULT_PASSWORD=PW)
    r = subprocess.run([VENV_PY, str(HERE / "vault_crypto.py"), "build"], env=env, capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise SystemExit("vault build failed: " + (r.stderr or r.stdout)[-400:])
    site = tmp / "site"; site.mkdir()
    shutil.copy2(src / "vault_gate.html", site / "index.html"); shutil.copytree(src / "vault", site / "vault")
    (site / "favicon.ico").write_bytes(b"")  # the local server has no favicon; avoid a stray 404 console line
    return site



def launch(p):
    try:
        return p.chromium.launch()
    except Exception:
        return p.chromium.launch(executable_path="/usr/bin/google-chrome")


def check(page, url, pw):
    errors = []
    page.on("console", lambda m: errors.append("console: " + m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
    page.goto(url, wait_until="networkidle")
    page.fill("#vaultPass", pw); page.press("#vaultPass", "Enter")
    page.wait_for_selector("#podDeskToday", state="attached", timeout=60000)
    page.evaluate("()=>{location.hash='pod'}")
    page.wait_for_selector("#podRunnerCands", state="attached", timeout=60000)
    page.wait_for_timeout(1000)
    box = page.inner_text("#podDeskToday")
    cand_rows = page.eval_on_selector_all("#podRunnerCands tr", "rs=>rs.length") - 1
    sym_rows = page.eval_on_selector_all("#podRunnerSymbols tr", "rs=>rs.length") - 1
    checks = {
        "runner block shown": "daily paper runner" in box.lower(),
        "2 symbols": sym_rows == 2, "2 candidates": cand_rows == 2,
        "regime plain": "Negative" in box and "17.10 / 19.20 · contango" in box,
        "kill switch shown": "Kill switch: Set: no orders" in box,
        "armed + refused": "Armed" in box and "Refused" in box,
        "replay vs actual": "−$18.00" in box and "−$262.00" in box,
        "checks shown": "No contract swaps" in box,
        "no snake_case": not SNAKE_RE.search(box), "no paths/file names": not PATH_RE.search(box),
        "no UUID": not UUID_RE.search(box), "no OCC": not OCC_RE.search(box), "no CLI": not CLI_RE.search(box),
        "no raw ids": "OPENING-RANGE-BREAK" not in box,
        "0 console errors": not errors,
    }
    return checks, {"errors": errors[:5], "leaks": (SNAKE_RE.findall(box) + PATH_RE.findall(box) + OCC_RE.findall(box))[:8]}


def main():
    from playwright.sync_api import sync_playwright
    tmp = Path(tempfile.mkdtemp(prefix="pw_runner_"))
    httpd = None
    try:
        site = build_local(tmp)
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(site), **k)
        handler.log_message = lambda *a: None
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        with sync_playwright() as p:
            b = launch(p); page = b.new_page(viewport={"width": 1500, "height": 1100})
            checks, info = check(page, f"http://127.0.0.1:{port}/index.html#pod", PW)
            if "--shot" in sys.argv:
                page.locator("#podDeskToday").screenshot(path=sys.argv[sys.argv.index("--shot") + 1])
            b.close()
        print(json.dumps({"checks": checks, "info": info}, indent=1))
        ok = all(checks.values()); print("PLAYWRIGHT", "PASS" if ok else "FAIL", f"{sum(checks.values())}/{len(checks)}")
        return 0 if ok else 1
    finally:
        if httpd:
            httpd.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
