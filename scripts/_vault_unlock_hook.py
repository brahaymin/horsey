#!/usr/bin/env python3
"""Shared post-push live dashboard unlock hook (Dec 16 2026).

Every vault-push path calls schedule_after_push(repo_dir, source) right after a SUCCESSFUL push.
The call is best-effort and returns immediately: it only starts a detached supervisor process
(this file, --supervise) and never raises. The supervisor
  1. waits (bounded) until the pushed commit is on origin/main,
  2. runs scripts/vault_live_unlock_check.py (Playwright venv) under a hard timeout, appending
     its output to /tmp/horsey_live_unlock_check.log (the same log sync_github_archive uses),
  3. on FAIL / timeout / error writes an alert record to pod/runner_control/live_unlock_alert.json
     and appends to pod/runner_control/live_unlock_alerts.jsonl (both gitignored, local only),
     debounced so repeated failures do not spam.
It never reads, prints or logs the vault password or any secret (output is scrubbed before it is
written). It never touches orders, runner control flags or git state.

Manual use (after a manual vault push):  python3 scripts/_vault_unlock_hook.py --after-push
Disable with HORSEY_LIVE_UNLOCK_HOOK=0.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

LOG_PATH = os.environ.get("HORSEY_LIVE_UNLOCK_LOG", "/tmp/horsey_live_unlock_check.log")
LOCK_PATH = os.environ.get("HORSEY_LIVE_UNLOCK_LOCK", "/tmp/horsey_live_unlock_hook.lock")
STATE_PATH = os.environ.get("HORSEY_LIVE_UNLOCK_STATE", "/tmp/horsey_live_unlock_hook_state.json")
PW_PYTHON = "/workspace/pw_venv/bin/python"
CRYPTO_PATH = "/workspace/spy_gamma_venv/lib/python3.13/site-packages"
CHECK_TIMEOUT_SEC = 1500          # checker itself waits up to ~600s for Pages + ~600s for CDN
REMOTE_WAIT_SEC = 180             # wait for the pushed commit to show on origin/main
ALERT_DEBOUNCE_SEC = 1800         # at most one failure alert per 30 min (unless it recovers in between)
START_DEBOUNCE_SEC = 20           # collapse bursts of pushes into one check
PUBLIC_REMOTE_MARK = "brahaymin/horsey"


def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a") as f:
            f.write(f"[{_now_str()}] unlock-hook: {_scrub(msg)}\n")
    except Exception:
        pass


def _secrets(repo_dir) -> list:
    vals = []
    v = os.environ.get("HORSEY_VAULT_PASSWORD")
    if v:
        vals.append(v)
    try:
        p = Path(repo_dir) / ".env.vault"
        if p.exists():
            for line in p.read_text(errors="ignore").splitlines():
                if "=" in line:
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if len(val) >= 4:
                        vals.append(val)
    except Exception:
        pass
    for k in ("HORSEY_CIO_WEBHOOK_KEY", "HORSEY_CIO_WEBHOOK_URL"):
        if os.environ.get(k):
            vals.append(os.environ[k])
    return vals


def _scrub(text: str, repo_dir=None) -> str:
    text = str(text)
    try:
        for s in _secrets(repo_dir or os.environ.get("HORSEY_UNLOCK_HOOK_REPO") or Path(__file__).resolve().parents[1]):
            if s:
                text = text.replace(s, "[redacted]")
    except Exception:
        pass
    return text


def _git(repo_dir, *args, timeout=30):
    return subprocess.run(["git", *args], cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout)


def _is_public_horsey_checkout(repo_dir) -> bool:
    """Only the real horsey checkout (origin = brahaymin/horsey) may trigger a live check.
    Temp repos used by unit tests have local origins and are skipped, so tests never hit the network."""
    try:
        url = (_git(repo_dir, "remote", "get-url", "origin").stdout or "").strip()
        return PUBLIC_REMOTE_MARK in url
    except Exception:
        return False


def schedule_after_push(repo_dir=None, source: str = "unknown") -> dict:
    """Start the detached post-push live unlock check. Never raises, never blocks."""
    try:
        if os.environ.get("HORSEY_LIVE_UNLOCK_HOOK", "1").strip().lower() in ("0", "off", "false", "no"):
            return {"started": False, "reason": "disabled"}
        repo_dir = Path(repo_dir or Path(__file__).resolve().parents[1])
        rec = os.environ.get("HORSEY_UNLOCK_HOOK_TEST_RECORD")
        if rec:
            # Test hook only: record the invocation instead of spawning anything (no processes, no network).
            with open(rec, "a") as f:
                f.write(json.dumps({"repo": str(repo_dir), "source": source}) + "\n")
            if os.environ.get("HORSEY_UNLOCK_HOOK_TEST_RAISE"):
                raise RuntimeError("simulated hook failure")
            return {"started": False, "reason": "test record"}
        if not _is_public_horsey_checkout(repo_dir):
            return {"started": False, "reason": "not the horsey origin"}
        try:
            sha = (_git(repo_dir, "rev-parse", "HEAD").stdout or "").strip()
        except Exception:
            sha = ""
        cmd = [sys.executable, str(Path(__file__).resolve()), "--supervise", "--repo", str(repo_dir),
               "--source", str(source)[:80], "--sha", sha]
        p = subprocess.Popen(cmd, cwd=str(repo_dir), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        return {"started": True, "pid": p.pid}
    except BaseException as e:  # best-effort only: never propagate into the caller
        try:
            _log(f"could not start ({source}): {type(e).__name__}")
        except Exception:
            pass
        return {"started": False, "reason": type(e).__name__}


# ---------------------------------------------------------------------------------------------
# Supervisor (detached)
# ---------------------------------------------------------------------------------------------

def _read_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _write_state(st: dict) -> None:
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"_vault_unlock_hook" in f.read()
    except Exception:
        return False


def _wait_on_remote(repo_dir, sha: str) -> bool:
    if not sha:
        return True
    t0 = time.time()
    while True:
        try:
            _git(repo_dir, "fetch", "-q", "origin", "main", timeout=60)
            r = _git(repo_dir, "merge-base", "--is-ancestor", sha, "origin/main")
            if r.returncode == 0:
                return True
        except Exception:
            pass
        if time.time() - t0 > REMOTE_WAIT_SEC:
            return False
        time.sleep(10)


def _run_check(repo_dir, sha: str, source: str) -> tuple:
    """Run the checker with a hard timeout. Returns (status, rc). status in PASS/FAIL/TIMEOUT/ERROR/SKIPPED."""
    checker = Path(repo_dir) / "scripts" / "vault_live_unlock_check.py"
    py = PW_PYTHON if os.path.exists(PW_PYTHON) else sys.executable
    if not checker.exists():
        _log(f"checker missing ({source})")
        return "SKIPPED", None
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", CRYPTO_PATH)
    cmd = [py, str(checker)] + (["--sha", sha] if sha else [])
    try:
        with open(LOG_PATH, "a") as lf:
            lf.write(f"\n=== live unlock check started {_now_str()} for {sha[:7] or 'HEAD'} (via {source})\n")
            lf.flush()
            p = subprocess.Popen(cmd, cwd=str(repo_dir), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, start_new_session=True, text=True)
            try:
                out, _ = p.communicate(timeout=CHECK_TIMEOUT_SEC)
                rc = p.returncode
                status = "PASS" if rc == 0 else "FAIL"
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except Exception:
                    pass
                out, _ = p.communicate()
                rc, status = None, "TIMEOUT"
            lf.write(_scrub(out or "", repo_dir))
            if status == "TIMEOUT":
                lf.write(f"LIVE UNLOCK TIMEOUT (after {CHECK_TIMEOUT_SEC}s)\n")
        return status, rc
    except Exception as e:
        _log(f"checker error ({source}): {type(e).__name__}")
        return "ERROR", None


def _alert_dir(repo_dir) -> Path:
    return Path(repo_dir) / "pod" / "runner_control"


def _write_alert(repo_dir, rec: dict) -> None:
    d = _alert_dir(repo_dir)
    d.mkdir(parents=True, exist_ok=True)
    txt = _scrub(json.dumps(rec, indent=1, default=str), repo_dir)
    tmp = d / "live_unlock_alert.json.tmp"
    tmp.write_text(txt)
    os.replace(tmp, d / "live_unlock_alert.json")
    with open(d / "live_unlock_alerts.jsonl", "a") as f:
        f.write(_scrub(json.dumps(rec, default=str), repo_dir) + "\n")


def _handle_result(repo_dir, status, sha, source, st) -> str:
    now = time.time()
    if status == "PASS":
        st["last_status"] = "PASS"
        st["failing_since"] = None
        return "pass"
    if status == "SKIPPED":
        return "skipped"
    rec = {"event": "live_unlock_check_failed", "is_ceo_decision": False, "ct": _now_str() + " CT",
           "source": source, "sha": (sha or "")[:12], "result": status,
           "note": "The live dashboard unlock check did not pass after a vault push. See the local unlock check log. "
                   "Alert only: no orders or runner controls were changed."}
    last_alert = st.get("last_alert_epoch") or 0
    if st.get("last_status") not in (None, "PASS") and now - last_alert < ALERT_DEBOUNCE_SEC:
        st["suppressed_alerts"] = int(st.get("suppressed_alerts") or 0) + 1
        st["last_status"] = status
        _log(f"alert suppressed (debounce) result={status} source={source}")
        return "debounced"
    rec["suppressed_since_last_alert"] = int(st.get("suppressed_alerts") or 0)
    try:
        _write_alert(repo_dir, rec)
    except Exception as e:
        _log(f"could not write alert: {type(e).__name__}")
    st["last_alert_epoch"] = now
    st["suppressed_alerts"] = 0
    st["last_status"] = status
    _log(f"ALERT written: live unlock check {status} (source={source}, sha={(sha or '')[:7]})")
    return "alerted"


RERUN_PATH = LOCK_PATH + ".rerun"


def supervise(repo_dir, source: str, sha: str) -> int:
    repo_dir = Path(repo_dir)
    os.environ["HORSEY_UNLOCK_HOOK_REPO"] = str(repo_dir)
    lockf = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # Another supervisor is active: ask it to run once more after its current check.
        try:
            Path(RERUN_PATH).write_text(json.dumps({"sha": sha, "source": source}))
        except Exception:
            pass
        _log(f"check already running; queued one rerun (source={source})")
        return 0
    try:
        while True:
            st = _read_state()
            st["running_pid"] = os.getpid()
            st["last_start_epoch"] = time.time()
            _write_state(st)
            on_remote = _wait_on_remote(repo_dir, sha)
            if not on_remote:
                _log(f"pushed commit {(sha or '')[:7]} not seen on origin/main within {REMOTE_WAIT_SEC}s; checking anyway")
            status, _rc = _run_check(repo_dir, sha, source)
            st = _read_state()
            outcome = _handle_result(repo_dir, status, sha, source, st)
            st["running_pid"] = None
            _write_state(st)
            _log(f"result={status} outcome={outcome} source={source} sha={(sha or '')[:7]}")
            if not os.path.exists(RERUN_PATH):
                break
            try:
                rr = json.loads(Path(RERUN_PATH).read_text() or "{}")
            except Exception:
                rr = {}
            try:
                os.unlink(RERUN_PATH)
            except Exception:
                pass
            source = rr.get("source") or source
            try:
                sha = (_git(repo_dir, "rev-parse", "HEAD").stdout or "").strip() or rr.get("sha") or ""
            except Exception:
                sha = rr.get("sha") or ""
    except BaseException as e:
        _log(f"supervisor error: {type(e).__name__}")
    finally:
        try:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lockf.close()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--supervise", action="store_true")
    ap.add_argument("--after-push", action="store_true", help="schedule the detached check (manual vault pushes)")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--source", default="manual")
    ap.add_argument("--sha", default="")
    a = ap.parse_args(argv)
    if a.supervise:
        return supervise(a.repo, a.source, a.sha)
    if a.after_push:
        print(json.dumps(schedule_after_push(a.repo, a.source)))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
