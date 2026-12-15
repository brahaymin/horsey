#!/usr/bin/env python3
"""Post-deploy live unlock check for the Horsey encrypted dashboard.

Run after every push that changes vault/** or index.html:
  PYTHONPATH=/workspace/spy_gamma_venv/lib/python3.13/site-packages \
    /workspace/pw_venv/bin/python scripts/vault_live_unlock_check.py [--no-wait] [--sha SHA]

1. Waits for the GitHub Pages deployment of the pushed commit (HEAD by default) to finish.
2. Waits until the live vault files match the local checkout (CDN cache can lag).
3. Opens https://brahaymin.github.io/horsey/ in Playwright (system Chrome), unlocks with the
   vault password read from HORSEY_VAULT_PASSWORD or .env.vault (never printed), and asserts
   the unlocked app rendered and the browser logged 0 console errors / page errors.

Local only: it needs the vault password, which is never put in the public repo, CI or logs.
Exit code 0 = PASS, 1 = FAIL (details printed as JSON, no secrets).
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SITE = "https://brahaymin.github.io/horsey/"
REPO = "brahaymin/horsey"
CHROME = "/usr/bin/google-chrome" if os.path.exists("/usr/bin/google-chrome") else "/opt/google/chrome/chrome"


def sh(*a):
    return subprocess.run(a, cwd=ROOT, capture_output=True, text=True)


def fetch(path):
    req = urllib.request.Request(SITE + path + ("&" if "?" in path else "?") + "cb=%d" % time.time(),
                                 headers={"Cache-Control": "no-cache"})
    return urllib.request.urlopen(req, timeout=30).read()


def wait_pages(sha, timeout):
    """Wait until the pages-build-deployment run for sha completes. Returns (run_id, conclusion)."""
    t0 = time.time()
    last = (None, "not found")
    while time.time() - t0 < timeout:
        r = sh("gh", "run", "list", "--repo", REPO, "--commit", sha, "--json", "databaseId,status,conclusion,workflowName")
        try:
            runs = [x for x in json.loads(r.stdout or "[]") if x.get("workflowName") == "pages-build-deployment"]
        except Exception:
            runs = []
        if runs:
            run = runs[0]
            last = (run["databaseId"], run["status"] + "/" + (run.get("conclusion") or ""))
            if run["status"] == "completed":
                return run["databaseId"], run.get("conclusion")
        time.sleep(15)
    return last


def wait_live_files(timeout):
    want = {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
            ("index.html", "vault/manifest.json", "vault/app.enc.json", "vault/state.enc.json")}
    t0 = time.time()
    while True:
        try:
            diff = [p for p, h in want.items() if hashlib.sha256(fetch(p)).hexdigest() != h]
        except Exception as e:
            diff = [f"fetch error: {e}"]
        if not diff or time.time() - t0 > timeout:
            return diff
        time.sleep(15)


def unlock_check():
    import vault_crypto
    from playwright.sync_api import sync_playwright
    pw = vault_crypto.load_password()
    if not pw:
        return {"unlocked": False, "error": "vault password not configured"}
    res = {"unlocked": False, "app_rendered": False, "console_errors": []}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME)
        pg = b.new_page()
        errs = res["console_errors"]
        pg.on("console", lambda m: errs.append((m.text + " @ " + str((m.location or {}).get("url", "")).split("?")[0])[:200]) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errs.append(("pageerror: " + str(e))[:200]))
        pg.goto(SITE + "index.html?cb=%d" % int(time.time()), wait_until="networkidle")
        pg.fill("#vaultPass", pw)
        pg.press("#vaultPass", "Enter")
        try:
            pg.wait_for_function("()=>!document.getElementById('vaultPass') || !document.getElementById('vaultPass').offsetParent", timeout=90000)
        except Exception:
            pass
        pg.wait_for_timeout(8000)
        res["unlocked"] = not pg.locator("#vaultPass").is_visible()
        res["app_rendered"] = pg.locator("#brPills").count() > 0 and len(pg.inner_text("body")) > 500
        if not res["unlocked"]:
            res["gate_message"] = pg.inner_text("body")[:300].replace("\n", " | ")
        # Briefings tab reachable (where published memos show)
        try:
            pg.evaluate("()=>{try{showTab('briefings')}catch(e){}}")
            pg.wait_for_timeout(1500)
            res["briefings_reachable"] = pg.locator("#brPills").count() > 0
        except Exception as e:
            res["briefings_reachable"] = False
        b.close()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sha", default=None, help="commit to wait for (default: HEAD)")
    ap.add_argument("--no-wait", action="store_true", help="skip waiting for the Pages run")
    ap.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args()
    out = {"sha": a.sha or sh("git", "rev-parse", "HEAD").stdout.strip()}
    ok = True
    if not a.no_wait:
        run_id, concl = wait_pages(out["sha"], a.timeout)
        out["pages_run"], out["pages_status"] = run_id, concl
        if concl != "success":
            ok = False
    stale = wait_live_files(a.timeout if not a.no_wait else 120)
    out["live_files_match_local"] = not stale
    if stale:
        out["stale_live_files"] = stale
        ok = False
    res = unlock_check()
    out.update(res)
    ok = ok and res.get("unlocked") and res.get("app_rendered") and not res.get("console_errors")
    out["ok"] = bool(ok)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    print("LIVE UNLOCK", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
