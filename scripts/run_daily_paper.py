#!/usr/bin/env python3
"""Start the Horsey daily multi-strategy PAPER runner for today (paper host only, no live orders).

  python3 scripts/run_daily_paper.py              # foreground (blocks until the session ends)
  python3 scripts/run_daily_paper.py --background # detached; output to pod/paper_runs/<date>_runner.out
  python3 scripts/run_daily_paper.py --status     # lock held? kill flag set? today's run folder?

The runner takes its own fcntl lock (/tmp/horsey_daily_paper_runner.lock), so a second start exits at once.
It checks the kill flag every loop and sends nothing while it is set; this wrapper never clears it.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("HORSEY_ROOT") or HERE.parent)
CT = ZoneInfo("America/Chicago")
LOCK = "/tmp/horsey_daily_paper_runner.lock"


def lock_held(path: str = LOCK) -> bool:
    try:
        f = open(path, "a")
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return True
    fcntl.flock(f, fcntl.LOCK_UN)
    f.close()
    return False


def status(root: Path = ROOT, now: datetime | None = None) -> dict:
    sys.path.insert(0, str(HERE))
    import _reduce_only as RO
    now = now or datetime.now(CT)
    run_dir = root / "pod" / "paper_runs" / now.date().isoformat()
    killed = RO.is_killed([run_dir], root=root)
    return {"session": now.date().isoformat(), "runner_running": lock_held(), "kill_flag_set": bool(killed),
            "run_folder_exists": run_dir.exists()}


def command(root: Path = ROOT, no_tickets: bool = False) -> list:
    return [sys.executable, str(HERE / "daily_paper_runner.py"), "run"] + (["--no-tickets"] if no_tickets else [])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--background", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--no-tickets", action="store_true", help="strategy modules only; Tactician tickets stay with the RTH engine")
    a = ap.parse_args(argv)
    if a.status:
        for k, v in status().items():
            print(f"{k}: {v}")
        return 0
    sys.path.insert(0, str(HERE))
    import daily_paper_runner as _D
    msg = _D.engine_order_guard(ROOT)
    if msg:
        print(msg)
        return 3
    if lock_held():
        print("daily paper runner already running: not starting a second one")
        return 0
    env = {**os.environ, "HORSEY_ROOT": str(ROOT)}
    if not a.background:
        return subprocess.call(command(no_tickets=a.no_tickets), cwd=str(ROOT), env=env)
    out = ROOT / "pod" / "paper_runs" / (datetime.now(CT).date().isoformat() + "_runner.out")
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "a") as fh:
        p = subprocess.Popen(command(no_tickets=a.no_tickets), cwd=str(ROOT), env=env, stdout=fh, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    print(f"daily paper runner started in the background (pid {p.pid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
