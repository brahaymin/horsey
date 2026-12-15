#!/usr/bin/env python3
"""Reduce-only exit guard + runner kill flag (paper-only helpers shared by the RTH engine and the exec runners).

Why this exists (2026-12-11): a human closed an IWM put x2 on paper at 14:54 CT, then the runner's 14:55 hard exit
sold 2 MORE and opened an unintended short. Rules enforced here:

  1. Reduce-only exits. Before ANY order that closes a position, re-read the live broker position for that exact
     contract and size the order as min(intended, live position - open exit orders already working).
     Live position <= 0 on the closing side -> send nothing (EXIT_SKIPPED_NOT_LONG; caller marks it closed).
     Broker read fails -> fail closed: send nothing, retry next loop. An exit path never opens a short.
  2. Kill flag. A file (pod/runner_control/KILL, or KILL in a run folder) stops every NEW order, entries and exits.
     A manual close must start with:  python scripts/runner_control.py kill
     Optional per-ticket hand-off: python scripts/runner_control.py manual <TICKET_ID> (runner leaves that position alone).
  3. Reconciliation. Broker qty vs state qty per contract each loop; mismatches are logged as RECON_MISMATCH and the
     broker is trusted for exit sizing (rule 1 always caps at the broker quantity).

Broker I/O is injected as request(method, path, params=None, body=None) bound to the PAPER host, so the module has no
network code of its own and is trivially faked in tests. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))

ROOT = Path(os.environ.get("HORSEY_ROOT") or Path(__file__).resolve().parents[1])
ORDER_SCAN_LIMIT = 500
EPS = 1e-9
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")


class BrokerReadError(RuntimeError):
    """The broker position/order read failed or returned something unusable (callers fail closed)."""


class RunnerKilled(RuntimeError):
    """The kill flag is set: no order of any kind may be placed."""


# ---------------------------------------------------------------- kill flag / manual hand-off
def control_dir(root: Optional[Path] = None) -> Path:
    env = os.environ.get("HORSEY_RUNNER_CONTROL_DIR")
    if env and root is None:
        return Path(env)
    return Path(root or ROOT) / "pod" / "runner_control"


def _now_iso() -> str:
    return datetime.now(CT).isoformat(timespec="seconds")


def kill_flag_paths(run_dirs: Iterable[Any] = (), root: Optional[Path] = None) -> List[Path]:
    """Global flag first, then a per-run-folder KILL for every folder given."""
    return [control_dir(root) / "KILL"] + [Path(d) / "KILL" for d in run_dirs if d]


def is_killed(run_dirs: Iterable[Any] = (), root: Optional[Path] = None) -> Optional[dict]:
    """Returns the flag's info dict when any flag exists (even if unreadable), else None."""
    for p in kill_flag_paths(run_dirs, root):
        try:
            exists = p.exists()
        except OSError:
            exists = True  # cannot prove it is absent -> treat as set (fail closed)
        if exists:
            info: dict = {"path": str(p)}
            try:
                info.update(json.loads(p.read_text() or "{}"))
            except Exception:
                pass
            return info
    return None


def set_kill(reason: str = "", by: str = "", run_dir: Any = None, root: Optional[Path] = None) -> Path:
    p = (Path(run_dir) / "KILL") if run_dir else (control_dir(root) / "KILL")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"set_ct": _now_iso(), "reason": reason, "by": by}, indent=1))
    return p


def clear_kill(run_dir: Any = None, root: Optional[Path] = None) -> bool:
    p = (Path(run_dir) / "KILL") if run_dir else (control_dir(root) / "KILL")
    if p.exists():
        p.unlink()
        return True
    return False


def manual_flag_path(tid: str, root: Optional[Path] = None) -> Path:
    return control_dir(root) / "manual" / _SAFE_ID.sub("_", str(tid))


def is_manual(tid: str, root: Optional[Path] = None) -> bool:
    try:
        return manual_flag_path(tid, root).exists()
    except OSError:
        return True  # unknown -> leave the position alone rather than act on it


def set_manual(tid: str, reason: str = "", by: str = "", root: Optional[Path] = None) -> Path:
    p = manual_flag_path(tid, root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"set_ct": _now_iso(), "reason": reason, "by": by, "ticket": tid}, indent=1))
    return p


def clear_manual(tid: str, root: Optional[Path] = None) -> bool:
    p = manual_flag_path(tid, root)
    if p.exists():
        p.unlink()
        return True
    return False


def list_manual(root: Optional[Path] = None) -> List[str]:
    d = control_dir(root) / "manual"
    return sorted(x.name for x in d.iterdir()) if d.is_dir() else []


# ---------------------------------------------------------------- broker reads (fail closed)
def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        raise BrokerReadError(f"unparseable quantity {v!r}")


