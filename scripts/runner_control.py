#!/usr/bin/env python3
"""Runner kill flag / manual-close control. Paper only; touches only flag files, never the broker.

  python scripts/runner_control.py kill [--reason TEXT] [--run-dir DIR]   stop ALL new orders (entries and exits)
  python scripts/runner_control.py status                                  show kill + manual flags
  python scripts/runner_control.py clear [--run-dir DIR]                   remove the kill flag
  python scripts/runner_control.py manual TICKET_ID [--reason TEXT]        hand ONE position to a human
  python scripts/runner_control.py release TICKET_ID                       give it back to the runner

A manual close of any paper position MUST start with 'kill'. The runner checks the flag every loop, places nothing,
logs RUNNER_KILLED and keeps running with every order held (it does not exit). Clear it only after the manual close is done and the runner is not running.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

_p = Path(__file__).resolve().parent / "_reduce_only.py"
_spec = importlib.util.spec_from_file_location("_reduce_only", str(_p))
RO = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("_reduce_only", RO)
_spec.loader.exec_module(RO)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Runner kill flag / manual hand-off (flag files only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("kill", "clear"):
        sp = sub.add_parser(name)
        sp.add_argument("--run-dir", default=None, help="per-run folder instead of the global flag")
        if name == "kill":
            sp.add_argument("--reason", default="manual close")
            sp.add_argument("--by", default="")
    sp = sub.add_parser("status")
    sp.add_argument("--run-dir", action="append", default=[], help="also check this run folder (repeatable)")
    sp.add_argument("--json", action="store_true")
    for name in ("manual", "release"):
        sp = sub.add_parser(name)
        sp.add_argument("ticket")
        if name == "manual":
            sp.add_argument("--reason", default="manual")
            sp.add_argument("--by", default="")
    a = ap.parse_args(argv)
    if a.cmd == "kill":
        p = RO.set_kill(a.reason, a.by, a.run_dir)
        print(f"KILL flag SET at {p}\nThe runner will place no more orders (entries or exits), log RUNNER_KILLED and keep running with every order held.")
        return 0
    if a.cmd == "clear":
        print("KILL flag cleared." if RO.clear_kill(a.run_dir) else "No KILL flag was set.")
        return 0
    if a.cmd == "manual":
        print(f"Ticket {a.ticket} handed to a human: {RO.set_manual(a.ticket, a.reason, a.by)}")
        return 0
    if a.cmd == "release":
        print("Released." if RO.clear_manual(a.ticket) else "That ticket had no manual flag.")
        return 0
    k = RO.is_killed(a.run_dir)
    st = {"killed": bool(k), "kill": k, "manual_tickets": RO.list_manual()}
    if a.json:
        print(json.dumps(st, indent=1))
    else:
        print("KILL: SET " + json.dumps({x: v for x, v in (k or {}).items()}) if k else "KILL: not set")
        print("Manual tickets: " + (", ".join(st["manual_tickets"]) or "none"))
    return 2 if k else 0


if __name__ == "__main__":
    sys.exit(main())
