#!/usr/bin/env python3
"""Playwright check: the weekly paper scorecard renders (empty state, then with SYNTHETIC tagged rows),
with no UUID / OCC / snake_case / CLI / path leaks, the Kill Switch control still present and 0 console errors.
All data is synthetic and written to a throwaway temp dir; nothing here is committed or sent anywhere.
Run: python3 scripts/test_dashboard_scorecard_pw.py [path/to/app_unlocked.html]
(use /workspace/pw_venv/bin/python; system Chrome is used when no bundled Chromium exists)
"""
import http.server
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_dashboard_option_cards_pw as O  # noqa: E402  (synthetic site builder; importing runs nothing)
import _paper_mode as pm  # noqa: E402

# the page scaffolding (js/, snapshots, latest.json) is local-only; a git worktree does not have it, so fall back to the main checkout
if not (O.ROOT / "js").exists():
    O.ROOT = Path(os.environ.get("HORSEY_ASSET_ROOT", "/workspace/horsey"))

CT = ZoneInfo("America/Chicago")
NOW = datetime.now(CT)
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
CLI_RE = re.compile(r"(python3?\b|pod_engine|--[a-z]{3,}|\bgit (push|add|commit)\b|\./|\$ )")


def row(setup, regimes, spec, r, pnl, aq=1, fq=None, floor=False, days_ago=0):
    d = NOW.replace(hour=10, minute=0, second=0, microsecond=0)
    if days_ago:
        from datetime import timedelta
        d = d - timedelta(days=days_ago)
    return {"outcome": "win" if r > 0.15 else "loss" if r < -0.15 else "scratch", "realized_r": r, "realized_pnl_dollars": pnl,
            "closed_ct": d.isoformat(), "setup_type": setup, "regime_tags": regimes, "specialist": spec,
            "active_rule_factors": [{"factor": "RVOL half tier", "multiplier": 0.5}], "actual_qty": aq, "qty": aq,
            "factor_sized_qty": aq if fq is None else fq, "paper_floor_applied": floor, "r_multiple": r}


def synthetic_rows():
    mon = NOW.weekday()
    return [
        row("Strong-row PC reclaim", ["short_gamma_backwardation"], "Intraday Tape & Gamma Tactician", 1.5, 90.0),
        row("Strong-row PC reclaim", ["short_gamma_backwardation", "below_200sma"], "Intraday Tape & Gamma Tactician", -1.0, -60.0,
            floor=True, aq=1, fq=0),
        row("ITT-ORB-SHORT-GAMMA", ["positive_gamma_contango"], "Intraday Tape & Gamma Tactician", 0.6, 36.0),
        row("SPY301108C00760000", ["unknown"], "Intraday Tape & Gamma Tactician", 0.0, 0.0),     # OCC-looking label must be hidden
        row("Older setup", ["short_gamma_backwardation"], "PTJ Macro & Regime Strategist", 2.0, 120.0, days_ago=mon + 3),  # not this week
        {"outcome": "scratch", "realized_r": 0.0, "realized_pnl_dollars": 0.0,
         "closed_ct": (NOW.replace(hour=9, minute=0, second=0, microsecond=0)).isoformat()},      # old untagged row
    ]


def serve(tmp):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(tmp), **k)
    handler.log_message = lambda *a: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def launch(p):
    try:
        return p.chromium.launch()
    except Exception:
        return p.chromium.launch(executable_path="/usr/bin/google-chrome")