def read_positions(request: Callable[..., Any]) -> Dict[str, float]:
    """symbol -> signed qty (long > 0, short < 0). Missing symbol means flat. Any problem raises BrokerReadError."""
    try:
        rows = request("GET", "/v2/positions")
    except Exception as e:
        raise BrokerReadError(f"positions read failed: {str(e)[:160]}") from e
    if not isinstance(rows, list):
        raise BrokerReadError("positions read returned a non-list")
    out: Dict[str, float] = {}
    for p in rows:
        sym = (p or {}).get("symbol")
        if not sym:
            continue
        q = _f(p.get("qty"))
        if str(p.get("side") or "").lower() == "short" and q > 0:
            q = -q
        out[sym] = out.get(sym, 0.0) + q
    return out


def read_open_orders(request: Callable[..., Any], symbol: str) -> List[dict]:
    try:
        rows = request("GET", "/v2/orders", params={"status": "open", "limit": ORDER_SCAN_LIMIT, "symbols": symbol})
    except Exception as e:
        raise BrokerReadError(f"open-orders read failed: {str(e)[:160]}") from e
    if not isinstance(rows, list):
        raise BrokerReadError("open-orders read returned a non-list")
    return [o for o in rows if (o or {}).get("symbol") == symbol]


def pending_qty(orders: List[dict], side: str) -> float:
    """Unfilled quantity of working orders on one side."""
    tot = 0.0
    for o in orders:
        if str(o.get("side") or "").lower() == side:
            tot += max(0.0, _f(o.get("qty")) - _f(o.get("filled_qty")))
    return tot


def _num(x: float):
    return int(x) if abs(x - round(x)) < EPS else x


def closable_qty(signed_qty: float, exit_side: str) -> float:
    """Contracts the exit side can legitimately close: long qty for a sell, short qty for a buy."""
    return signed_qty if exit_side == "sell" else -signed_qty


# ---------------------------------------------------------------- the guard
def guarded_exit(request: Callable[..., Any], symbol: str, intended_qty: float, *,
                 exit_side: str = "sell",
                 build_order: Callable[[float], dict],
                 log: Optional[Callable[..., Any]] = None,
                 tag: str = "",
                 run_dirs: Iterable[Any] = (),
                 cancel_pending: bool = True,
                 sleep: Callable[[float], None] = time.sleep,
                 root: Optional[Path] = None,
                 allow_under_kill: bool = False) -> dict:
    """Place ONE reduce-only closing order, or none. Returns a dict whose "action" is one of:
        sent                 order posted (qty = min(intended, live closable - working exits))
        killed               kill flag set, nothing sent
        not_long             live closable qty <= 0: nothing sent; caller must mark the position closed
        pending_sells        working exit orders already cover the whole live position: nothing sent, caller retries
        broker_read_failed   fail closed: nothing sent, caller retries next loop
    build_order(qty) must return the full POST /v2/orders body for the capped quantity.
    allow_under_kill is the ONE kill-flag exception (CIO, Dec 15): the buy-to-close of an uncovered SHORT leg. It is only
    valid for exit_side="buy" (a sell exit can never use it) and the quantity is still capped at what is held short."""
    def _log(ev: str, **kw):
        if log:
            try:
                log(ev, tag=tag, sym=symbol, **kw)
            except Exception:
                pass

    base = {"symbol": symbol, "intended": _num(float(intended_qty)), "side": exit_side}
    exit_side = exit_side.lower()
    if exit_side not in ("sell", "buy"):
        raise ValueError("exit_side must be sell or buy")
    if allow_under_kill and exit_side != "buy":
        raise ValueError("allow_under_kill is only valid for the buy-to-close of an uncovered short leg")

    k = is_killed(run_dirs, root)
    if k and allow_under_kill:
        _log("KILL_EXCEPTION_SHORT_COVER", intended=base["intended"], flag=k.get("path"),
             note="kill flag is set; only the reduce-only buy-back of an uncovered short leg may proceed")
        k = None
    if k:
        _log("EXIT_SKIPPED_KILLED", intended=base["intended"], flag=k.get("path"))
        return {**base, "action": "killed", "qty": 0}

    def snapshot():
        pos = read_positions(request)
        orders = read_open_orders(request, symbol)
        return closable_qty(pos.get(symbol, 0.0), exit_side), orders

    try:
        live, orders = snapshot()
        if live <= EPS:
            _log("EXIT_SKIPPED_NOT_LONG", intended=base["intended"], live_qty=_num(live),
                 note="no live position to close on the exit side; nothing sent")
            return {**base, "action": "not_long", "qty": 0, "live": _num(live)}
        pend = pending_qty(orders, exit_side)
        if cancel_pending and pend > EPS:
            cancelled, failed = [], []
            for o in orders:
                if str(o.get("side") or "").lower() != exit_side:
                    continue
                try:
                    request("DELETE", f"/v2/orders/{o['id']}")
                    cancelled.append(o["id"])
                except Exception as e:
                    failed.append(f"{str(e)[:80]}")
            _log("EXIT_PENDING_CANCELLED", cancelled=len(cancelled), cancel_failed=len(failed))
            # cancels settle asynchronously: re-read (a few times) until nothing of ours is still working
            for _ in range(4):
                live, orders = snapshot()
                pend = pending_qty(orders, exit_side)
                if pend <= EPS:
                    break
                sleep(1.0)
            if live <= EPS:  # the cancelled order may have filled while we were cancelling
                _log("EXIT_SKIPPED_NOT_LONG", intended=base["intended"], live_qty=_num(live),
                     note="position went flat while pending exit orders were cancelled; nothing sent")
                return {**base, "action": "not_long", "qty": 0, "live": _num(live)}
    except BrokerReadError as e:
        _log("EXIT_SKIPPED_BROKER_READ_FAILED", intended=base["intended"], err=str(e)[:200],
             note="fail closed: no order sent, retry next loop")
        return {**base, "action": "broker_read_failed", "qty": 0, "error": str(e)[:200]}

    avail = live - pend
    qty = min(float(intended_qty), avail)
    if qty <= EPS:
        _log("EXIT_SKIPPED_PENDING_SELL", intended=base["intended"], live_qty=_num(live), pending_qty=_num(pend),
             note="working exit orders already cover the live position; nothing sent")
        return {**base, "action": "pending_sells", "qty": 0, "live": _num(live), "pending": _num(pend)}
    qty = _num(qty)
    if qty < float(intended_qty) - EPS:
        _log("EXIT_QTY_REDUCED", intended=base["intended"], sent_qty=qty, live_qty=_num(live), pending_qty=_num(pend))

    k = None if allow_under_kill else is_killed(run_dirs, root)  # last look right before the order leaves
    if k:
        _log("EXIT_SKIPPED_KILLED", intended=base["intended"], flag=k.get("path"))
        return {**base, "action": "killed", "qty": 0}
    body = dict(build_order(qty))
    if str(body.get("side") or exit_side).lower() != exit_side or str(body.get("symbol") or symbol) != symbol \
            or abs(_f(body.get("qty", qty)) - float(qty)) > EPS:
        raise ValueError("build_order produced an order that does not match the guarded symbol/side/qty")
    resp = request("POST", "/v2/orders", body=body)
    return {**base, "action": "sent", "qty": qty, "live": _num(live), "pending": _num(pend), "order": resp}


