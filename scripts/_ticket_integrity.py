#!/usr/bin/env python3
"""Ticket integrity invariants for every paper runner and the RTH engine (stdlib only, no I/O except the terminal ledger).

Lives beside scripts/_reduce_only.py. The daily runner, runner4 and scripts/_alpaca_rth.py all import THIS module so the
same three rules hold everywhere (CIO P0, 2026-12-11, from the Tactician's attribution):

 1. NO SWAPS.   A runner or the engine NEVER changes a ticket's direction, strike, expiry, underlying or structure.
                If a ticket does not fit (no quote, contract gone, trigger text not parseable, ...) it is SKIPPED:
                log TICKET_SKIPPED_NO_FIT with the reason and EXPIRE it. (Dec 11: ITGT-0611-3 706P was flipped to a
                709C from the VWAP side, turning a hedge into a duplicate long.)
 2. TRIGGER ON A CLOSED 5-MINUTE BAR ONLY.   An entry needs trigger evidence from a COMPLETED 5m bar close. No tick /
                intrabar / "near enough" / time-based fallback entries. Otherwise the ticket expires at its cutoff.
                (Dec 11: all three 13:45 CT entries filled before their triggers.)
 3. DISARMED / EXPIRED / SKIPPED IS TERMINAL.   Stored in an append-only ledger file that is re-read from disk at the
                moment of every entry decision, so a state reload, a restart or a second process cannot revive it.
                (Dec 11: ITGT-0611-4 was disarmed 12:02 CT and still entered 13:01 CT.)

Nothing here sends an order or touches a broker. Callers pass in the facts (bars, clock, ledger) and get a Decision back.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

BAR_SECONDS = 300
# Trigger-bar freshness (Dec 30, 2026): a NEW entry may fire only on a trigger bar that closed recently.
# Limit = one 5-minute bar interval + 90 s grace. In normal running the loop checks every ~20 s, so a freshly
# closed bar is evaluated within about 20-60 s of its close (well inside 6.5 min). A bar older than one full
# interval means at least one later 5-minute close has already happened, so the trigger no longer describes the
# current market (Dec 29: bar closed 9:20, entry 10:08; Dec 30: bar closed 10:15, entry 10:39 after a loop pause).
TRIGGER_FRESH_GRACE_SEC = 90
TRIGGER_MAX_AGE_SEC = BAR_SECONDS + TRIGGER_FRESH_GRACE_SEC      # 390 s = 6.5 minutes

# ledger states that can never be left once written
TERMINAL_STATES = frozenset({"disarmed", "skipped", "expired", "invalidated", "entered", "cancelled", "voided"})
# blotter / engine statuses that mean "this ticket is finished"
TERMINAL_STATUSES = frozenset({
    "submitted_paper", "filled_paper", "closed_paper", "invalidated_paper", "expired_paper",
    "cancelled_paper", "voided_paper", "skipped_paper",
})

# event names (runner logs and engine event feed)
EV_SWAP_REFUSED = "TICKET_SWAP_REFUSED"
MULTI_LEG_STRUCTURES = frozenset({"vertical", "debit_vertical", "bull_call", "bear_put", "spread"})
EV_SKIPPED_NO_FIT = "TICKET_SKIPPED_NO_FIT"
EV_PRE_TRIGGER = "ENTRY_REFUSED_PRE_TRIGGER"
EV_INTRABAR = "ENTRY_REFUSED_INTRABAR_TRIGGER"
EV_TERMINAL = "ENTRY_REFUSED_TERMINAL_TICKET"
EV_FALLBACK = "ENTRY_REFUSED_FALLBACK"
EV_EXPIRED = "TICKET_EXPIRED"
EV_DISARMED = "TICKET_DISARMED"
EV_STALE_TRIGGER = "ENTRY_BLOCKED_STALE_TRIGGER"


class TicketIntegrityError(RuntimeError):
    """Raised only for unreadable integrity state (fail closed); normal refusals are Decisions, not exceptions."""


@dataclass
class Decision:
    ok: bool
    code: str = "OK"            # OK or one of the EV_* names
    reason: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok


# ----------------------------------------------------------------------------------------------------------------------
# contract identity (invariant 1)
# ----------------------------------------------------------------------------------------------------------------------
_OCC = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def parse_occ(sym: Any) -> Optional[dict]:
    m = _OCC.match(str(sym or "").strip().upper())
    if not m:
        return None
    und, ymd, right, k = m.groups()
    return {"underlying": und, "expiry": f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:6]}", "right": right, "strike": int(k) / 1000.0}


def _norm_right(v: Any) -> Optional[str]:
    s = str(v or "").strip().lower()
    if s in ("c", "call", "option_call"):
        return "C"
    if s in ("p", "put", "option_put"):
        return "P"
    return None


def _norm_expiry(v: Any) -> Optional[str]:
    s = str(v or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{6}", s):
        return f"20{s[:2]}-{s[2:4]}-{s[4:6]}"
    return None


def _first(d: dict, *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def identity(ticket: Any) -> Dict[str, Any]:
    """Normalised contract identity of a ticket dict (engine blotter row or runner ticket) or of an OCC string.
    Only fields the ticket actually states are included, so two spellings of the same contract compare equal."""
    if isinstance(ticket, str):
        po = parse_occ(ticket)
        return dict(po) if po else {"occ": ticket.strip().upper()}
    t = dict(ticket or {})
    out: Dict[str, Any] = {}
    occ = _first(t, "occ_symbol", "sym", "occ")
    po = parse_occ(occ) if occ else None
    if po:
        out.update(po)
    und = _first(t, "u", "underlying", "symbol")
    if und and not parse_occ(und):
        out.setdefault("underlying", str(und).upper())
    right = _norm_right(_first(t, "right", "option_type", "instrument"))
    if right:
        out.setdefault("right", right)
    k = _first(t, "k", "strike")
    if k is not None:
        try:
            out.setdefault("strike", float(k))
        except (TypeError, ValueError):
            out.setdefault("strike", str(k))
    exp = _norm_expiry(_first(t, "option_expiration", "expiry", "exp"))
    if exp:
        out.setdefault("expiry", exp)
    for key in ("direction", "structure", "legs", "spread"):
        if t.get(key) not in (None, ""):
            out[key] = json.dumps(t[key], sort_keys=True, default=str) if not isinstance(t[key], str) else t[key].strip().lower()
    return out


def identity_diff(before: Any, after: Any) -> List[str]:
    """Differences between two contracts (tickets, identity dicts or OCC strings). Empty list = same contract.
    Every key the original states must be unchanged; a key that disappears counts as a change."""
    a, b = identity(before), identity(after)
    diffs = []
    for k, v in a.items():
        if k not in b:
            if k in ("underlying", "expiry", "right", "strike"):      # direction / structure are compared only when both sides state them
                diffs.append(f"{k}: {v} -> (missing)")
            elif k == "legs" or (k == "structure" and v in MULTI_LEG_STRUCTURES):
                # a multi-leg ticket (debit vertical) is its own structure: it can never become a single leg (Dec 15 2026)
                diffs.append(f"{k}: {v} -> (missing)")
            continue
        w = b[k]
        if isinstance(v, float) and isinstance(w, (int, float)):
            if abs(v - float(w)) > 1e-6:
                diffs.append(f"{k}: {v:g} -> {float(w):g}")
        elif v != w:
            diffs.append(f"{k}: {v} -> {w}")
    return diffs


def check_same_contract(original: Any, proposed: Any) -> Decision:
    """Invariant 1. original = the ticket as written (or its identity), proposed = what a runner/engine wants to trade."""
    diffs = identity_diff(original, proposed)
    if diffs:
        return Decision(False, EV_SWAP_REFUSED,
                        "a ticket's direction, strike, expiry and structure never change; proposed contract differs: " + "; ".join(diffs),
                        {"diffs": diffs})
    return Decision(True)


# ----------------------------------------------------------------------------------------------------------------------
# closed 5-minute bars (invariant 2)
# ----------------------------------------------------------------------------------------------------------------------
def _ts(v: Any) -> float:
    if isinstance(v, datetime):
        return v.timestamp()
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace("Z", "+00:00")
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def bar_start_ts(bar: dict) -> float:
    return _ts(bar["_dt"] if bar.get("_dt") is not None else bar["t"])


def bar_end_ts(bar: dict) -> float:
    return bar_start_ts(bar) + BAR_SECONDS


def bar_complete(bar: Optional[dict], now_ts: float) -> bool:
    """True only when the bar's 5-minute interval has ended. A forming bar's last tick is never a close."""
    if not bar:
        return False
    try:
        return bar_end_ts(bar) <= float(now_ts)
    except Exception:
        return False


def close_trigger_met(bar: Optional[dict], op: str, level: float, now_ts: float) -> Tuple[bool, str, str]:
    """Close-only test of "5m close above/below level". Returns (met, code, why). Highs/lows never count."""
    if not bar:
        return False, EV_PRE_TRIGGER, "no completed 5-minute bar"
    if not bar_complete(bar, now_ts):
        return False, EV_INTRABAR, "the bar is still forming; only completed 5-minute closes count"
    above = str(op).lower() in (">", "above", "gt")
    c = float(bar["c"])
    met = c > level if above else c < level
    if met:
        return True, "OK", f"completed 5m close {c:g} {'above' if above else 'below'} {level:g}"
    hi, lo = bar.get("h"), bar.get("l")
    touched = (hi is not None and above and float(hi) > level) or (lo is not None and (not above) and float(lo) < level)
    if touched:
        return False, EV_INTRABAR, f"level {level:g} was only touched intrabar (5m close {c:g}); a close is required"
    return False, EV_PRE_TRIGGER, f"5m close {c:g} has not {'cleared' if above else 'broken'} {level:g}"


def make_evidence(bar: Optional[dict], met: bool, *, op: Optional[str] = None, level: Optional[float] = None,
                  source: str = "5m_close") -> dict:
    """Trigger evidence handed to authorize_entry: the completed bar that fired the trigger and the result."""
    return {"bar": dict(bar) if bar else None, "met": bool(met), "op": op, "level": level, "source": source}


# ----------------------------------------------------------------------------------------------------------------------
# terminal ledger (invariant 3)
# ----------------------------------------------------------------------------------------------------------------------
class TerminalLedger:
    """Append-only JSONL of tickets that reached a terminal state. Re-read from disk on every query, written under an
    fcntl lock with fsync, first terminal record per ticket wins, and there is no API to un-terminate a ticket."""

    def __init__(self, path: Any):
        self.path = Path(path)

    def _read(self) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        try:
            fh = open(self.path, "r", encoding="utf-8")
        except FileNotFoundError:
            return out
        except OSError as e:
            raise TicketIntegrityError(f"terminal ledger unreadable: {e}") from e
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # torn line; the others still count
                tid, st = rec.get("tid"), rec.get("state")
                if tid and st in TERMINAL_STATES and tid not in out:
                    out[tid] = rec
        return out

    def get(self, tid: str) -> Optional[dict]:
        return self._read().get(tid)

    def is_terminal(self, tid: str) -> bool:
        return tid in self._read()

    def state(self, tid: str) -> Optional[str]:
        r = self.get(tid)
        return r["state"] if r else None

    def terminal_ids(self) -> List[str]:
        return list(self._read().keys())

    def mark(self, tid: str, state: str, reason: str = "", **extra: Any) -> dict:
        if state not in TERMINAL_STATES:
            raise ValueError(f"not a terminal state: {state}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = str(self.path) + ".lock"
        with open(lock_path, "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                existing = self._read().get(tid)
                if existing:
                    return existing      # already terminal: never overwritten
                rec = {"tid": tid, "state": state, "reason": reason[:300], "ts": time.time(), **extra}
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, default=str) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                return rec
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)


def mark_disarmed(ledger: TerminalLedger, tid: str, reason: str, log: Optional[Callable[..., Any]] = None, **kw: Any) -> dict:
    rec = ledger.mark(tid, "disarmed", reason, **kw)     # durable first, then the log line
    if log:
        log(EV_DISARMED, tid=tid, reason=reason, **kw)
    return rec


def skip_no_fit(ledger: Optional[TerminalLedger], tid: str, reason: str, log: Optional[Callable[..., Any]] = None, **kw: Any) -> dict:
    """The ONLY thing a runner may do with a ticket it cannot trade exactly as written: log it and expire it."""
    rec = ledger.mark(tid, "expired", "no fit: " + reason, **kw) if ledger is not None else {}
    if log:
        log(EV_SKIPPED_NO_FIT, tid=tid, reason=reason, **kw)
    return rec


def expire_ticket(ledger: Optional[TerminalLedger], tid: str, reason: str, log: Optional[Callable[..., Any]] = None, **kw: Any) -> dict:
    rec = ledger.mark(tid, "expired", reason, **kw) if ledger is not None else {}
    if log:
        log(EV_EXPIRED, tid=tid, reason=reason, **kw)
    return rec


def history_disarm(bars: Iterable[dict], *, after_ts: Optional[float], now_ts: float,
                   below: Optional[float] = None, above: Optional[float] = None) -> Optional[dict]:
    """First COMPLETED bar that closed after after_ts (None = every bar) with a close below `below` or above `above`.
    Used on load/restart to rebuild "not armed if a 5m bar already closed beyond X" from the session's own bars, so a
    disarm can never be lost just because the process that saw it is gone."""
    for b in bars or []:
        if not bar_complete(b, now_ts):
            continue
        if after_ts is not None and bar_end_ts(b) <= after_ts:
            continue
        c = float(b["c"])
        if below is not None and c < below:
            return {"bar": b, "close": c, "level": below, "side": "below"}
        if above is not None and c > above:
            return {"bar": b, "close": c, "level": above, "side": "above"}
    return None


# ----------------------------------------------------------------------------------------------------------------------
# the single entry gate
# ----------------------------------------------------------------------------------------------------------------------
def trigger_bar_freshness(bar: Optional[dict], now_ts: float, max_age_sec: float = TRIGGER_MAX_AGE_SEC) -> Tuple[bool, dict]:
    """(fresh, info). info carries bar_close_ct, age_sec, limit_sec and reason. Missing/unparseable time = not fresh."""
    try:
        from zoneinfo import ZoneInfo
        ct = ZoneInfo("America/Chicago")
    except Exception:  # pragma: no cover
        ct = timezone.utc
    try:
        if not bar or (bar.get("_dt") is None and bar.get("t") is None):
            raise ValueError("no bar time")
        end = bar_end_ts(bar)
        if end != end:  # NaN
            raise ValueError("NaN bar time")
    except Exception:
        return False, {"bar_close_ct": None, "age_sec": None, "limit_sec": float(max_age_sec),
                       "reason": "trigger bar time missing or unparseable; entry blocked (fail closed)"}
    age = float(now_ts) - end
    info = {"bar_close_ct": datetime.fromtimestamp(end, ct).isoformat(timespec="seconds"), "age_sec": round(age, 1),
            "limit_sec": float(max_age_sec)}
    if age > float(max_age_sec):
        info["reason"] = (f"trigger bar closed {info['bar_close_ct'][11:16]} CT, {age / 60:.1f} min before this check; "
                          f"limit {float(max_age_sec) / 60:.1f} min. Candidate stays armed for a fresh trigger bar")
        return False, info
    return True, info


def authorize_entry(*, tid: str, original: Any, proposed: Any, evidence: Optional[dict], now_ts: float,
                    ledger: Optional[TerminalLedger] = None, status: Optional[str] = None,
                    expire_ts: Optional[float] = None, fallback: bool = False,
                    min_bar_end_ts: Optional[float] = None,
                    log: Optional[Callable[..., Any]] = None,
                    max_trigger_age_sec: Optional[float] = None) -> Decision:
    """Every entry (runner or engine) must pass this immediately before the order is built.
    max_trigger_age_sec: when set, the trigger bar must have closed no more than this many seconds before now_ts
    (missing / unparseable bar time fails closed). The daily paper runner passes TRIGGER_MAX_AGE_SEC. Refusals are logged with
    the event names above. Order of checks: fallback -> terminal -> cutoff -> same contract -> closed-bar trigger."""
    def refuse(code: str, reason: str, **details: Any) -> Decision:
        if log:
            try:
                log(code, tid=tid, reason=reason, **details)
            except Exception:
                pass
        return Decision(False, code, reason, details)

    if fallback:
        return refuse(EV_FALLBACK, "no fallback, near-market or time-based entries: an entry needs its own trigger on a completed 5m close")
    try:
        if ledger is not None and ledger.is_terminal(tid):
            rec = ledger.get(tid) or {}
            return refuse(EV_TERMINAL, f"ticket is {rec.get('state')} and can never enter: {rec.get('reason', '')}", state=rec.get("state"))
    except TicketIntegrityError as e:
        return refuse(EV_TERMINAL, f"terminal ledger unreadable, entry refused (fail closed): {e}")
    if status and status in TERMINAL_STATUSES:
        return refuse(EV_TERMINAL, f"ticket status is {status}; finished tickets never enter", state=status)
    if expire_ts is not None and now_ts >= expire_ts:
        if ledger is not None:
            expire_ticket(ledger, tid, "cutoff time reached with no closed-bar trigger", log)
        return refuse(EV_EXPIRED, "past the ticket's expiry / entry cutoff")
    d = check_same_contract(original, proposed)
    if not d.ok:
        return refuse(d.code, d.reason, **d.details)

    if not evidence or not evidence.get("bar"):
        return refuse(EV_PRE_TRIGGER, "no trigger evidence: entries fire only on a completed 5-minute close")
    bar = evidence["bar"]
    if evidence.get("source") != "5m_close":
        return refuse(EV_INTRABAR, f"trigger source {evidence.get('source')!r} is not a completed 5m close")
    if not bar_complete(bar, now_ts):
        return refuse(EV_INTRABAR, "trigger bar is still forming; only completed 5-minute closes count")
    if not evidence.get("met"):
        return refuse(EV_PRE_TRIGGER, "trigger condition not met on the completed bar")
    if evidence.get("op") is not None and evidence.get("level") is not None:
        met, code, why = close_trigger_met(bar, evidence["op"], float(evidence["level"]), now_ts)
        if not met:
            return refuse(code, why)
    if min_bar_end_ts is not None and bar_end_ts(bar) <= min_bar_end_ts:
        return refuse(EV_PRE_TRIGGER, "trigger bar closed before the ticket was armed / the runner started; it cannot fire the ticket")
    if max_trigger_age_sec is not None:
        fresh, info = trigger_bar_freshness(bar, now_ts, max_trigger_age_sec)
        if not fresh:
            return refuse(EV_STALE_TRIGGER, info.pop("reason"), **info)
    return Decision(True, "OK", "completed 5m close met the trigger", {"bar_end_ts": bar_end_ts(bar)})


def audit_fill(fill_ts: float, evidence: Optional[dict]) -> Optional[str]:
    """After a fill: None if the fill came at/after the trigger bar's close, else a violation string (for the log)."""
    if not evidence or not evidence.get("bar"):
        return "filled with no trigger evidence"
    if float(fill_ts) < bar_end_ts(evidence["bar"]):
        return "filled before the trigger bar closed"
    return None


# ----------------------------------------------------------------------------------------------------------------------
# engine helper (scripts/_alpaca_rth.py)
# ----------------------------------------------------------------------------------------------------------------------
def engine_pre_submit(*, tid: str, original: dict, final: dict, trigger_bar_ct: Optional[str], completed_bars: List[dict],
                      now: datetime, ct_tz: Any, ledger: Optional[TerminalLedger] = None,
                      log: Optional[Callable[..., Any]] = None) -> Decision:
    """Engine gate, called right before submit_ticket. completed_bars must already be completed-only (engine
    completed_bars()). Evidence is the bar that fired the trigger (trigger_bar_ct HH:MM CT) or, when the ticket mode
    does not report one, the latest completed bar the evaluation itself used."""
    bar = None
    if trigger_bar_ct:
        for b in completed_bars or []:
            dt = b.get("_dt")
            if dt is not None and dt.astimezone(ct_tz).strftime("%H:%M") == trigger_bar_ct:
                bar = b
                break
    elif completed_bars:
        bar = completed_bars[-1]
    ev = make_evidence(bar, bar is not None)
    return authorize_entry(tid=tid, original=original, proposed=final, evidence=ev, now_ts=now.timestamp(),
                           ledger=ledger, status=None, log=log)
