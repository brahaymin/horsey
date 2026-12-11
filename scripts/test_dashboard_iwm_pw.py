#!/usr/bin/env python3
"""Playwright: the IWM gamma & walls card renders on the Gamma tab AFTER vault unlock, with plain labels and
no snake_case, path, UUID, OCC or CLI leaks in its visible text, and 0 console errors.

Local mode (default): builds a throwaway encrypted site in a temp dir from a SYNTHETIC IWM doc, synthetic feeds and
synthetic fixed-time walls, with a throwaway password. The live repo, its vault and its password are never touched.
Live mode: --live https://brahaymin.github.io/horsey/  (password read via vault_crypto.load_password, never printed).
Run: /workspace/pw_venv/bin/python scripts/test_dashboard_iwm_pw.py [--live URL]
"""
import http.server, json, os, re, shutil, socket, subprocess, sys, tempfile, threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
VENV_PY = "/workspace/spy_gamma_venv/bin/python"
SNAKE_RE = re.compile(r"\b[a-z]+_[a-z0-9_]+\b")
PATH_RE = re.compile(r"(/workspace|/home/|/tmp/|\bpod/|\bhistory/|\.jsonl?\b|\.png\b|\.csv\b|\.gz\b)")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
OCC_RE = re.compile(r"\b[A-Z]{1,6}\d{6}[CP]\d{8}\b")
CLI_RE = re.compile(r"(python3?\s|--[a-z]{3,}|\bgit\s|scripts/)")
RAW_KEY_RE = re.compile(r"\b(next_session|upcoming_45d|monthly_opex|second_expiry|upcoming_all|EXIT_SKIPPED|RECON_MISMATCH|RUNNER_KILLED)\b")
PW = "synthetic-test-only-pass"


def scope(cw, pw_, zg, net, exps):
    return {"contracts": 40, "expirations": exps, "call_wall": cw, "put_wall": pw_, "zero_gamma": zg,
            "call_wall_em": 0.5, "put_wall_em": -0.9, "zero_gamma_em": 0.2 if zg else None,
            "totals": {"net_gex": net, "call_gex": 1e8, "put_gex": -2e8, "put_call_oi_ratio": 1.7, "call_gamma_share": 0.4}}


def synth_doc():
    prof = [{"strike": 250 + i, "call_oi": 100 * i, "put_oi": 50 * i, "call_gex": 1e6 * i, "put_gex": -2e6 * i, "net_gex": -1e6 * i + 2e7} for i in range(30)]
    return {"ticker": "IWM", "timestamp_ct": "2026-12-11T15:24:43-0600", "chain_timestamp_ct": "2026-12-11T15:24:36-0600", "run_tag": "post-close",
            "spot": 263.64, "underlying_quote": {"price_change_percent": -0.31},
            "price": {"sma": {"200": {"value": 240.0, "distance_pct": 9.8}}},
            "expected_move": {"em_1sigma": 3.9, "em_pct": 1.48},
            "scopes": {"next_session": scope(266, 262, 265.2, -4e7, ["2026-12-14"]), "second_expiry": scope(265, 260, None, -3e7, ["2026-12-15"]),
                       "upcoming_45d": scope(265, 260, 271.4, -3.6e9, ["2026-12-14", "2026-12-15", "2026-12-18"]),
                       "monthly_opex": scope(265, 260, None, -2.6e9, ["2026-12-18"]), "upcoming_all": None},
            "profile_45d": prof, "profile_next": prof[10:20], "rvol": {"tod_rvol": 1.18, "sessions": 20},
            "breadth_proxy": {"label": "SPY / IWM direction since the open", "value": "Split", "spy_since_open_pct": 0.36, "iwm_since_open_pct": -0.22},
            "tags": ["Call-heavy monthly expiry (call share of expiring gamma at least 75%)"],
            "feeds": {"rvx": {"last": 23.91, "change_pct": -8.1}, "russell_cash": {"last": 2646.2, "change_pct": -0.26},
                      "hyg": {"last": 76.07, "change_pct": 0.24, "vs_iwm_pp": {"5": 4.2}}, "kre": {"last": 62.56, "change_pct": -1.93, "vs_iwm_pp": {"5": -1.8}},
                      "rty_futures": {"last": 2650.0, "change_pct": -0.19, "session_low": 2631.4, "session_high": 2676.3},
                      "us2y": {"date": "2026-12-09", "value_pct": 4.78, "change_1d_bp": -5.0},
                      "hy_oas": {"date": "2026-12-10", "value_pct": 3.76, "change_1d_bp": 11.0}, "kre_minus_spy_pct": -2.15,
                      "zt_futures": {"last": 101.926, "change_pct": -0.08}},
            "skew": {"d30": {"expiry": "2027-01-08", "atm_iv": 0.209, "put25_minus_atm": 0.035}}}


