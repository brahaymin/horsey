"""Gate for MANUAL paper-order commands (CIO, Dec 15).

Any manual command that can send a paper order (pod_engine.py alpaca-stage-ticket --submit-paper, alpaca-rth-tick
--ticket-orders) must REFUSE while

  - the kill flag is set, or
  - the daily paper runner is active (its lock is held, or today's run folder is live: recent state/log and no scorecard),

unless the command is run with the explicit --ceo-directed flag. Every --ceo-directed use is logged (and so is every refusal)
to pod/runner_control/manual_order_gate.jsonl (local, gitignored; no secrets). Dry runs and read-only commands are never gated.
Pure stdlib, no network, no order is sent from here.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

LOCK_PATH = "/tmp/horsey_daily_paper_runner.lock"
LIVE_WINDOW_SEC = 15 * 60
LOG_NAME = "manual_order_gate.jsonl"
try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:                                   # pragma: no cover
    CT = timezone(timedelta(hours=-6), "CT")


def _root(root: Optional[Any] = None) -> Path:
    return Path(root or os.environ.get("HORSEY_ROOT") or Path(__file__).resolve().parents[1])


def _lock_held(lock_path: str) -> bool:
    try:
        f = open(lock_path, "a")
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


def runner_active(root: Optional[Any] = None, now: Optional[float] = None, lock_path: str = LOCK_PATH,
                  today: Optional[str] = None) -> Optional[str]:
    """Plain reason when the daily paper runner is active, else None."""
    if _lock_held(lock_path):
        return "the daily paper runner is running"
    now = time.time() if now is None else now
    day = today or datetime.now(CT).date().isoformat()
    rd = _root(root) / "pod" / "paper_runs" / day
    try:
        if rd.is_dir() and not (rd / "scorecard.json").exists():
            fresh = [(rd / n).stat().st_mtime for n in ("state.json", "log.jsonl") if (rd / n).exists()]
            if fresh and now - max(fresh) <= LIVE_WINDOW_SEC:
                return "today's daily paper run is still live (no end-of-day scorecard yet)"
    except OSError:
        return "the daily paper run status could not be read"
    return None


def blocked_reasons(root: Optional[Any] = None, **kw) -> List[str]:
    out: List[str] = []
    try:
        import _reduce_only as RO
    except Exception:
        RO = None
    r = _root(root)
    if RO is None:
        out.append("the kill-flag check is unavailable")
    else:
        run_dir = r / "pod" / "paper_runs" / (kw.get("today") or datetime.now(CT).date().isoformat())
        if RO.is_killed([run_dir], root=r):
            out.append("the kill flag is set")
    ra = runner_active(r, **kw)
    if ra:
        out.append(ra)
    return out


def _log(root: Path, rec: Dict[str, Any]) -> None:
    try:
        p = root / "pod" / "runner_control" / LOG_NAME
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


def enforce(action: str, ceo_directed: bool = False, detail: str = "", root: Optional[Any] = None, **kw) -> Dict[str, Any]:
    """Call right before a manual command would send a paper order. Returns {"allowed": True, ...} or raises SystemExit
    with a plain message. A --ceo-directed run is always logged, whether or not anything was blocking."""
    r = _root(root)
    why = blocked_reasons(r, **kw)
    stamp = datetime.now(CT).isoformat(timespec="seconds")
    if not why:
        if ceo_directed:
            _log(r, {"ts_ct": stamp, "action": action, "detail": detail, "outcome": "ceo_directed_allowed", "blocking": []})
        return {"allowed": True, "blocking": []}
    if ceo_directed:
        _log(r, {"ts_ct": stamp, "action": action, "detail": detail, "outcome": "ceo_directed_override", "blocking": why})
        return {"allowed": True, "blocking": why, "override": True}
    _log(r, {"ts_ct": stamp, "action": action, "detail": detail, "outcome": "refused", "blocking": why})
    raise SystemExit("REFUSED: " + action + " is blocked because " + " and ".join(why) +
                     ". Nothing was sent. Run with --ceo-directed only on the CEO's explicit instruction (it is logged).")
