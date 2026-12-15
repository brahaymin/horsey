#!/usr/bin/env python3
"""Playwright check: the sit-out score panel on the paper scorecard (daily P&L vs $0 for staying flat, running totals,
A-grade / quota split) renders from SYNTHETIC rows only, in plain English, with no UUID / OCC / snake_case / CLI / path
leaks, week and all-time views, a hidden panel when there are no closed trades, and 0 console errors.
Run: /workspace/pw_venv/bin/python scripts/test_dashboard_sitout_pw.py
"""
import json
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_dashboard_scorecard_pw as S  # noqa: E402  (importing runs nothing)

O, pm, NOW = S.O, S.pm, S.NOW


def rows():
    mon = NOW.weekday()
    def r(setup, pnl, tag, days_ago=0, hh=10, comp=None):
        x = S.row(setup, ["short_gamma_backwardation"], "Daily paper runner", 1.0 if pnl > 0 else -1.0, pnl, days_ago=days_ago)
        x["closed_ct"] = (NOW.replace(hour=hh, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)).isoformat()
        if tag:
            x.update(entry_tag=tag, entry_composite=comp, entry_gate_margin=round((comp or 0) - 0.89, 4), entry_trend_confirmed=tag == "a_grade")
        return x
    return [r("Opening-range break", 90.0, "a_grade", hh=9, comp=1.1), r("VWAP first touch", 36.0, "a_grade", hh=10, comp=0.95),
            r("Tactician ticket", -60.0, "quota", hh=11, comp=0.4),
            r("Older setup", -262.0, None, days_ago=mon + 3)]


def main() -> int:
    from playwright.sync_api import sync_playwright
    errors, out = [], {}
    with sync_playwright() as p:
        tmp = Path(tempfile.mkdtemp(prefix="pw_sitout_"))
        try:
            O.build_site(tmp)
            sc_path = tmp / "pod" / "track_record" / "paper_scorecard.json"
            sc_path.write_text(json.dumps(pm.build_scorecard([], S.NOW, False)))          # 1) no closed trades: panel hidden
            httpd, b, page = S.visit(p, tmp, errors)
            out["empty_visible"] = page.is_visible("#psSit")
            httpd.shutdown(); b.close()
            sc_path.write_text(json.dumps(pm.build_scorecard(rows(), S.NOW, True)))          # 2) populated
            httpd, b, page = S.visit(p, tmp, errors)
            out["wk_visible"] = page.is_visible("#psSit")
            out["wk"] = {k: page.inner_text("#" + k) for k in ("psSitStrip", "psSitLine", "psSitDays", "psSitTags", "psSitRule")}
            page.click("#psAll"); page.wait_for_timeout(300)
            out["all"] = {k: page.inner_text("#" + k) for k in ("psSitStrip", "psSitLine", "psSitDays", "psSitTags")}
            page.click("#psWeek"); page.wait_for_timeout(300)
            out["back"] = page.inner_text("#psSitStrip")
            panel = page.inner_text("#psSit")
            ks = page.evaluate("()=>!!document.getElementById('killSwitchBox')")
            body = page.inner_text("body")
            httpd.shutdown(); b.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    wk, al = out["wk"], out["all"]
    checks = {
        "no closed trades: the panel stays hidden": out["empty_visible"] is False,
        "week: the panel shows": out["wk_visible"] is True,
        "week: strip has paper P&L, $0 sitting out and the difference": "Paper P&L\n$66" in wk["psSitStrip"] and "Sitting out\n$0" in wk["psSitStrip"] and "Difference\n+$66" in wk["psSitStrip"],
        "week: plain sentence says ahead of sitting out": "3 paper trades over 1 day made $66 against $0 for staying flat, so trading is $66 ahead sitting out" in wk["psSitLine"],
        "week: day row shows result and running totals": "Ahead of sitting out" in wk["psSitDays"] and "Inside the 2–4 target" in wk["psSitDays"],
        "week: quality table splits A-grade and quota": "A-grade trigger\t2\t2\t$126" in wk["psSitTags"].replace("\n", "\t") or ("A-grade trigger" in wk["psSitTags"] and "$126" in wk["psSitTags"]),
        "week: quota row present with its loss": "Taken to meet the quota" in wk["psSitTags"] and "−$60" in wk["psSitTags"],
        "week: rule explained in words": "at least 0.89" in wk["psSitRule"] and "trend was confirmed" in wk["psSitRule"],
        "all time: earlier losing day is behind and cumulative is behind": "Behind sitting out" in al["psSitDays"] and "−$196" in al["psSitStrip"] and "behind sitting out" in al["psSitLine"],
        "all time: older trade shown as not graded": "Not graded (older record)" in al["psSitTags"],
        "toggle back restores the week": out["back"] == wk["psSitStrip"],
        "no UUID in the panel": not S.UUID_RE.search(panel),
        "no OCC in the page": not O.OCC_RE.search(body),
        "no snake_case in the panel": not O.SNAKE_RE.search(panel),
        "no file paths in the panel": not O.PATH_RE.search(panel),
        "no CLI text in the panel": not S.CLI_RE.search(panel),
        "no raw tag keys in the panel": not any(k in panel for k in ("a_grade", "ungraded", "entry_tag", "vs_flat")),
        "kill switch control still present": bool(ks),
        "0 console errors": not errors,
    }
    print(json.dumps({"checks": checks, "week": wk, "all": al, "errors": errors[:6]}, indent=1, ensure_ascii=False))
    ok = all(checks.values())
    print("PLAYWRIGHT", "PASS" if ok else "FAIL", f"{sum(checks.values())}/{len(checks)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