def synth_fixed():
    rows = []
    for slot in ("13:30", "14:00", "post-close"):
        for t, sp in (("SPY", 706.3), ("IWM", 263.6)):
            rows.append({"ticker": t, "slot_ct": slot, "spot": sp, "em_1sigma": 3.9 if t == "IWM" else 10.3,
                         "walls": {"next_session": {"call_wall": sp + 3, "put_wall": sp - 4}, "upcoming_45d": {"call_wall": sp + 5, "put_wall": sp - 6}}})
    return rows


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
               "market_data/gamma/IWM/latest.json": synth_doc()}
    for rel, obj in minimal.items():
        (pod / rel).write_text(json.dumps(obj))
    (pod / "ledger" / "paper_blotter.jsonl").write_text("")
    (pod / "market_data" / "walls_fixed" / "2026-12-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in synth_fixed()))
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


def check(page, url, pw, synthetic):
    errors = []
    page.on("console", lambda m: errors.append("console: " + m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
    page.goto(url, wait_until="networkidle")
    page.fill("#vaultPass", pw); page.press("#vaultPass", "Enter")
    page.wait_for_selector("#iwmCard", state="attached", timeout=60000)
    page.evaluate("()=>{location.hash='gamma'}")
    page.wait_for_function("document.querySelector('#iwmTbl') && document.querySelector('#iwmTbl').innerText.indexOf('Loading')<0", timeout=60000)
    page.wait_for_timeout(1500)
    card = page.inner_text("#iwmCard")
    rows = page.eval_on_selector_all("#iwmTbl tr", "rs=>rs.length") - 1
    feeds = page.inner_text("#iwmFeeds")
    checks = {
        "IWM scope table has 5 rows": rows == 5,
        "scope labels plain": all(x in card for x in ("Next expiry", "Following expiry", "Upcoming ≤45 days", "Monthly expiry", "All expiries")),
        "walls shown": all(x in card.upper() for x in ("CALL WALL", "PUT WALL", "MODEL ZERO-GAMMA")),
        "feeds shown": all(x in feeds for x in ("RVX", "Russell 2000 futures", "HYG", "KRE", "2-year Treasury yield", "High-yield credit spread", "2-year Treasury futures", "Regional banks minus SPY")),
        "levels-only note": "never set the market regime" in card,
        "time in CT": " CT" in page.inner_text("#iwmMeta"),
        "no snake_case": not SNAKE_RE.search(card), "no paths/file names": not PATH_RE.search(card),
        "no UUID": not UUID_RE.search(card), "no OCC": not OCC_RE.search(card), "no CLI": not CLI_RE.search(card),
        "no raw keys": not RAW_KEY_RE.search(card),
        "0 console errors": not errors,
    }
    if synthetic:
        checks["fixed-time rows"] = page.eval_on_selector_all("#iwmFixed tr", "rs=>rs.length") - 1 == 6
        checks["values match fixture"] = "$266" in card and "$262" in card and "±$3.90" in card and "3.5 vol pts" in card
    return checks, {"rows": rows, "errors": errors[:5], "leaks": (SNAKE_RE.findall(card) + PATH_RE.findall(card) + RAW_KEY_RE.findall(card))[:8]}


def main():
    from playwright.sync_api import sync_playwright
    live = sys.argv[sys.argv.index("--live") + 1] if "--live" in sys.argv else None
    tmp = Path(tempfile.mkdtemp(prefix="pw_iwm_"))
    httpd = None
    try:
        if live:
            r = subprocess.run([VENV_PY, "-c", "import sys;sys.path.insert(0,'scripts');import vault_crypto as v;sys.stdout.write(v.load_password() or '')"],
                               cwd=str(ROOT), capture_output=True, text=True)
            pw, url = r.stdout, live
            if not pw:
                raise SystemExit("no vault password configured")
        else:
            site = build_local(tmp)
            s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
            handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(site), **k)
            handler.log_message = lambda *a: None
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            pw, url = PW, f"http://127.0.0.1:{port}/index.html#gamma"
        with sync_playwright() as p:
            b = launch(p); page = b.new_page(viewport={"width": 1500, "height": 1100})
            checks, info = check(page, url, pw, synthetic=not live)
            if "--shot" in sys.argv:
                page.locator("#iwmCard").screenshot(path=sys.argv[sys.argv.index("--shot") + 1])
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