# ---------------------------------------------------------------- reconciliation
_last_recon_sig: Dict[str, Any] = {}


def reconcile(request: Callable[..., Any], state_qty: Dict[str, float], extra_symbols: Iterable[str] = ()) -> dict:
    """Broker vs state quantity per contract. Symbols in extra_symbols (e.g. already-closed ones) are expected flat."""
    broker = read_positions(request)
    rows, bad = [], []
    for sym in sorted(set(state_qty) | set(extra_symbols)):
        b, s = broker.get(sym, 0.0), float(state_qty.get(sym, 0.0))
        row = {"sym": sym, "broker_qty": _num(b), "state_qty": _num(s)}
        rows.append(row)
        if abs(b - s) > EPS:
            bad.append(row)
    return {"rows": rows, "mismatches": bad}


def run_recon(request: Callable[..., Any], state_qty: Dict[str, float], log: Callable[..., Any], *,
              extra_symbols: Iterable[str] = (), recon_path: Any = None, key: str = "default",
              relog_sec: float = 300.0, now: Callable[[], float] = time.time) -> dict:
    """One loop's reconciliation. Every loop appends a line to recon_path (if given); mismatches are logged as
    RECON_MISMATCH (repeats of an identical mismatch at most every relog_sec). Never raises."""
    try:
        res = reconcile(request, state_qty, extra_symbols)
    except BrokerReadError as e:
        log("RECON_READ_FAILED", err=str(e)[:200])
        return {"rows": [], "mismatches": [], "error": str(e)}
    except Exception as e:  # pragma: no cover
        log("RECON_READ_FAILED", err=str(e)[:200])
        return {"rows": [], "mismatches": [], "error": str(e)}
    if recon_path:
        try:
            with open(recon_path, "a") as f:
                f.write(json.dumps({"ts_ct": _now_iso(), "positions": res["rows"], "mismatch": bool(res["mismatches"])}) + "\n")
        except Exception:
            pass
    sig = json.dumps(res["mismatches"], sort_keys=True)
    if res["mismatches"]:
        last = _last_recon_sig.get(key)
        t = now()
        if not last or last[0] != sig or t - last[1] >= relog_sec:
            log("RECON_MISMATCH", mismatches=res["mismatches"], note="broker quantity is trusted for exit sizing")
            _last_recon_sig[key] = (sig, t)
    else:
        _last_recon_sig.pop(key, None)
    return res
