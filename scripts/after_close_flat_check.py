#!/usr/bin/env python3
"""After-close flat check for the Horsey PAPER account (read-only at the broker; never places, cancels or modifies orders).

The check answers one question after the session close: is anything open that should not be? Before this script the
check treated every broker position as "not flat" and set the global KILL (pod/runner_control/KILL, reason
"after-close not flat"). That killed the pod on the Dec 25 holiday and again on Dec 28, when the only equity
positions were the P3 three-ETF pullback runner's intended overnight IWM/QQQ swing holdings.

Rules (paper only):
  1. Non-session day (weekend / NYSE holiday per the daily runner's calendar helper): exit cleanly, no KILL.
     Before that session's close (early-close days included, from /v2/calendar): exit cleanly, no KILL.
  2. P3 exclusion: a broker us_equity position in SPY / QQQ / IWM is ignored only up to the quantity P3's state
     says it holds, and only when P3 recorded a horsey-p3- entry order for that symbol. Any excess quantity is
     not ignored.
  3. A position the daily runner tracks as open after the close sets KILL exactly as before (reason
     "after-close not flat"). A P3 excess sets KILL the same way.
  4. Any other broker position (not the runner's, not P3's intended holding; e.g. an option contract the runner
     logged as unfilled) is an "untracked broker position": a distinct alert record (symbol, qty, type, reason)
     is written to pod/runner_control/after_close_alerts.jsonl and printed. By default it ALSO sets KILL.
     AFTER_CLOSE_UNTRACKED_REPORT_ONLY=1 (default off) makes untracked positions report-only. Leave it off
     unless the CEO approves loosening the kill switch.
  5. If broker positions or runner state cannot be read, the check fails closed and sets KILL.

  python3 scripts/after_close_flat_check.py              # evaluate and write alerts / KILL
  python3 scripts/after_close_flat_check.py --dry-run    # evaluate and print only; writes nothing
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("HORSEY_ROOT") or HERE.parent)
CT = ZoneInfo("America/Chicago")

KILL_REASON = "after-close not flat"
UNTRACKED_REASON = "untracked broker position"
P3_SYMBOLS = ("SPY", "QQQ", "IWM")
P3_ORDER_PREFIX = "horsey-p3-"
REPORT_ONLY_ENV = "AFTER_CLOSE_UNTRACKED_REPORT_ONLY"
ALERTS_FILE = "after_close_alerts.jsonl"
SESSION_END = (15, 0)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, str(HERE / f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


def report_only_enabled(env: Optional[dict] = None) -> bool:
    v = str((os.environ if env is None else env).get(REPORT_ONLY_ENV, "") or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8") or "{}")


# ------------------------------------------------------------------ inputs
def runner_tracked(root: Path, session: date) -> Dict[str, Any]:
    """Contracts the daily runner tracks as open for the session, plus the runner's own closed contracts.
    Raises on an unreadable state file (caller fails closed)."""
    st = _read_json(root / "pod" / "paper_runs" / session.isoformat() / "state.json")
    open_legs: Dict[str, float] = {}
    open_cids: List[str] = []
    closed_legs: set = set()
    if st is None:
        return {"open_legs": open_legs, "open_positions": 0, "open_cids": open_cids, "closed_legs": closed_legs}
    for p in st.get("positions") or []:
        open_cids.append(str(p.get("cid") or ""))
        legs = ((p.get("plan") or {}).get("legs")) or []
        q = abs(_num(p.get("qty")))
        for l in legs:
            occ = l.get("occ")
            if occ:
                sign = 1.0 if str(l.get("side") or "buy").lower() == "buy" else -1.0
                open_legs[occ] = open_legs.get(occ, 0.0) + sign * q
        if not legs and p.get("symbol"):
            open_legs[str(p["symbol"])] = open_legs.get(str(p["symbol"]), 0.0) + q
    for p in st.get("closed") or []:
        for l in ((p.get("plan") or {}).get("legs")) or []:
            if l.get("occ"):
                closed_legs.add(l["occ"])
    return {"open_legs": open_legs, "open_positions": len(st.get("positions") or []), "open_cids": open_cids,
            "closed_legs": closed_legs - set(open_legs)}


def p3_intended(root: Path) -> Dict[str, float]:
    """symbol -> qty P3's state says it intentionally holds overnight (SPY/QQQ/IWM only, with a horsey-p3- entry order)."""
    try:
        st = _read_json(root / "pod" / "paper_runs" / "p3_etf_pullback" / "state.json")
    except Exception:
        return {}  # unreadable P3 state: nothing is excluded (fail closed)
    if not st:
        return {}
    ids_by_symbol: Dict[str, bool] = {}
    for _d, orders in (st.get("orders_by_date") or {}).items():
        for coid, o in (orders or {}).items():
            if str(coid).startswith(P3_ORDER_PREFIX) and str((o or {}).get("side") or "").lower() == "buy":
                ids_by_symbol[str((o or {}).get("symbol") or "").upper()] = True
    out: Dict[str, float] = {}
    positions = st.get("positions") or {}
    rows = positions.values() if isinstance(positions, dict) else positions
    for p in rows:
        sym = str((p or {}).get("symbol") or "").upper()
        q = _num((p or {}).get("qty"))
        if sym in P3_SYMBOLS and q > 0 and ids_by_symbol.get(sym):
            out[sym] = out.get(sym, 0.0) + q
    return out


