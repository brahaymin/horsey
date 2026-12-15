#!/usr/bin/env python3
"""Entry gates for paper option tickets (CIO P0, Dec 13/15 2026). Pure functions, standard library only, no orders.

Every gate returns a Result (a dict, truthy when ok) with a plain-English 'reason' and the numbers it used.
Gates only ever refuse or shrink; nothing here loosens a firewall rule, kill-switch limit or size cap.

  structure_gate        debit verticals are the default; single legs only when |composite| >= 0.89 AND the trend is
                        confirmed (and the composite agrees with the leg's direction); 0DTE singles only before 12:00 CT.
  time_gate             no new risk at/after 14:30 CT; 0DTE flat by 14:45; every exit in by 14:49; no resting stops
                        14:50-14:55; hard flat 14:55.
  fomc_blackout         no new entries 12:30-13:05 CT on FOMC decision days (federalreserve.gov calendar, 2026-2027).
  month_end_half        last trading day of the month: half size for anything open after 13:00 CT.
  expected_move_gate    breakeven move must be <= 0.70 x the remaining expected move unless the trend is confirmed.
                        EM = 1.25 x the ATM straddle (expected_move.straddle_to_sigma).
  premium_stop_gate     the premium stop must sit at >= 60% of the underlying stop distance.
  one_expression_per_view  one open ticket per (underlying, direction).
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, List, Optional

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))

try:
    from _verticals import Result, NYSE_HOLIDAYS, bias, symbol_of, parse_occ, is_trading_day
except ImportError:  # pragma: no cover - loaded by path from another folder
    import importlib.util as _ilu
    import sys as _sys
    from pathlib import Path as _P
    _sp = _ilu.spec_from_file_location("_verticals", str(_P(__file__).resolve().parent / "_verticals.py"))
    _vm = _ilu.module_from_spec(_sp)
    _sys.modules.setdefault("_verticals", _vm)
    _sp.loader.exec_module(_vm)
    Result, NYSE_HOLIDAYS, bias, symbol_of, parse_occ, is_trading_day = (
        _vm.Result, _vm.NYSE_HOLIDAYS, _vm.bias, _vm.symbol_of, _vm.parse_occ, _vm.is_trading_day)

TREND_GRADE_COMPOSITE = 0.89
SINGLE_0DTE_CUTOFF = time(12, 0)
RTH_OPEN = time(8, 30)
NO_NEW_RISK = time(14, 30)
FLAT_0DTE = time(14, 45)
EXITS_IN = time(14, 49)
NO_RESTING_STOPS_START = time(14, 50)
HARD_FLAT = time(14, 55)
FOMC_BLACKOUT = (time(12, 30), time(13, 5))
MONTH_END_FROM = time(13, 0)
EM_MAX_RATIO = 0.70
PREMIUM_STOP_MIN_RATIO = 0.60
VERTICAL_STRUCTURES = ("vertical", "debit_vertical", "bull_call", "bear_put")

# FOMC decision days (second day of each two-day meeting; statement 13:00 CT).
# Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm (page last updated Dec 9 2026). 2027 dates are
# tentative until confirmed at the preceding meeting; Oct 26-27 2027 is listed as a meeting and is blacked out too.
FOMC_DECISION_DAYS = frozenset(date.fromisoformat(d) for d in (
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-10-27", "2027-11-17",
))
FOMC_LIST_COVERS = (date(2026, 1, 1), date(2027, 12, 31))


def _ct(now_ct: Any) -> datetime:
    if now_ct is None:
        return datetime.now(CT)
    if isinstance(now_ct, datetime):
        return now_ct.astimezone(CT) if now_ct.tzinfo else now_ct.replace(tzinfo=CT)
    raise TypeError("now_ct must be a datetime")


def _hm(t: time) -> str:
    return t.strftime("%H:%M")


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


# ---------------------------------------------------------------------------------------------------------------- structure
def is_vertical(ticket: dict) -> bool:
    st = str(ticket.get("structure") or "").strip().lower()
    legs = ticket.get("legs")
    return st in VERTICAL_STRUCTURES or (isinstance(legs, list) and len(legs) == 2)


def ticket_expiry(ticket: dict) -> Optional[date]:
    for k in ("expiry", "option_expiration", "exp"):
        v = ticket.get(k)
        if v:
            try:
                return date.fromisoformat(str(v)[:10])
            except ValueError:
                pass
    for k in ("occ_symbol", "occ", "sym", "symbol"):
        p = parse_occ(ticket.get(k))
        if p:
            return p["expiry"]
    legs = ticket.get("legs") or []
    if legs and isinstance(legs[0], dict):
        p = parse_occ(legs[0].get("occ") or legs[0].get("symbol"))
        if p:
            return p["expiry"]
    return None


def structure_gate(ticket: dict, composite: Any = None, trend_confirmed: bool = False, now_ct: Any = None) -> Result:
    """Debit verticals pass. A single leg passes only if |composite| >= 0.89 in the leg's direction AND the trend is
    confirmed; a 0DTE single also needs now < 12:00 CT. composite None -> singles refused. The gate never converts a
    ticket: a refused single is skipped and logged, not rebuilt as a spread."""
    if is_vertical(ticket):
        legs = ticket.get("legs")
        if isinstance(legs, list) and len(legs) != 2:
            return Result(False, "STRUCTURE_BAD_VERTICAL", "A vertical must have exactly two legs.")
        return Result(True, "STRUCTURE_VERTICAL", "Debit vertical, the default paper structure.", structure="vertical")
    c = _f(composite)
    if c is None:
        return Result(False, "SINGLE_NO_COMPOSITE",
                      "Single-leg option refused: no composite score, so it cannot be graded as a trend trade. Debit verticals are the default.",
                      structure="single")
    if abs(c) < TREND_GRADE_COMPOSITE - 1e-12:
        return Result(False, "SINGLE_NOT_TREND_GRADE",
                      f"Single-leg option refused: composite {c:+.2f} is below the {TREND_GRADE_COMPOSITE:.2f} trend grade. Debit verticals are the default.",
                      structure="single", composite=c)
    b = bias(ticket)
    if b is None or (b == "bull") != (c > 0):
        return Result(False, "SINGLE_COMPOSITE_DISAGREES",
                      f"Single-leg option refused: composite {c:+.2f} does not point the same way as the ticket.",
                      structure="single", composite=c)
    if not trend_confirmed:
        return Result(False, "SINGLE_TREND_UNCONFIRMED",
                      "Single-leg option refused: the trend is not confirmed. Debit verticals are the default.",
                      structure="single", composite=c)
    exp = ticket_expiry(ticket)
    if exp is None:
        return Result(False, "SINGLE_NO_EXPIRY", "Single-leg option refused: the ticket has no expiry.", structure="single")
    now = _ct(now_ct) if now_ct is not None else None
    if now is None:
        return Result(False, "SINGLE_NO_CLOCK", "Single-leg option refused: no time given, so the 0DTE noon rule cannot be checked.",
                      structure="single")
    if exp == now.date() and now.time() >= SINGLE_0DTE_CUTOFF:
        return Result(False, "SINGLE_0DTE_AFTER_NOON", "Same-day single-leg options are allowed only before 12:00 CT.",
                      structure="single", composite=c)
    return Result(True, "STRUCTURE_SINGLE_TREND", f"Trend-grade single leg allowed (composite {c:+.2f}, trend confirmed).",
                  structure="single", composite=c)


# ---------------------------------------------------------------------------------------------------------------- time
def time_gate(now_ct: Any, is_0dte: bool) -> Result:
    """Session window for paper options.
    allow_new_entry  08:30 <= now < 14:30
    must_flatten     0DTE at/after 14:45; everything at/after 14:49 (exits submitted by 14:49 as marketable limits)
    allow_resting_stops  False from 14:50 (no stop may rest 14:50-14:55)
    hard_flat        at/after 14:55"""
    now = _ct(now_ct)
    t = now.time()
    d = dict(now_ct=now.isoformat(timespec="seconds"), is_0dte=bool(is_0dte))
    allow_entry = RTH_OPEN <= t < NO_NEW_RISK and is_trading_day(now.date())
    if t >= HARD_FLAT:
        phase, reason = "HARD_FLAT", f"{_hm(HARD_FLAT)} CT or later: hard flat, nothing may stay open."
    elif t >= NO_RESTING_STOPS_START:
        phase, reason = "NO_RESTING_STOPS", f"{_hm(NO_RESTING_STOPS_START)}-{_hm(HARD_FLAT)} CT: no resting stops; anything still open exits now."
    elif t >= EXITS_IN:
        phase, reason = "EXITS_DUE", f"{_hm(EXITS_IN)} CT: every exit must be in now as a marketable limit."
    elif t >= FLAT_0DTE and is_0dte:
        phase, reason = "FLAT_0DTE", f"{_hm(FLAT_0DTE)} CT or later: same-day options must be flat."
    elif t >= NO_NEW_RISK:
        phase, reason = "NO_NEW_RISK", f"{_hm(NO_NEW_RISK)} CT or later: no new risk; manage open trades only."
    elif t < RTH_OPEN:
        phase, reason = "PRE_OPEN", "Before the 08:30 CT open: no entries."
    elif not allow_entry:
        phase, reason = "MARKET_CLOSED", "Not a trading day: no entries."
    else:
        phase, reason = "OPEN", f"Entries allowed until {_hm(NO_NEW_RISK)} CT."
    must_flatten = t >= EXITS_IN or (bool(is_0dte) and t >= FLAT_0DTE)
    return Result(allow_entry and phase == "OPEN", phase, reason, allow_new_entry=allow_entry and phase == "OPEN",
                  must_flatten=must_flatten, allow_resting_stops=t < NO_RESTING_STOPS_START, hard_flat=t >= HARD_FLAT, **d)


def fomc_blackout(now_ct: Any) -> Result:
    """ok False (blocked) 12:30-13:05 CT on an FOMC decision day. Outside the dated list's years -> blocked during
    that window every day (fail closed until the list is extended)."""
    now = _ct(now_ct)
    d, t = now.date(), now.time()
    in_window = FOMC_BLACKOUT[0] <= t < FOMC_BLACKOUT[1]
    covered = FOMC_LIST_COVERS[0] <= d <= FOMC_LIST_COVERS[1]
    is_day = d in FOMC_DECISION_DAYS
    nxt = min((x for x in FOMC_DECISION_DAYS if x >= d), default=None)
    detail = dict(fomc_day=is_day, next_fomc=nxt.isoformat() if nxt else None, list_covers_date=covered)
    if in_window and (is_day or not covered):
        why = "FOMC decision day" if is_day else "FOMC calendar not loaded for this year (fail closed)"
        return Result(False, "FOMC_BLACKOUT", f"No new entries 12:30-13:05 CT: {why}.", **detail)
    if is_day:
        return Result(True, "FOMC_DAY_OUTSIDE_WINDOW", "FOMC day, outside the 12:30-13:05 CT entry blackout.", **detail)
    return Result(True, "NO_FOMC", "Not an FOMC decision day.", **detail)


def last_trading_day_of_month(d: date) -> date:
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    x = nxt - timedelta(days=1)
    while not is_trading_day(x):
        x -= timedelta(days=1)
    return x


def month_end_half(now_ct: Any, exit_by_ct: Optional[time] = None) -> Result:
    """Last trading day of the month: size factor 0.5 for anything open after 13:00 CT. Before 13:00 the half applies too
    unless the caller passes a planned exit time at or before 13:00. Result.factor is 1.0 or 0.5 (ok is always True:
    this shrinks size, it does not block)."""
    now = _ct(now_ct)
    d = now.date()
    if d != last_trading_day_of_month(d):
        return Result(True, "NOT_MONTH_END", "Not the last trading day of the month.", factor=1.0, month_end=False)
    qe = d.month in (3, 6, 9, 12)
    label = "quarter-end" if qe else "month-end"
    if now.time() < MONTH_END_FROM and exit_by_ct is not None and exit_by_ct <= MONTH_END_FROM:
        return Result(True, "MONTH_END_EXIT_BEFORE_1300", f"{label.capitalize()} day, but the trade exits by 13:00 CT: full size.",
                      factor=1.0, month_end=True)
    return Result(True, "MONTH_END_HALF", f"{label.capitalize()} day: half size for anything open after 13:00 CT.",
                  factor=0.5, month_end=True)


# ---------------------------------------------------------------------------------------------------------------- price-based
def em_from_straddle(straddle_mid: Any) -> Optional[float]:
    """1-sigma expected move from the ATM straddle (1.25 x straddle; exactly straddle / sqrt(2/pi))."""
    s = _f(straddle_mid)
    return None if s is None or s <= 0 else s / math.sqrt(2.0 / math.pi)


def expected_move_gate(breakeven_move: Any, remaining_em: Any, trend_confirmed: bool = False,
                       max_ratio: float = EM_MAX_RATIO) -> Result:
    """Refuse when the move needed to break even is more than 0.70 x the remaining expected move, unless the trend is
    confirmed. Missing numbers fail closed."""
    be, em = _f(breakeven_move), _f(remaining_em)
    if be is None or em is None or em <= 0:
        return Result(False, "EM_UNKNOWN", "Expected move or breakeven unknown; entry refused.")
    ratio = be / em
    d = dict(breakeven_move=round(be, 4), remaining_em=round(em, 4), ratio=round(ratio, 4), max_ratio=max_ratio)
    if ratio <= max_ratio + 1e-12:
        return Result(True, "EM_OK", f"Breakeven needs {ratio:.2f}x the remaining expected move (max {max_ratio:.2f}).", **d)
    if trend_confirmed:
        return Result(True, "EM_TREND_EXCEPTION",
                      f"Breakeven needs {ratio:.2f}x the remaining expected move; allowed because the trend is confirmed.", **d)
    return Result(False, "EM_TOO_FAR",
                  f"Breakeven needs {ratio:.2f}x the remaining expected move (max {max_ratio:.2f}) and the trend is not confirmed.", **d)


def premium_stop_gate(premium_stop_underlying_move: Any, underlying_stop_distance: Any,
                      min_ratio: float = PREMIUM_STOP_MIN_RATIO) -> Result:
    """The adverse underlying move that would hit the premium stop must be >= 60% of the underlying (structure) stop
    distance, so the premium stop is not hit by noise well before the chart stop."""
    p, u = _f(premium_stop_underlying_move), _f(underlying_stop_distance)
    if p is None or u is None or u <= 0 or p < 0:
        return Result(False, "STOP_UNKNOWN", "Premium stop or underlying stop distance unknown; entry refused.")
    r = p / u
    d = dict(premium_stop_underlying_move=round(p, 4), underlying_stop_distance=round(u, 4), ratio=round(r, 4), min_ratio=min_ratio)
    if r + 1e-12 >= min_ratio:
        return Result(True, "STOP_OK", f"Premium stop sits at {100 * r:.0f}% of the underlying stop distance (min {100 * min_ratio:.0f}%).", **d)
    return Result(False, "STOP_TOO_TIGHT",
                  f"Premium stop sits at only {100 * r:.0f}% of the underlying stop distance (min {100 * min_ratio:.0f}%).", **d)


def vertical_stop_underlying_move(spec: dict, spot: float, stop_value: float, iv_pct: float, T_years: float) -> Optional[float]:
    """Adverse underlying move ($) that takes a vertical's Black-Scholes value (constant IV, r = 0) down to stop_value.
    Use it to feed premium_stop_gate for verticals. None when the stop is never reached within 20% of spot."""
    from math import erf, log, sqrt

    def n(x):
        return 0.5 * (1 + erf(x / sqrt(2)))

    def bs(S, K, call):
        sig = iv_pct / 100.0
        if T_years <= 1e-9 or sig <= 0:
            return max(S - K, 0) if call else max(K - S, 0)
        d1 = (log(S / K) + 0.5 * sig * sig * T_years) / (sig * sqrt(T_years))
        d2 = d1 - sig * sqrt(T_years)
        return S * n(d1) - K * n(d2) if call else K * n(-d2) - S * n(-d1)
    call = spec.get("direction") == "bull_call"
    kl, ks = float(spec["long"]["strike"]), float(spec["short"]["strike"])

    def val(S):
        return bs(S, kl, call) - bs(S, ks, call)
    sgn = -1.0 if call else 1.0
    if val(spot) <= stop_value:
        return 0.0
    lo, hi = 0.0, spot * 0.2
    if val(spot + sgn * hi) > stop_value:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if val(spot + sgn * mid) <= stop_value:
            hi = mid
        else:
            lo = mid
    return hi


# ---------------------------------------------------------------------------------------------------------------- portfolio
OPEN_STATUSES = ("armed", "submitted_paper", "filled_paper", "open", "working", "filled", "submitted")


def one_expression_per_view(open_tickets: Iterable[dict], new: dict) -> Result:
    """One open expression per view: refuse a new ticket when an open/working ticket already expresses the same
    direction on the same underlying (a vertical and a single on the same side count as the same view).
    A SPY and an IWM ticket in the same direction are a pair, allowed here and capped by _verticals.pair_cap_ok."""
    nb, ns = bias(new), symbol_of(new)
    if nb is None or not ns:
        return Result(False, "VIEW_UNKNOWN", "The new ticket's underlying or direction is unclear; refused.")
    for t in open_tickets or []:
        if not t or t.get("ticket_id") and t.get("ticket_id") == new.get("ticket_id"):
            continue
        st = str(t.get("status") or "open").lower()
        if st not in OPEN_STATUSES:
            continue
        if symbol_of(t) == ns and bias(t) == nb:
            return Result(False, "SAME_VIEW_OPEN",
                          f"Already have a {'bullish' if nb == 'bull' else 'bearish'} {ns} trade open ({t.get('ticket_id') or 'unnamed'}); one expression per view.",
                          conflict=t.get("ticket_id"))
    return Result(True, "VIEW_OK", f"No other {'bullish' if nb == 'bull' else 'bearish'} {ns} trade is open.")


def run_entry_gates(ticket: dict, now_ct: Any, *, composite: Any = None, trend_confirmed: bool = False,
                    open_tickets: Iterable[dict] = (), breakeven_move: Any = None, remaining_em: Any = None,
                    premium_stop_underlying_move: Any = None, underlying_stop_distance: Any = None,
                    require_price_gates: bool = False) -> Result:
    """All entry gates in order; ok only if every applicable gate passes. Price gates run when their inputs are given;
    with require_price_gates=True a missing input FAILS CLOSED (the gate runs with None and refuses) instead of being skipped."""
    now = _ct(now_ct)
    exp = ticket_expiry(ticket)
    zero = exp == now.date() if exp else False
    checks = [("structure", structure_gate(ticket, composite, trend_confirmed, now_ct=now)),
              ("time", time_gate(now, zero)),
              ("fomc", fomc_blackout(now)),
              ("view", one_expression_per_view(open_tickets, ticket))]
    if require_price_gates or breakeven_move is not None or remaining_em is not None:
        checks.append(("expected_move", expected_move_gate(breakeven_move, remaining_em, trend_confirmed)))
    if require_price_gates or premium_stop_underlying_move is not None or underlying_stop_distance is not None:
        checks.append(("premium_stop", premium_stop_gate(premium_stop_underlying_move, underlying_stop_distance)))
    me = month_end_half(now)
    failed = [(n, r) for n, r in checks if not r]
    gates = {n: dict(r) for n, r in checks}
    gates["month_end"] = dict(me)
    if failed:
        return Result(False, failed[0][1]["code"], " ".join(r["reason"] for _, r in failed), gates=gates, size_factor=me["factor"])
    return Result(True, "GATES_PASS", "All entry gates pass." + ("" if me["factor"] == 1.0 else " " + me["reason"]),
                  gates=gates, size_factor=me["factor"])