def visit(p, tmp, errors):
    httpd, port = serve(tmp)
    b = launch(p)
    page = b.new_page(viewport={"width": 1500, "height": 1000})
    page.on("console", lambda m: errors.append("console: " + m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
    page.goto(f"http://127.0.0.1:{port}/index.html#pod", wait_until="networkidle")
    page.wait_for_selector("#podBlot tr[data-ticket='TKT-SYN-CALL']", timeout=20000)
    page.wait_for_function("()=>{const e=document.getElementById('psEmpty'),bd=document.getElementById('psBody');"
                           "return e&&bd&&(e.textContent.length>0||bd.style.display==='block')}", timeout=20000)
    page.wait_for_timeout(800)
    return httpd, b, page


def main() -> int:
    from playwright.sync_api import sync_playwright
    errors, out = [], {}
    with sync_playwright() as p:
        # 1) empty state (no scorecard file at all, then a scorecard with zero tagged rows)
        tmp = Path(tempfile.mkdtemp(prefix="pw_score_"))
        try:
            O.build_site(tmp)
            (tmp / "pod" / "track_record" / "paper_scorecard.json").unlink(missing_ok=True)   # phase 1: no scorecard file at all
            e_missing = []   # a missing optional file is a plain 404 in this plain-HTTP harness (never in the vault); not an error here
            httpd, b, page = visit(p, tmp, e_missing)
            errors.extend(e for e in e_missing if "404" not in e)
            out["empty_missing_file"] = {"text": page.inner_text("#psEmpty"), "body_hidden": not page.is_visible("#psBody"),
                                         "empty_visible": page.is_visible("#psEmpty")}
            httpd.shutdown(); b.close()
            sc0 = pm.build_scorecard([], NOW, False)
            (tmp / "pod" / "track_record" / "paper_scorecard.json").write_text(json.dumps(sc0))
            httpd, b, page = visit(p, tmp, errors)
            out["empty_zero_rows"] = {"text": page.inner_text("#psEmpty"), "body_hidden": not page.is_visible("#psBody"),
                                      "note": page.inner_text("#psNote")}
            httpd.shutdown(); b.close()
            # 2) populated with synthetic tagged rows (LOCAL test state only)
            sc = pm.build_scorecard(synthetic_rows(), NOW, True)
            (tmp / "pod" / "track_record" / "paper_scorecard.json").write_text(json.dumps(sc))
            httpd, b, page = visit(p, tmp, errors)
            wk = {"strip": page.inner_text("#psStrip"), "setup": page.inner_text("#psSetup"), "regime": page.inner_text("#psRegime"),
                  "spec": page.inner_text("#psSpec"), "compare": page.inner_text("#psCompare"),
                  "compare_strip": page.inner_text("#psCompareStrip"), "note": page.inner_text("#psNote")}
            page.click("#psAll"); page.wait_for_timeout(300)
            al = {"strip": page.inner_text("#psStrip"), "setup": page.inner_text("#psSetup"), "spec": page.inner_text("#psSpec"),
                  "compare": page.inner_text("#psCompare")}
            page.click("#psWeek"); page.wait_for_timeout(300)
            back = page.inner_text("#psStrip")
            card = page.inner_text("#paperScoreCard")
            ks = page.evaluate("()=>!!document.getElementById('killSwitchBox')&&document.querySelectorAll('#killSwitchBox button[data-ks]').length")
            body = page.inner_text("body")
            httpd.shutdown(); b.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    e1, e2 = out["empty_missing_file"], out["empty_zero_rows"]
    leak_text = card
    checks = {
        "empty state (no file) in plain words": e1["empty_visible"] and e1["body_hidden"] and "No paper scorecard yet" in e1["text"],
        "empty state (zero tagged rows) in plain words": e2["body_hidden"] and "No tagged paper trades this week yet" in e2["text"],
        "week: strip counts this week's closed trades (5 incl. one untagged)": "Closed trades\n5" in wk["strip"],
        "week: setup groups mapped to human labels": "Strong-row PC reclaim" in wk["setup"] and "Opening-range break, short gamma" in wk["setup"]
                                                      and "Untagged" in wk["setup"] and "Older setup" not in wk["setup"],
        "week: OCC-looking setup shown as Unknown": "Unknown" in wk["setup"] and "SPY301108" not in card,
        "week: regimes humanized": "Short-gamma backwardation" in wk["regime"] and "Below the 200-day average" in wk["regime"],
        "week: specialist table": "Intraday Tape & Gamma Tactician" in wk["spec"],
        "week: half-size comparison says Yes with numbers": wk["compare"].startswith("Yes.") and "1 trade" in wk["compare"],
        "week: compare strip shows both R totals": "R at the size traded" in wk["compare_strip"] and "R at strict half-size" in wk["compare_strip"],
        "all time toggle adds the older setup and specialist": "Older setup" in al["setup"] and "PTJ Macro & Regime Strategist" in al["spec"],
        "toggle back restores the week": back == wk["strip"],
        "no UUID in scorecard": not UUID_RE.search(leak_text),
        "no OCC in page": not O.OCC_RE.search(body),
        "no snake_case in scorecard": not O.SNAKE_RE.search(leak_text),
        "no file paths in scorecard": not O.PATH_RE.search(leak_text),
        "no CLI text in scorecard": not CLI_RE.search(leak_text),
        "kill switch control still present": bool(ks),
        "0 console errors": not errors,
    }
    print(json.dumps({"checks": checks, "week": wk, "all": al, "errors": errors[:6]}, indent=1, ensure_ascii=False))
    ok = all(checks.values())
    print("PLAYWRIGHT", "PASS" if ok else "FAIL", f"{sum(checks.values())}/{len(checks)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