def normalize_positions(rows: Any) -> List[dict]:
    if not isinstance(rows, list):
        raise RuntimeError("positions read returned a non-list")
    out = []
    for p in rows:
        if not isinstance(p, dict) or not p.get("symbol"):
            continue
        q = _num(p.get("qty"))
        if str(p.get("side") or "").lower() == "short" and q > 0:
            q = -q
        if abs(q) < 1e-9:
            continue
        sym = str(p["symbol"])
        ac = str(p.get("asset_class") or "")
        if not ac:
            ac = "us_equity" if sym.isalpha() else "us_option"
        out.append({"symbol": sym, "qty": q, "asset_class": ac})
    return out


# ------------------------------------------------------------------ evaluation (pure)
def evaluate(positions: List[dict], tracked: Dict[str, Any], p3: Dict[str, float], *, report_only: bool) -> dict:
    ignored, runner_open, excess, untracked = [], [], [], []
    for p in positions:
        sym, q, ac = p["symbol"], p["qty"], p["asset_class"]
        if sym in tracked["open_legs"]:
            runner_open.append({"symbol": sym, "qty": q, "type": ac, "reason": "daily runner tracks this position as open"})
            continue
        if ac == "us_equity" and sym.upper() in P3_SYMBOLS and p3.get(sym.upper(), 0) > 0 and q > 0:
            intended = p3[sym.upper()]
            ign = min(q, intended)
            ignored.append({"symbol": sym, "qty": ign, "type": ac, "p3_intended_qty": intended,
                            "reason": "P3 intended overnight holding"})
            if q - intended > 1e-9:
                excess.append({"symbol": sym, "qty": q - intended, "broker_qty": q, "p3_intended_qty": intended,
                               "type": ac, "reason": "quantity above P3 intended holding"})
            continue
        why = UNTRACKED_REASON
        if sym in tracked["closed_legs"]:
            why = UNTRACKED_REASON + " (daily runner recorded this contract as closed)"
        untracked.append({"symbol": sym, "qty": q, "type": ac, "reason": why})
    if tracked["open_positions"] and not runner_open:
        runner_open.append({"symbol": None, "qty": None, "type": None, "cids": tracked["open_cids"],
                            "reason": "daily runner tracks open position(s) after the close"})
    kill_reasons = []
    if runner_open:
        kill_reasons.append("daily runner position still open")
    if excess:
        kill_reasons.append("quantity above P3 intended holding")
    if untracked and not report_only:
        kill_reasons.append(UNTRACKED_REASON)
    return {
        "p3_ignored": ignored,
        "runner_tracked_open": runner_open,
        "p3_excess": excess,
        "untracked": untracked,
        "untracked_mode": "report_only" if report_only else "report_and_kill",
        "would_set_kill": bool(kill_reasons),
        "kill_reasons": kill_reasons,
    }


# ------------------------------------------------------------------ driver
def run_check(*, root: Path = ROOT, now: Optional[datetime] = None, broker: Any = None,
              calendar: Optional[dict] = None, dry_run: bool = False, env: Optional[dict] = None,
              positions_reader: Optional[Callable[[], Any]] = None) -> dict:
    now = now or datetime.now(CT)
    if now.tzinfo is None:
        now = now.replace(tzinfo=CT)
    now = now.astimezone(CT)
    session = now.date()
    report_only = report_only_enabled(env)
    res: Dict[str, Any] = {"check": "after_close_flat", "session": session.isoformat(),
                           "checked_ct": now.isoformat(timespec="seconds"), "dry_run": bool(dry_run),
                           "untracked_mode": "report_only" if report_only else "report_and_kill"}
    if calendar is None:
        D = _load("daily_paper_runner")
        calendar = D.resolve_session_calendar(session, broker=broker)
    res["calendar_source"] = calendar.get("source")
    if not calendar.get("is_trading_day"):
        res.update(outcome="skipped_non_session_day", reason=calendar.get("reason"), would_set_kill=False,
                   kill_set=False)
        return res
    sched = calendar.get("schedule") or {}
    close_ct = tuple(sched.get("session_end") or SESSION_END)
    res["session_close_ct"] = f"{close_ct[0]:02d}:{close_ct[1]:02d}"
    res["early_close"] = bool(sched.get("is_early_close"))
    if (now.hour, now.minute) < close_ct:
        res.update(outcome="skipped_before_close", reason=f"session closes {res['session_close_ct']} CT",
                   would_set_kill=False, kill_set=False)
        return res

    control = root / "pod" / "runner_control"
    fail: Optional[str] = None
    try:
        rows = positions_reader() if positions_reader else broker.request("GET", "/v2/positions")
        positions = normalize_positions(rows)
    except Exception as e:
        positions, fail = [], f"broker positions unreadable: {str(e)[:160]}"
    try:
        tracked = runner_tracked(root, session)
    except Exception as e:
        tracked = {"open_legs": {}, "open_positions": 0, "open_cids": [], "closed_legs": set()}
        fail = (fail + "; " if fail else "") + f"daily runner state unreadable: {str(e)[:160]}"
    p3 = p3_intended(root)
    res["broker_positions"] = positions
    res["p3_intended"] = p3
    ev = evaluate(positions, tracked, p3, report_only=report_only)
    res.update(ev)
    if fail:
        res.update(outcome="read_failed_fail_closed", error=fail, would_set_kill=True,
                   kill_reasons=res["kill_reasons"] + [fail])
    else:
        res["outcome"] = "not_flat" if res["would_set_kill"] else (
            "flat_with_untracked_reported" if res["untracked"] else "flat")

    alerts = [dict(a, alert="UNTRACKED_BROKER_POSITION", session=session.isoformat(),
                   checked_ct=res["checked_ct"], kill_set_for_untracked=not report_only) for a in res["untracked"]]
    res["alerts"] = alerts
    res["kill_set"] = False
    if not dry_run:
        if alerts:
            control.mkdir(parents=True, exist_ok=True)
            with open(control / ALERTS_FILE, "a", encoding="utf-8") as f:
                for a in alerts:
                    f.write(json.dumps(a) + "\n")
        if res["would_set_kill"]:
            RO = _load("_reduce_only")
            if RO.is_killed(root=root) is None:
                RO.set_kill(KILL_REASON, "after_close_flat_check", root=root)
                res["kill_set"] = True
            else:
                res["kill_already_set"] = True
    return res


def format_report(res: dict) -> str:
    lines = [f"After-close flat check {res['session']} at {res['checked_ct']}: {res['outcome']}"
             + (" (dry run: nothing written)" if res.get("dry_run") else "")]
    if res.get("reason"):
        lines.append(f"  reason: {res['reason']}")
    if res.get("session_close_ct"):
        lines.append(f"  session close: {res['session_close_ct']} CT" + (" (early close)" if res.get("early_close") else ""))
    for k, label in (("p3_ignored", "ignored P3 overnight holding"), ("runner_tracked_open", "daily runner open position"),
                     ("p3_excess", "above P3 intended holding")):
        for r in res.get(k) or []:
            lines.append(f"  {label}: {r.get('symbol')} qty {r.get('qty')} ({r.get('reason')})")
    for a in res.get("alerts") or []:
        lines.append(f"  ALERT untracked broker position: {a['symbol']} qty {a['qty']:g} type {a['type']} - {a['reason']}")
    if "would_set_kill" in res and res["outcome"] not in ("skipped_non_session_day", "skipped_before_close"):
        lines.append(f"  untracked mode: {res['untracked_mode']}")
        lines.append(f"  KILL would be set: {'yes' if res['would_set_kill'] else 'no'}"
                     + (f" ({'; '.join(res['kill_reasons'])})" if res.get("kill_reasons") else "")
                     + ("" if res.get("dry_run") else f"; KILL set now: {'yes' if res.get('kill_set') else 'no'}"))
    if res.get("error"):
        lines.append(f"  error: {res['error']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="After-close flat check (paper only, read-only at the broker)")
    ap.add_argument("--dry-run", action="store_true", help="evaluate and print only; write no alert or KILL file")
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    ap.add_argument("--root", default=None, help="repo root (default HORSEY_ROOT or this repo)")
    a = ap.parse_args(argv)
    root = Path(a.root) if a.root else ROOT
    D = _load("daily_paper_runner")
    broker = D.PaperBroker()
    res = run_check(root=root, broker=broker, dry_run=a.dry_run)
    print(json.dumps(res, indent=1, default=str) if a.json else format_report(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
