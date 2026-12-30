#!/usr/bin/env python3
"""Horsey daily multi-strategy PAPER runner with checkpoint re-scoring (CIO P0, Dec 13/15 2026). PAPER HOST ONLY.

One command for the whole session:
    python3 scripts/daily_paper_runner.py run                # live paper session (RTH routine calls this)
    python3 scripts/daily_paper_runner.py replay --date 2026-12-11   # offline replay with a fake broker (no orders)

What it does every loop (about every 20 s live):
  1. Kill flag (pod/runner_control/KILL or KILL in today's run folder): while set, NO orders at all, entries or exits.
  2. Broker reconciliation (positions per leg vs runner state), read-only.
  3. New completed 5-minute bars per symbol (SPY and IWM each on their OWN data; never IWM on SPY data).
  4. Re-scoring at the CT checkpoints 09:00 10:30 12:00 13:00 14:00 14:30, and in between on an event: SqueezeMetrics
     gamma-sign flip, VIX/VIX3M crossing 1.0, a composite crossing +/-0.89, or the expected-move boundary touched
     (walls are log-only: a wall touch is never an event, filter or reason to act).
     Each scoring writes snapshot_<HHMM>.json + candidates_<HHMM>.json and arms only candidates that pass every gate.
  5. Exits (stop policy v2 on the spread's net value; both legs closed together, reduce-only): catastrophe -60% of debit,
     breakeven after +50%, 75-minute no-progress stop, 5m-close structure stop, target; 0DTE flat by 14:45, all exits
     in by 14:49, hard flat 14:55.
  6. Entries: an armed candidate enters only on its own completed 5-minute close trigger (scripts/_ticket_integrity.py),
     never with a changed direction/strike/structure, never after 14:30, with worst case <= $550 per ticket and
     <= $825 for a same-direction SPY+IWM pair, 1-contract floor, FOMC blackout, month-end half size.
  7. CIO wake only when a new candidate passes the firewall or the regime flips (no wake when nothing changed).

Files: pod/paper_runs/<date>/ state.json, log.jsonl, ticket_terminal.jsonl (TerminalLedger), candidates_<HHMM>.json,
snapshot_<HHMM>.json, fills.jsonl, recon.jsonl, scorecard.json, wake_requests.jsonl. Tagged trades: pod/track_record/trades.jsonl.
Standard library only. No secrets are read or printed here (broker keys stay inside pod_engine.alpaca_request).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import _composite as C          # noqa: E402
import _paper_mode as PM        # noqa: E402
import _reduce_only as RO       # noqa: E402
import _regime_inputs as RI     # noqa: E402
import _strategies as S         # noqa: E402
import _ticket_integrity as TI  # noqa: E402
import _runner_fallbacks as FB  # noqa: E402

CT = C.CT
ROOT = Path(os.environ.get("HORSEY_ROOT") or HERE.parent)
SYMBOLS = ("SPY", "IWM")
CHECKPOINTS = ("09:00", "10:30", "12:00", "13:00", "14:00", "14:30")
NO_NEW_RISK = (14, 30)
ZERO_DTE_FLAT = (14, 45)
EXITS_IN = (14, 49)
TP_MAX_VALUE_FRACTION = 0.70          # take profit at 70% of the spread's max value (width x 100 per spread)
TP_EM_FRACTION = 0.5                  # ... or at 0.5 x expected move in our favor from entry, whichever comes first
HARD_FLAT = (14, 55)
SESSION_END = (15, 0)
from zoneinfo import ZoneInfo
NY = ZoneInfo("America/New_York")
KNOWN_EARLY_CLOSES_ET: Dict[str, Tuple[int, int]] = {
    "2026-11-27": (13, 0),
    "2026-12-24": (13, 0),
    "2027-11-26": (13, 0),
}


def _hm_fmt_12h(t: Tuple[int, int]) -> str:
    h, m = t
    ampm = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {ampm}"


def _hm_offset(base: Tuple[int, int], delta_minutes: int) -> Tuple[int, int]:
    total = max(0, base[0] * 60 + base[1] + delta_minutes)
    return (total // 60, total % 60)


def build_session_schedule(
    session: date,
    close_ct: Tuple[int, int] = SESSION_END,
    open_ct: Tuple[int, int] = (8, 30),
) -> dict:
    """Session time cutoffs derived from exchange close in CT.
    On a normal 15:00 CT close, every cutoff matches the legacy constants exactly
    (14:30 no new risk, 14:45 0DTE flat, 14:49 exits in, 14:55 hard flat, 15:00 close, 15:10 hard stop).
    On an early close (e.g. 12:00 CT on Dec 24), every cutoff shifts earlier by the same offsets
    (11:30 no new risk, 11:45 0DTE flat, 11:49 exits in, 11:55 hard flat, 12:00 close, 12:10 hard stop)."""
    no_new_risk = _hm_offset(close_ct, -30)
    zero_dte_flat = _hm_offset(close_ct, -15)
    exits_in = _hm_offset(close_ct, -11)
    hard_flat = _hm_offset(close_ct, -5)
    loop_hard_stop = _hm_offset(close_ct, 10)
    afternoon = min(AFTERNOON, _hm_offset(close_ct, -120))
    checkpoints = tuple(
        c for c in CHECKPOINTS if tuple(int(x) for x in c.split(":")) <= no_new_risk
    )
    return {
        "session": session.isoformat(),
        "open_ct": open_ct,
        "session_end": close_ct,
        "is_early_close": close_ct < SESSION_END,
        "no_new_risk": no_new_risk,
        "zero_dte_flat": zero_dte_flat,
        "exits_in": exits_in,
        "hard_flat": hard_flat,
        "loop_hard_stop": loop_hard_stop,
        "afternoon": afternoon,
        "checkpoints": checkpoints,
    }


def resolve_session_calendar(session: date, broker: Any = None) -> dict:
    """Query Alpaca /v2/calendar for session open/close (ET -> CT).
    Returns {is_trading_day, source, reason, schedule}. Falls back cleanly if broker is None or API errors."""
    if broker is not None:
        try:
            rows = broker.request(
                "GET",
                "/v2/calendar",
                params={"start": session.isoformat(), "end": session.isoformat()},
            )
            if isinstance(rows, list):
                row = next((r for r in rows if isinstance(r, dict) and str(r.get("date") or "")[:10] == session.isoformat()), None)
                if row is None:
                    return {
                        "is_trading_day": False,
                        "source": "alpaca_calendar",
                        "reason": f"{session.isoformat()} not in NYSE /v2/calendar (holiday or weekend)",
                        "schedule": None,
                    }
                oh, om = (int(x) for x in str(row.get("open") or "09:30").split(":")[:2])
                ch, cm = (int(x) for x in str(row.get("close") or "16:00").split(":")[:2])
                open_ct_dt = datetime(session.year, session.month, session.day, oh, om, tzinfo=NY).astimezone(CT)
                close_ct_dt = datetime(session.year, session.month, session.day, ch, cm, tzinfo=NY).astimezone(CT)
                return {
                    "is_trading_day": True,
                    "source": "alpaca_calendar",
                    "reason": "ok",
                    "schedule": build_session_schedule(
                        session,
                        close_ct=(close_ct_dt.hour, close_ct_dt.minute),
                        open_ct=(open_ct_dt.hour, open_ct_dt.minute),
                    ),
                }
        except Exception:
            pass
    if session.weekday() >= 5 or (_V is not None and not _V.is_trading_day(session)):
        return {
            "is_trading_day": False,
            "source": "fallback_calendar",
            "reason": f"{session.isoformat()} is not an NYSE trading day",
            "schedule": None,
        }
    ec_et = KNOWN_EARLY_CLOSES_ET.get(session.isoformat())
    if ec_et is not None:
        close_ct_dt = datetime(session.year, session.month, session.day, ec_et[0], ec_et[1], tzinfo=NY).astimezone(CT)
        close_ct = (close_ct_dt.hour, close_ct_dt.minute)
    else:
        close_ct = SESSION_END
    return {
        "is_trading_day": True,
        "source": "fallback_calendar",
        "reason": "ok",
        "schedule": build_session_schedule(session, close_ct=close_ct),
    }
PER_TICKET_CAP = 550.0
PAIR_CAP = 825.0
SINGLE_MAX_CONTRACTS = 3         # CEO Dec 20 paper authorization: 1-3 contracts max on single-leg plays
MAX_ENTRIES = 5                  # same daily cap as runner4
COMPOSITE_EVENT = 0.89
STALE_BAR_SEC = 20 * 60              # newest completed 5m bar older than this = stale price data -> no arming
LONE_SHORT_RETRIES = 3              # lone SHORT leg: buy back at mid +10%, up to 3 tries per loop (CIO decision, Dec 15)
LONE_SHORT_PAD = 0.10
CATA_RATIO = 0.40                # stop policy v2: exit when net value <= 40% of the entry debit (-60%), judged on mid
TRAIL_TRIGGER = 1.50             # once value >= +50%, the stop moves to breakeven
NO_PROGRESS_MIN = 75
QUOTE_MAX_AGE_SEC = 60                # option quotes must be at most this old at arming (fail closed; CIO Dec 15)
AFTERNOON = (13, 0)              # after 13:00 the target is the nearer of the level and +50%
LOOP_SEC = 20
LOOP_PAUSE_SEC = 300                 # a gap over 5 min between loop ticks = pause; backlog trigger bars are not entered

# ---------------------------------------------------------------- real modules when present, stand-ins otherwise
IMPL: Dict[str, str] = {}


def _load(name: str):
    try:
        m = __import__(name)
        IMPL[name] = "real"
        return m
    except Exception:
        IMPL[name] = "stand-in"
        return None


_V = _load("_verticals")
_G = _load("_entry_gates")
_F = _load("_fill_log")


def _make_coid(prefix: str, cid: str, suffix: str) -> str:
    """Build an Alpaca client_order_id <= 48 chars, keeping prefix and full suffix intact."""
    max_cid = max(1, 48 - len(prefix) - len(suffix))
    return f"{prefix}{str(cid)[-max_cid:]}{suffix}"[:48]


DPR_PREFIX = "horsey-dpr-"          # this runner's own client_order_id prefix (entries: ...-in-<ts>, exits: ...-out-...)
WORKING_STATUSES = frozenset({"new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding",
                              "pending_replace", "pending_cancel", "held", "calculated", "suspended", "stopped"})


def _entry_coid(session: date, cid: str, now: datetime) -> str:
    return _make_coid(f"horsey-dpr-{session.strftime('%m%d')}-", cid, f"-in-{int(now.timestamp())}")


def _exit_coid(cid: str, attempt: int, now: datetime) -> str:
    return _make_coid("horsey-dpr-", cid, f"-out-a{int(attempt)}-{int(now.timestamp())}")


def size_single(net: float, cap: float = PER_TICKET_CAP, max_qty: int = SINGLE_MAX_CONTRACTS) -> int:
    """Size a paper single-leg directional option: 1..max_qty (<= 3) while worst_case <= cap ($550).
    Returns 0 (skip) if 1 contract exceeds cap."""
    if net is None or net <= 0 or cap <= 0 or max_qty <= 0:
        return 0
    return min(int(V.size_vertical(net, cap=cap)), int(max_qty))


def _bias(direction: str) -> str:
    return "bull" if direction == "long" else "bear"


def _vdir(right: str) -> str:
    return "bull_call" if right == "C" else "bear_put"


class V:
    """Verticals adapter. The runner keeps its own plan format ({structure, underlying, expiry, right, width,
    legs: [{occ, strike, side: buy|sell}]}); every check and payload goes through scripts/_verticals.py when it is
    present (the shared module the RTH engine uses), else through the stand-ins."""

    @staticmethod
    def widths(sym: str):
        if _V is not None:
            return tuple(_V.WIDTHS.get(sym.upper(), ()))
        return (FB.WIDTH.get(sym.upper(), 2.0),)

    @staticmethod
    def build_vertical(sym: str, exp: date, right: str, lk: float, sk: float) -> dict:
        return FB.build_vertical(sym, exp, right, lk, sk)

    @staticmethod
    def spec(plan: dict, qty: int, quotes: Dict[str, dict], cid: str) -> dict:
        """Shared-module vertical spec (ok / reasons / net_debit / worst_case) for the plan at qty."""
        lo, sh = plan["legs"][0], plan["legs"][1]
        if _V is not None:
            return _V.build_vertical(plan["underlying"], _vdir(plan["right"]), plan["expiry"], lo["strike"], sh["strike"],
                                     int(qty), {lo["occ"]: quotes.get(lo["occ"]), sh["occ"]: quotes.get(sh["occ"])}, ticket_id=cid)
        net = FB.net_mid(quotes.get(lo["occ"]), quotes.get(sh["occ"]))
        reasons = []
        if net is None or net <= 0:
            reasons.append("no positive net debit")
        elif net >= plan["width"]:
            reasons.append("net debit at or above the width")
        wc = FB.worst_case(net, qty) if net else None
        if wc is not None and wc > PER_TICKET_CAP:
            reasons.append("worst case above the cap")
        return {"ok": not reasons, "reasons": reasons, "net_debit": net, "worst_case": wc, "width": plan["width"],
                "structure": "vertical", "direction": _vdir(plan["right"]), "underlying": plan["underlying"],
                "expiry": plan["expiry"], "right": plan["right"], "qty": qty,
                "long": {"occ": lo["occ"], "strike": lo["strike"]}, "short": {"occ": sh["occ"], "strike": sh["strike"]},
                "legs": [{"occ": lo["occ"], "side": "long", "ratio": 1}, {"occ": sh["occ"], "side": "short", "ratio": 1}],
                "ticket_id": cid}

    @staticmethod
    def net_mid(lq: Optional[dict], sq: Optional[dict]) -> Optional[float]:
        if _V is not None:
            v = _V.net_mid(lq, sq)
            return None if v is None else round(float(v), 4)
        return FB.net_mid(lq, sq)

    @staticmethod
    def worst_case(net: float, qty: int) -> float:
        return float(_V.worst_case(net, qty)) if _V is not None else FB.worst_case(net, qty)

    @staticmethod
    def size_vertical(net: float, cap: float = PER_TICKET_CAP) -> int:
        return int(_V.size_vertical(net, cap)) if _V is not None else FB.size_vertical(net, cap)

    @staticmethod
    def pair_cap_ok(open_rows: List[dict], new_row: dict) -> dict:
        """rows: {ticket_id, symbol, direction (long/short), worst_case}. $550 each, $825 same-direction SPY+IWM."""
        rows = [{"ticket_id": r["ticket_id"], "symbol": r["symbol"], "direction": _bias(r["direction"]), "worst_case": r["worst_case"]}
                for r in list(open_rows) + [new_row]]
        if _V is not None:
            res = _V.pair_cap_ok(rows)
            return {"ok": bool(res), "reason": res.get("reason", "")}
        same = [r for r in rows if r["direction"] == _bias(new_row["direction"]) and r["symbol"] != new_row["symbol"]]
        ok = FB.pair_cap_ok(sum(r["worst_case"] for r in same), new_row["worst_case"]) and new_row["worst_case"] <= PER_TICKET_CAP
        return {"ok": ok, "reason": "" if ok else "pair cap"}

    @staticmethod
    def open_payload(plan: dict, qty: int, limit: float, quotes: Dict[str, dict], cid: str, coid: str) -> dict:
        if _V is not None:
            spec = V.spec(plan, qty, quotes, coid)
            return _V.mleg_order_payload(spec, limit)
        return FB.mleg_order_payload(plan, qty, limit, coid)

    @staticmethod
    def close_plan(plan: dict, qty: int, live: Dict[str, float], limit: Optional[float], coid: str) -> dict:
        """Reduce-only two-leg close sizing: {ok, code, qty, payload}. Codes: CLOSE / CLOSE_REDUCED / NOT_OPEN / LEGS_UNMATCHED."""
        lo, sh = plan["legs"][0], plan["legs"][1]
        pos = {"legs": [{"occ": lo["occ"], "side": "long"}, {"occ": sh["occ"], "side": "short"}], "qty": qty,
               "live": {lo["occ"]: live.get(lo["occ"], 0.0), sh["occ"]: live.get(sh["occ"], 0.0)}, "pending": {},
               "exit_client_order_id": coid}
        if _V is not None:
            return dict(_V.plan_close(pos, limit))
        lq, sq = max(live.get(lo["occ"], 0.0), 0), max(-live.get(sh["occ"], 0.0), 0)
        n = int(min(qty, lq, sq))
        if n <= 0:
            return {"ok": False, "code": "NOT_OPEN" if lq <= 0 and sq <= 0 else "LEGS_UNMATCHED", "qty": 0}
        return {"ok": True, "code": "CLOSE" if n == qty else "CLOSE_REDUCED", "qty": n,
                "payload": FB.close_payload(plan, n, limit, coid)}


class G:
    """Entry-gates adapter over scripts/_entry_gates.py (stand-ins when it is absent). All return {ok, reason, ...}."""

    @staticmethod
    def _ticket(cand: dict, dte: int) -> dict:
        plan = cand.get("plan") or {}
        t = {"ticket_id": cand["cid"], "symbol": cand.get("symbol"), "direction": _bias(cand.get("direction", "long")),
             "right": cand.get("right"), "structure": cand.get("structure") or "vertical"}
        exp = plan.get("expiry") or (cand.get("contract") or {}).get("expiry")
        if exp:
            t["expiry"] = exp
        if cand.get("structure") == "vertical" and cand.get("legs"):
            t["legs"] = cand["legs"]
        return t

    @staticmethod
    def structure_gate(cand: dict, composite, trend: bool, now: datetime, dte: int) -> dict:
        if _G is not None:
            t = G._ticket(cand, dte)
            if "expiry" not in t and dte is not None:
                t["expiry"] = (now.date() if dte == 0 else S.next_trading_day(now.date(), dte)).isoformat()
            r = _G.structure_gate(t, composite, trend, now)
            return {"ok": bool(r), "reason": r.get("reason", ""), "structure": r.get("structure") or t["structure"]}
        return FB.structure_gate({**cand, "dte": dte}, composite, trend, now)

    @staticmethod
    def time_gate(now: datetime, is_0dte: bool) -> dict:
        r = _G.time_gate(now, is_0dte) if _G is not None else FB.time_gate(now, is_0dte)
        return {"ok": bool(r.get("ok")), "reason": r.get("reason", "")}

    @staticmethod
    def fomc_blackout(now: datetime) -> dict:
        if _G is not None:
            r = _G.fomc_blackout(now)
            return {"blocked": not bool(r), "reason": r.get("reason", "")}
        return FB.fomc_blackout(now)

    @staticmethod
    def month_end_half(now: datetime) -> dict:
        r = _G.month_end_half(now) if _G is not None else FB.month_end_half(now)
        return {"factor": float(r.get("factor", 1.0)), "reason": r.get("reason", "") if float(r.get("factor", 1.0)) < 1.0 else ""}

    @staticmethod
    def one_expression_per_view(cand: dict, others: List[dict]) -> dict:
        if _G is not None:
            new = {"ticket_id": cand["cid"], "symbol": cand.get("symbol"), "direction": _bias(cand.get("direction", "long"))}
            opn = [{"ticket_id": o["cid"], "symbol": o["symbol"], "direction": _bias(o["direction"]), "status": "open"} for o in others]
            r = _G.one_expression_per_view(opn, new)
            return {"ok": bool(r), "reason": r.get("reason", "")}
        return FB.one_expression_per_view(cand, others)

    @staticmethod
    def expected_move_gate(breakeven_move, remaining_em, trend: bool) -> dict:
        if _G is not None:
            r = _G.expected_move_gate(breakeven_move, remaining_em, trend)
            return {"ok": bool(r), "reason": r.get("reason", "")}
        if breakeven_move is None or not remaining_em:
            return {"ok": False, "reason": "expected move unavailable"}
        ok = breakeven_move <= 0.70 * remaining_em or trend
        return {"ok": ok, "reason": "" if ok else "breakeven needs more than 0.70 x the expected move"}

    @staticmethod
    def premium_stop_gate(premium_move, stop_distance) -> dict:
        if _G is not None:
            r = _G.premium_stop_gate(premium_move, stop_distance)
            return {"ok": bool(r), "reason": r.get("reason", "")}
        if premium_move is None or not stop_distance:
            return {"ok": False, "reason": "premium stop or underlying stop distance unknown"}
        ok = premium_move / stop_distance >= 0.60
        return {"ok": ok, "reason": "" if ok else "premium stop too tight versus the chart stop"}


class FL:
    @staticmethod
    def log_fill(path: str, cid: str, legs: List[dict], **kw: Any) -> None:
        if _F is not None:
            _F.log_fill(path, cid, legs, **kw)
            return
        FB.log_fill(path, {"ticket_id": cid, "legs": legs, **{k: v for k, v in kw.items() if k != "now"},
                           "ts_ct": (kw.get("now") or datetime.now(CT)).isoformat(timespec="seconds")})


def quote_epoch(v: Any) -> Optional[float]:
    """A quote's timestamp as epoch seconds: an RFC 3339 string (nanosecond fractions allowed) or a number. None if unreadable."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = re.sub(r"(\.\d{6})\d+", r"\1", str(v).strip().replace("Z", "+00:00"))
        d = datetime.fromisoformat(s)
        return (d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d).timestamp()
    except Exception:
        return None


def quote_age_refusal(occ: str, q: Optional[dict], now: datetime, max_age: float = QUOTE_MAX_AGE_SEC) -> Optional[str]:
    """FAIL CLOSED on option-quote age: a quote with no readable timestamp, or one more than max_age seconds away from now,
    blocks arming. Returns a plain reason, or None when the quote is fresh."""
    ts = quote_epoch((q or {}).get("ts"))
    if ts is None:
        return "an option quote has no timestamp, so its age cannot be checked"
    age = now.timestamp() - ts
    if abs(age) > max_age:
        return f"an option quote is {int(abs(age))} seconds {'old' if age > 0 else 'ahead of the clock'} (limit {int(max_age)} seconds)"
    return None


def next_td(d: date, n: int = 1) -> date:
    """n NYSE trading days after d (holidays from scripts/_verticals.py when present)."""
    out = d
    while n > 0:
        out += timedelta(days=1)
        ok = _V.is_trading_day(out) if _V is not None else out.weekday() < 5
        if ok:
            n -= 1
    return out


def prev_td(d: date, n: int = 1) -> date:
    out = d
    while n > 0:
        out -= timedelta(days=1)
        ok = _V.is_trading_day(out) if _V is not None else out.weekday() < 5
        if ok:
            n -= 1
    return out


REQUIRED_FACTOR_WORDS = {
    "rvol_x_trend": "relative volume is unavailable (a required part of the composite; never treated as neutral)",
    "vwap_slope_30m": "under 30 minutes of bars, so the composite is not ready",
}


def years_to_expiry(now: datetime, expiry: str) -> float:
    if _F is not None:
        return float(_F.years_to_expiry(now, expiry))
    d = date.fromisoformat(expiry)
    close = datetime(d.year, d.month, d.day, 15, 0, tzinfo=CT)
    return max((close - now).total_seconds(), 60.0) / (365.0 * 86400)


def _bs(S: float, K: float, T: float, sig: float, call: bool) -> float:
    if T <= 1e-9 or sig <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    d1 = (math.log(S / K) + 0.5 * sig * sig * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    return S * n(d1) - K * n(d2) if call else K * n(-d2) - S * n(-d1)


def implied_vol(price: float, S: float, K: float, T: float, call: bool) -> Optional[float]:
    if _F is not None:
        return _F.implied_vol(price, S, K, T, call)
    lo, hi = 1e-4, 5.0
    if not (_bs(S, K, T, lo, call) <= price <= _bs(S, K, T, hi, call)):
        return None
    for _ in range(80):
        m = (lo + hi) / 2
        if _bs(S, K, T, m, call) < price:
            lo = m
        else:
            hi = m
    return (lo + hi) / 2


def stop_move(plan: dict, spot: float, value: float, stop_value: float, T: float, iv: float) -> Optional[float]:
    """Adverse underlying move ($) that takes the position's model value down to stop_value (constant IV)."""
    call = plan["right"] == "C"
    if plan["structure"] == "vertical" and _G is not None:
        spec = {"direction": _vdir(plan["right"]), "long": {"strike": plan["legs"][0]["strike"]}, "short": {"strike": plan["legs"][1]["strike"]}}
        return _G.vertical_stop_underlying_move(spec, spot, stop_value, iv * 100.0, T)
    ks = [float(l["strike"]) for l in plan["legs"]]

    def val(S):
        v = _bs(S, ks[0], T, iv, call)
        return v - _bs(S, ks[1], T, iv, call) if len(ks) == 2 else v
    sgn = -1.0 if call else 1.0
    if val(spot) <= stop_value:
        return 0.0
    lo, hi = 0.0, spot * 0.2
    if val(spot + sgn * hi) > stop_value:
        return None
    for _ in range(80):
        m = (lo + hi) / 2
        if val(spot + sgn * m) <= stop_value:
            hi = m
        else:
            lo = m
    return hi


def hm(d: datetime):
    d = d.astimezone(CT)
    return d.hour, d.minute


def at(day: date, h: int, m: int) -> datetime:
    return datetime(day.year, day.month, day.day, h, m, tzinfo=CT)


def _k(k: float) -> str:
    return str(int(k)) if float(k) == int(k) else f"{k:g}"


def occ_label(o: str) -> str:
    p = TI.parse_occ(o)
    if not p:
        return "contract"
    d = date.fromisoformat(p["expiry"])
    return f"{p['underlying']} {d.strftime('%b')} {d.day} $" + _k(p["strike"]) + (" Call" if p["right"] == "C" else " Put")


def plan_label(plan: dict) -> str:
    if not plan:
        return ""
    if plan.get("structure") == "vertical":
        a, b = plan["legs"][0], plan["legs"][1]
        d = date.fromisoformat(plan["expiry"])
        kind = "Call" if plan["right"] == "C" else "Put"
        return f"{plan['underlying']} {d.strftime('%b')} {d.day} $" + _k(a["strike"]) + "/$" + _k(b["strike"]) + f" {kind} debit spread"
    return occ_label(plan["legs"][0]["occ"]) if plan.get("legs") else ""


# ---------------------------------------------------------------- live broker (paper host only)
class PaperBroker:
    """request(method, path, params, body) bound to the Alpaca PAPER host. Refuses anything else."""

    def __init__(self):
        import pod_engine as pe
        self.pe = pe
        host = pe.ALPACA_PAPER_HOST
        if not PM.is_paper_context(host) or "paper-api" not in host:
            raise SystemExit("refusing to run: broker host is not the Alpaca paper host")
        self.host = host

    def request(self, method, path, params=None, body=None):
        return self.pe.alpaca_request(method, self.host, path, params=params, body=body)


# ---------------------------------------------------------------- live market data
class LiveData:
    """Alpaca IEX bars + indicative option snapshots (read-only data host), Cboe / SqueezeMetrics regime inputs,
    gamma monitor walls (SPY: latest.json summary; IWM: pod/market_data/gamma/IWM/engine_feed.json)."""

    def __init__(self, session: date, root: Path = ROOT):
        import pod_engine as pe
        self.pe = pe; self.session = session; self.root = root
        self.reg = RI.RegimeSource()
        self._cache: Dict[Any, Any] = {}

    def _get(self, path, params):
        return self.pe.alpaca_request("GET", self.pe.ALPACA_DATA_HOST, path, params=params)

    def bars(self, sym: str, tf: str, now: datetime) -> List[dict]:
        key = ("bars", sym, tf, int(now.timestamp() // 15))
        if key in self._cache:
            return self._cache[key]
        start = at(self.session, 8, 30).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out, tok = [], None
        for _ in range(5):
            p = {"timeframe": tf, "feed": "iex", "start": start, "limit": 1000}
            if tok:
                p["page_token"] = tok
            j = self._get(f"/v2/stocks/{sym}/bars", p) or {}
            out += j.get("bars") or []
            tok = j.get("next_page_token")
            if not tok:
                break
        secs = 300 if tf == "5Min" else 60
        done = []
        for b in out:
            if C.bar_start(b).timestamp() + secs <= now.timestamp():
                b = dict(b); b["tf"] = 5 if secs == 300 else 1
                done.append(b)
        for k in [k for k in self._cache if isinstance(k, tuple) and k[0] == "bars" and k[1:3] == (sym, tf)]:
            self._cache.pop(k, None)
        self._cache[key] = done
        return done

    def quotes(self, occs: List[str], now: datetime) -> Dict[str, dict]:
        if not occs:
            return {}
        j = self._get("/v1beta1/options/snapshots", {"symbols": ",".join(occs), "feed": "indicative"}) or {}
        out = {}
        for o, v in (j.get("snapshots") or {}).items():
            q = v.get("latestQuote") or {}
            bp, ap_ = q.get("bp"), q.get("ap")
            if bp is None or ap_ is None or ap_ <= 0:
                continue
            g = v.get("greeks") or {}
            out[o] = {"bid": bp, "ask": ap_, "mid": round((bp + ap_) / 2, 4), "iv": v.get("impliedVolatility"),
                      "ts": quote_epoch(q.get("t")),
                      "delta": g.get("delta"), "gamma": g.get("gamma"), "theta": g.get("theta"), "vega": g.get("vega"),
                      "source": "indicative quote"}
        return out

    def _gamma_file(self, sym: str) -> Path:
        return (self.root / "latest.json") if sym == "SPY" else (self.root / "pod" / "market_data" / "gamma" / sym / "engine_feed.json")

    def walls(self, sym: str, now: datetime) -> Optional[dict]:
        try:
            j = json.loads(self._gamma_file(sym).read_text())
        except Exception:
            return None
        s = j.get("summary") or {}
        ts = s.get("timestamp_ct") or j.get("timestamp_ct")
        try:
            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(CT)
        except Exception:
            return None
        if d.date() != self.session:
            return None                    # yesterday's walls are not today's walls
        return {"call_wall": s.get("call_wall_0dte"), "put_wall": s.get("put_wall_0dte"), "zero_gamma": s.get("zero_gamma_0dte"),
                "call_wall_45d": s.get("call_wall_45d"), "put_wall_45d": s.get("put_wall_45d"),
                "asof_ct": d.isoformat(timespec="seconds"), "source": f"{sym} gamma monitor"}

    cache_dir: Optional[Path] = None

    def slot_curves(self, sym: str) -> Optional[List[dict]]:
        """Time-of-day volume curves from the 20 complete IEX sessions BEFORE today (same feed as today's bars; never from a
        file that may already contain today). Cached for the day (and on disk, so a restart reuses the same curve).
        None = unavailable: the composite then refuses (relative volume is a required factor)."""
        k = ("curve", sym)
        if k in self._cache:
            return self._cache[k]
        f = (self.cache_dir / f"slot_curves_{sym}.json") if self.cache_dir else None
        try:
            if f and f.exists():
                j = json.loads(f.read_text())
                if j.get("session") == self.session.isoformat() and j.get("curves"):
                    self._cache[k] = j["curves"]
                    return j["curves"]
        except Exception:
            pass
        curves = None
        try:
            start = (self.session - timedelta(days=45)).isoformat() + "T00:00:00Z"
            end = at(self.session, 8, 30).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            out, tok = [], None
            for _ in range(6):
                p = {"timeframe": "5Min", "feed": "iex", "start": start, "end": end, "limit": 10000}
                if tok:
                    p["page_token"] = tok
                j = self._get(f"/v2/stocks/{sym}/bars", p) or {}
                out += j.get("bars") or []
                tok = j.get("next_page_token")
                if not tok:
                    break
            curves = C.slot_curves_from_bars(out, self.session)
        except Exception:
            curves = None
        if curves:
            self._cache[k] = curves
            if f:
                try:
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(json.dumps({"session": self.session.isoformat(), "curves": curves}))
                except OSError:
                    pass
        return curves

    def squeeze(self) -> Optional[dict]:
        return self.reg.squeeze(self.session)

    def vol_term(self, now: datetime) -> Optional[dict]:
        k = ("term", int(now.timestamp() // 300))
        if k not in self._cache:
            self._cache[k] = self.reg.term_now(self.session)
        return self._cache[k]

    def prior_close(self, sym: str) -> Optional[float]:
        k = ("pc", sym)
        if k not in self._cache:
            start = (self.session - timedelta(days=10)).isoformat()
            j = self._get(f"/v2/stocks/{sym}/bars", {"timeframe": "1Day", "feed": "iex", "start": start, "limit": 20}) or {}
            prev = [b for b in (j.get("bars") or []) if C.bar_start(b).astimezone(CT).date() < self.session]
            self._cache[k] = float(prev[-1]["c"]) if prev else None
        return self._cache[k]

    def iv_prior(self, sym: str) -> Optional[float]:
        return self.reg.prior("VIX" if sym == "SPY" else "RVX", self.session)

    def tickets(self, now: datetime) -> List[dict]:
        return S.load_tickets(str(self.root), self.session)


# ---------------------------------------------------------------- the runner
def exit_proceeds(pos: dict, exit_net: float, reason: str = "") -> float:
    """Value received per spread (or contract) when a position is closed, in the same sign convention as entry_net.

    Alpaca reports a multi-leg order that RECEIVES a net credit as a negative filled_avg_price (mleg convention:
    positive = net debit paid, negative = net credit received). Closing a debit vertical receives a credit, so the
    exit fill arrives negative (Dec 16 2026: IWM -0.95, SPY -3.01) while entry_net is the positive debit paid.
    For a debit vertical (entry_net > 0) a negative exit is that credit: the proceeds are its magnitude.
    Positive exit values (replay fake broker, spread marks, single-leg sale prices) are already the proceeds.
    Kept as signed: credit structures (entry_net < 0, signed exit minus entry is correct) and the lone-short
    buy-back, which books an approximate spread value (long mid minus buy-back price) that can be negative as a loss.
    """
    x = float(exit_net)
    if (pos.get("plan") or {}).get("structure") != "vertical":
        return x
    if "lone short leg" in (reason or ""):
        return x
    try:
        entry = float(pos.get("entry_net"))
    except (TypeError, ValueError):
        return x
    if x < 0 and entry > 0:
        return -x
    return x


class DailyPaperRunner:
    def __init__(self, session: date, data: Any, broker: Any, *, run_dir: Path, track_path: Path,
                 wake: Optional[Callable[[dict], dict]] = None, root: Path = ROOT, echo: bool = True,
                 wait_fill_sec: float = 30.0, sleep: Callable[[float], None] = time.sleep, mode: str = "live",
                 session_close_ct: Optional[Tuple[int, int]] = None):
        self.session = session; self.data = data; self.broker = broker
        self.run_dir = Path(run_dir); self.run_dir.mkdir(parents=True, exist_ok=True)
        self.track_path = Path(track_path); self.root = Path(root); self.echo = echo
        self.wait_fill_sec = wait_fill_sec; self.sleep = sleep; self.mode = mode
        self.ledger = TI.TerminalLedger(self.run_dir / "ticket_terminal.jsonl")
        self.state_path = self.run_dir / "state.json"
        self.log_path = self.run_dir / "log.jsonl"
        self.wake_fn = wake or self._wake_default
        self.sched = build_session_schedule(session, close_ct=session_close_ct or SESSION_END)
        self.now = at(session, *self.sched["open_ct"])
        self.run_start_ts = 0.0
        self.ctx: Dict[str, dict] = {}
        self.st = self._load_state()

    # ------------------------------------------------------------ state / log
    def _load_state(self) -> dict:
        base = {"session": self.session.isoformat(), "checkpoints_done": [], "armed": {}, "positions": [], "closed": [],
                "entries": 0, "last_bar": {}, "signals": {}, "touched": [], "wake_sigs": [], "zone": {},
                "kill_seen": False, "scorings": [], "run_starts": [], "regime_last": None}
        try:
            st = json.loads(self.state_path.read_text())
            if st.get("session") == self.session.isoformat():
                base.update(st)
        except FileNotFoundError:
            pass
        except Exception as e:
            raise SystemExit(f"state file unreadable, refusing to start (fail closed): {e}")
        return base

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=1, default=str))
        os.replace(tmp, self.state_path)

    def log(self, ev: str, **k: Any) -> None:
        rec = {"ev": ev, "ts_ct": self.now.isoformat(timespec="seconds"), **k}
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        if self.echo:
            print(json.dumps(rec, default=str)[:400], flush=True)

    def req(self, method, path, params=None, body=None):
        return self.broker.request(method, path, params=params, body=body)

    # ------------------------------------------------------------ restart safety
    def start(self, now: datetime) -> None:
        self.now = now
        self.run_start_ts = now.timestamp()
        restart = bool(self.st["run_starts"])
        self.st["run_starts"].append(now.isoformat(timespec="seconds"))
        self.log("RUNNER_START", mode=self.mode, modules=IMPL, restart=restart,
                 armed=list(self.st["armed"]), open_positions=len(self.st["positions"]))
        self.adopt_own_positions(now, "startup")
        # a disarm / kill / invalidation that happened while no process was watching is rebuilt from today's own bars
        for sym in SYMBOLS:
            bars5 = self._bars5(sym, now)
            for cand in list(self.st["armed"].values()):
                if cand["symbol"] == sym:
                    self._history_check(cand, bars5, now, after_ts=cand.get("armed_ts"))
        self.save()

    def _history_check(self, cand: dict, bars5: List[dict], now: datetime, after_ts: Optional[float]) -> bool:
        """True when the candidate is (now) terminal / unarmed because of a completed bar the runner may have missed."""
        cid = cand["cid"]
        if self.ledger.is_terminal(cid):
            self.st["armed"].pop(cid, None)
            return True
        trig = cand.get("trigger") or {}
        z = trig.get("zone") or {}
        if trig.get("kind") == "zone_close":
            if z.get("dir") == "up" and z.get("disarm_below") is not None:
                hit = TI.history_disarm(bars5, after_ts=after_ts, now_ts=now.timestamp(), below=z["disarm_below"])
                if hit:
                    TI.mark_disarmed(self.ledger, cid, f"5m close {hit['close']:g} below disarm level {hit['level']:g}",
                                     self.log, close=hit["close"], level=hit["level"], bar_t=hit["bar"].get("t"), source="history")
                    self.st["armed"].pop(cid, None)
                    return True
            if z.get("dir") == "down" and z.get("kill_above") is not None:
                hit = TI.history_disarm(bars5, after_ts=after_ts, now_ts=now.timestamp(), above=z["kill_above"])
                if hit:
                    self.ledger.mark(cid, "skipped", f"5m close {hit['close']:g} above kill level {hit['level']:g}")
                    self.log("TICKET_SKIPPED_KILL_LEVEL", tid=cid, close=hit["close"], level=hit["level"], source="history")
                    self.st["armed"].pop(cid, None)
                    return True
        inv = cand.get("invalidate")
        if cid in self.st["armed"] and inv and after_ts is not None:
            kw = {"below": inv["level"]} if inv["op"] == "<" else {"above": inv["level"]}
            hit = TI.history_disarm(bars5, after_ts=after_ts, now_ts=now.timestamp(), **kw)
            if hit:
                if cand["source"] == "ticket":
                    TI.expire_ticket(self.ledger, cid, f"invalidated before entry: 5m close {hit['close']:g} through {hit['level']:g}", self.log)
                else:
                    self.log("CANDIDATE_UNARMED", cid=cid, reason=f"5m close {hit['close']:g} through its stop level before entry")
                self.st["armed"].pop(cid, None)
                return True
        return False

    # ------------------------------------------------------------ market context
    def _bars5(self, sym: str, now: datetime) -> List[dict]:
        b = self.data.bars(sym, "5Min", now) or []
        return [x for x in C.session_bars(b, self.session) if TI.bar_complete(x, now.timestamp())]

    def _bars1(self, sym: str, now: datetime) -> List[dict]:
        b = self.data.bars(sym, "1Min", now) or []
        return [x for x in C.session_bars(b, self.session) if C.bar_start(x).timestamp() + 60 <= now.timestamp()]

    def _context(self, sym: str, now: datetime, full: bool) -> dict:
        """Everything for ONE symbol from that symbol's own feeds (per-symbol routing)."""
        b1 = self._bars1(sym, now); b5 = self._bars5(sym, now)
        pc, iv = self.data.prior_close(sym), self.data.iv_prior(sym)
        em_iv = C.em_from_iv(pc, iv)
        rv = C.rvol_from_curve(b1 or b5, self.data.slot_curves(sym))
        comp = C.compute(sym, b1 if b1 else b5, em_iv, rvol_cum=rv, now=now)
        ctx = {"symbol": sym, "bars5": b5, "comp": comp, "em_iv": em_iv, "prior_close": pc, "iv_prior": iv,
               "iv_source": "VIX prior close" if sym == "SPY" else "RVX prior close"}
        if b5:
            ctx["open"] = float(b5[0]["o"]); ctx["price"] = float(b5[-1]["c"])
        if full:
            try:
                ctx["walls"] = self.data.walls(sym, now)         # LOG-ONLY: a failure or a missing wall never blocks anything
            except Exception:
                ctx["walls"] = None
            # the day's expected move is fixed at its first successful read (1.25 x ATM straddle) so the boundary
            # levels do not wander and re-fire touch events every scoring
            fixed = (self.st.setdefault("em_fixed", {})).get(sym)
            if not fixed:
                fixed = self._straddle_em(sym, ctx.get("price"), now)
                if fixed:
                    fixed["fixed_ct"] = now.isoformat(timespec="seconds")
                    self.st["em_fixed"][sym] = fixed
            ctx["em"] = fixed
            ctx["em_bounds"] = RI.em_bounds(ctx["open"], fixed["em"]) if ctx.get("open") and fixed else None
        else:
            old = self.ctx.get(sym) or {}
            for k in ("walls", "em", "em_bounds"):
                ctx[k] = old.get(k)
        return ctx

    def _straddle_em(self, sym: str, spot: Optional[float], now: datetime) -> Optional[dict]:
        if not spot:
            return None
        k = float(round(spot))
        for exp in (self.session, next_td(self.session)):
            c, p = FB.occ(sym, exp, "C", k), FB.occ(sym, exp, "P", k)
            try:
                q = self.data.quotes([c, p], now) or {}
            except Exception:
                q = {}
            em = RI.straddle_em((q.get(c) or {}).get("mid"), (q.get(p) or {}).get("mid"))
            if em:
                return {"em": em, "expiry": exp.isoformat(), "strike": k, "source": "1.25 x ATM straddle"}
        return None

    def _regime(self, now: datetime) -> dict:
        return {"gamma": self.data.squeeze(), "vol_term": self.data.vol_term(now)}

    # ------------------------------------------------------------ events between checkpoints
    def _signal_state(self, regime: dict) -> dict:
        sig = {"gamma": (regime.get("gamma") or {}).get("sign"),
               "vol": None if not regime.get("vol_term") else (regime["vol_term"]["ratio"] > 1.0)}
        for sym in SYMBOLS:
            x = ((self.ctx.get(sym) or {}).get("comp") or {}).get("composite")
            sig["comp_" + sym] = None if x is None else (1 if x >= COMPOSITE_EVENT else (-1 if x <= -COMPOSITE_EVENT else 0))
        return sig

    def _level_touches(self, sym: str, new_bars: List[dict]) -> List[str]:
        c = self.ctx.get(sym) or {}
        lv = {}
        # walls / zero gamma are LOG-ONLY (CIO firewall policy): they never trigger a re-score. Expected-move edges do.
        eb = c.get("em_bounds")
        if eb:
            lv["upper expected-move edge"] = eb["upper"]; lv["lower expected-move edge"] = eb["lower"]
        out = []
        for b in new_bars:
            for name, v in lv.items():
                key = f"{sym}|{name}|{v:.2f}"
                if key in self.st["touched"]:
                    continue
                if float(b["l"]) <= v <= float(b["h"]):
                    self.st["touched"].append(key)
                    out.append(f"{sym} touched the {name} {v:g}")
        return out

    def _new_tickets(self, now: datetime) -> List[str]:
        """Tactician tickets issued since the last look (a new ticket file is scored without waiting for a checkpoint)."""
        try:
            ts = self.data.tickets(now)
        except Exception:
            return []
        seen = self.st.setdefault("tickets_seen", [])
        out = []
        for t in ts:
            iss = t.get("issued")
            if (iss is None or iss <= now) and t["cid"] not in seen:
                seen.append(t["cid"]); out.append(t["cid"])
        return out

    def detect_events(self, regime: dict, new_bars: Dict[str, List[dict]], now: Optional[datetime] = None) -> List[str]:
        sig = self._signal_state(regime)
        old = self.st.get("signals") or {}
        ev = []
        nt = self._new_tickets(now) if now is not None else []
        if nt:
            ev.append("new Tactician ticket " + ", ".join(nt))
        if old:
            if old.get("gamma") and sig["gamma"] and old["gamma"] != sig["gamma"]:
                ev.append(f"gamma regime flipped to {sig['gamma']}")
            if old.get("vol") is not None and sig["vol"] is not None and old["vol"] != sig["vol"]:
                ev.append("VIX crossed " + ("above" if sig["vol"] else "below") + " VIX3M")
            for sym in SYMBOLS:
                a, b = old.get("comp_" + sym), sig.get("comp_" + sym)
                if a is not None and b is not None and a != b:
                    ev.append(f"{sym} composite crossed " + ("+0.89" if (b or a) > 0 else "-0.89"))
        for sym, bars in new_bars.items():
            ev += self._level_touches(sym, bars)
        self.st["signals"] = sig
        return ev

    # ------------------------------------------------------------ scoring
    def due_checkpoint(self, now: datetime) -> Optional[str]:
        """Latest checkpoint whose time has passed and that has not run (a late start runs only the latest one)."""
        due = [c for c in self.sched["checkpoints"] if hm(now) >= tuple(int(x) for x in c.split(":"))]
        if not due or due[-1] in self.st["checkpoints_done"]:
            return None
        return due[-1]

    def _others(self, cid: str) -> List[dict]:
        out = [{"cid": p["cid"], "symbol": p["symbol"], "direction": p["direction"]} for p in self.st["positions"]]
        out += [{"cid": a["cid"], "symbol": a["symbol"], "direction": a["direction"]} for a in self.st["armed"].values()]
        return [o for o in out if o["cid"] != cid]

    def evaluate(self, cand: dict, regime: dict, now: datetime) -> dict:
        """All gates for one candidate. Returns {ok, reasons[], flags[], qty_cap, size_factor, plan}."""
        R: List[str] = []; flags: List[str] = []; qty_cap = None
        sym = cand.get("symbol")
        cid = cand["cid"]
        if self.ledger.is_terminal(cid):
            rec = self.ledger.get(cid) or {}
            return {"ok": False, "reasons": [f"finished ({rec.get('state')}): {rec.get('reason', '')}"[:200]], "flags": [], "terminal": True}
        if cand.get("no_fit"):
            return {"ok": False, "reasons": ["does not fit: " + cand["no_fit"]], "flags": [], "terminal": True}
        if sym not in SYMBOLS:
            return {"ok": False, "reasons": [f"{sym} is not in the paper universe"], "flags": []}
        ctx = self.ctx.get(sym) or {}
        comp = ctx.get("comp") or {}
        R += self._input_refusals(sym, ctx, comp, regime, now)
        dte = int(cand.get("dte") if cand.get("dte") is not None else 1)
        if dte < 0:
            return {"ok": False, "reasons": ["contract already expired"], "flags": [], "terminal": True}
        tg = G.time_gate(now, dte == 0)
        if not tg["ok"]:
            R.append(tg["reason"])
        elif hm(now) >= self.sched["no_new_risk"]:
            R.append(f"No new entries at/after {_hm_fmt_12h(self.sched['no_new_risk'])} CT (early close).")
        fo = G.fomc_blackout(now)
        if fo.get("blocked"):
            R.append(fo["reason"])
        sg = G.structure_gate({**cand, "structure": cand.get("structure") or "vertical"},
                              comp.get("composite"), bool(comp.get("trend_confirmed")), now, dte)
        if not sg["ok"]:
            R.append(sg["reason"] + (" (tickets are never converted to another structure)" if cand["source"] == "ticket" else ""))
        elif cand.get("source") == "strategy" and sg.get("structure") == "single":
            _cx = comp.get("composite")
            if _cx is None or abs(float(_cx)) < C.TRADE_CUT - 1e-12 or not bool(comp.get("trend_confirmed")):
                R.append(f"strategy single-leg requires TRADE grade (|composite| >= {C.TRADE_CUT:.2f}) with confirmed trend")
        # gamma regime overlays (SqueezeMetrics prior-day GEX; our GEX is levels only)
        gsign = (regime.get("gamma") or {}).get("sign")
        if gsign is None:
            flags.append("gamma regime unavailable")
        elif gsign == "negative" and cand.get("fade"):
            qty_cap = 1; flags.append("negative gamma: fades capped at 1 contract")
        # vetoes (paper: flag + 1-contract cap; spec 3.3)
        x = comp.get("composite")
        if x is not None and abs(x) >= C.LEAN_CUT and (1 if cand["direction"] == "long" else -1) != (1 if x > 0 else -1):
            qty_cap = 1; flags.append("opposes a strong composite: 1 contract")
        vz = (comp.get("factors") or {}).get("vwap_z")
        if cand.get("fade") and vz is not None and abs(vz) >= 2:
            qty_cap = 1; flags.append("fades a 2-sigma VWAP move: 1 contract")
        oe = G.one_expression_per_view(cand, self._others(cid))
        if not oe["ok"]:
            R.append(oe["reason"])
        if self.st["entries"] >= MAX_ENTRIES:
            R.append(f"daily entry cap of {MAX_ENTRIES} reached")
        me = G.month_end_half(now)
        factor = float(me.get("factor", 1.0))
        if factor < 1.0:
            flags.append(me.get("reason") or "month-end half size")
        plan = None
        if not R:
            plan, why = self._plan(cand, sg["structure"], ctx, now)
            if plan is None:
                R.append(why)
            else:
                R += self._price_gates(cand, plan, ctx, comp, now)
        return {"ok": not R, "reasons": R, "flags": flags, "qty_cap": qty_cap, "size_factor": factor, "plan": plan,
                "structure": sg.get("structure")}

    def _input_refusals(self, sym: str, ctx: dict, comp: dict, regime: dict, now: datetime) -> List[str]:
        """FAIL CLOSED: a missing, stale or look-ahead-refused required input blocks arming (plain reason), it is never
        treated as neutral. Required: fresh bars, the 8-factor composite (incl. relative volume), SqueezeMetrics prior-day
        GEX (fresh), VIX / VIX3M, the straddle expected move; option quotes are checked when the contract is priced.
        By design NOT required: breadth, NYSE TICK, cumulative delta (not composite inputs) and WALLS (log-only, CIO
        firewall policy Dec 15: a missing wall never blocks, is never an entry reason, filter or exit target)."""
        out: List[str] = []
        b5 = ctx.get("bars5") or []
        if not b5:
            out.append(f"{sym} price bars are unavailable")
        else:
            age = now.timestamp() - (C.bar_start(b5[-1]).timestamp() + 300)
            if age > STALE_BAR_SEC:
                out.append(f"{sym} price data is stale (newest 5-minute bar closed {int(age // 60)} minutes ago)")
        if comp.get("composite") is None:
            out.append(f"{sym} composite unavailable ({comp.get('reason') or 'no bars'})")
        for k in comp.get("required_unavailable") or []:
            out.append(f"{sym} " + REQUIRED_FACTOR_WORDS.get(k, f"required factor {k} is unavailable"))
        g = regime.get("gamma")
        if not g:
            out.append("SqueezeMetrics prior-day gamma is unavailable")
        else:
            want = prev_td(self.session).isoformat()
            if str(g.get("date")) < want:
                out.append(f"SqueezeMetrics gamma is stale (latest {g.get('date')}, need {want})")
        if not regime.get("vol_term"):
            out.append("VIX / VIX3M is unavailable")
        if not ctx.get("em"):
            out.append(f"{sym} expected move is unavailable (no at-the-money straddle quote)")
        return out

    def _plan(self, cand: dict, structure: str, ctx: dict, now: datetime):
        """Fix the exact contract(s) at arming time. Tickets keep their own contract; nothing is ever re-struck later."""
        if cand.get("plan"):
            return cand["plan"], ""                      # already armed: the plan never changes
        sym = cand["symbol"]
        if cand["source"] == "ticket":
            c = cand["contract"]
            exp = date.fromisoformat(c["expiry"])
            if cand.get("structure") == "vertical" and cand.get("legs"):
                legs = cand["legs"]
                try:
                    plan = V.build_vertical(sym, exp, cand["right"], float(legs[0]["strike"]), float(legs[1]["strike"]))
                except Exception as e:
                    return None, f"ticket spread legs not usable: {e}"
            else:
                plan = {"structure": "single", "underlying": sym, "expiry": c["expiry"], "right": c["right"],
                        "legs": [{"occ": FB.occ(sym, exp, c["right"], c["strike"]), "strike": c["strike"], "side": "buy"}]}
        else:
            px = ctx.get("price")
            if not px:
                return None, "no price"
            exp = self.session if int(cand.get("dte") or 0) == 0 else next_td(self.session, int(cand["dte"]))
            lk = float(round(px))                         # listed strike nearest spot (SPY / IWM list $1 strikes)
            if structure == "single":
                occ = FB.occ(sym, exp, cand["right"], lk)
                plan = {"structure": "single", "underlying": sym, "expiry": exp.isoformat(), "right": cand["right"],
                        "legs": [{"occ": occ, "strike": lk, "side": "buy"}]}
            else:
                plan, tried = None, []
                for w in V.widths(sym):                   # preferred width first (SPY 5/4/3, IWM 2/1)
                    sk = lk + w if cand["right"] == "C" else lk - w
                    p_ = V.build_vertical(sym, exp, cand["right"], lk, sk)
                    try:
                        q_ = self.data.quotes([l["occ"] for l in p_["legs"]], now) or {}
                    except Exception:
                        q_ = {}
                    if all(l["occ"] in q_ for l in p_["legs"]):
                        plan = p_
                        break
                    tried.append(f"{w:g}")
                if plan is None:
                    return None, "no quoted spread at the allowed widths"
        try:
            q = self.data.quotes([l["occ"] for l in plan["legs"]], now) or {}
        except Exception:
            q = {}
        if any(l["occ"] not in q for l in plan["legs"]):
            return None, "no option quote for the contract"
        if plan["structure"] == "single":
            lq = q[plan["legs"][0]["occ"]] or {}
            bp, ap = lq.get("bid"), lq.get("ask")
            if ap is not None and float(ap) <= 0:
                return None, "single-leg ask quote is non-positive"
            if bp is not None and float(bp) < 0:
                return None, "single-leg bid quote is negative"
            if bp is not None and ap is not None and float(bp) > float(ap) + 1e-9:
                return None, "single-leg quote is crossed (bid > ask)"
        net = self._value(plan, q)
        if not net or net <= 0:
            return None, "no positive net debit"
        if V.worst_case(net, 1) > PER_TICKET_CAP:
            return None, "one contract would risk $" + f"{V.worst_case(net, 1):.0f}, above the 550 dollar cap"
        if plan["structure"] == "vertical":
            spec = V.spec(plan, 1, q, cand["cid"])
            if not spec.get("ok"):
                return None, "; ".join(spec.get("reasons") or ["spread fails the vertical checks"])
        plan["net_at_arm"] = net
        return plan, ""

    def _price_gates(self, cand: dict, plan: dict, ctx: dict, comp: dict, now: datetime) -> List[str]:
        """Expected-move and premium-stop gates on the exact contract(s), same inputs as the RTH engine:
        EM = 1.25 x the ATM straddle of the plan's own expiry; premium stop = the v2 catastrophe value (-60%)."""
        out: List[str] = []
        spot = ctx.get("price")
        trend = bool(comp.get("trend_confirmed"))
        try:
            q = self.data.quotes([l["occ"] for l in plan["legs"]], now) or {}
        except Exception:
            q = {}
        net = self._value(plan, q)
        if not spot or net is None:
            return ["price or option quote unavailable for the price gates"]
        lo = plan["legs"][0]; call = plan["right"] == "C"; kl = float(lo["strike"])
        exp = date.fromisoformat(plan["expiry"])
        other = FB.occ(plan["underlying"], exp, "P" if call else "C", kl)
        try:
            oq = (self.data.quotes([other], now) or {}).get(other)
        except Exception:
            oq = None
        # Quote age fails closed (CIO tightening, Dec 15): every quote used to arm (each leg, and the straddle's other side)
        # must be at most QUOTE_MAX_AGE_SEC old. Block arming and log it; nothing else about the gates changes.
        for _o, _qq in [(l["occ"], q.get(l["occ"])) for l in plan["legs"]] + ([(other, oq)] if oq else []):
            _why = quote_age_refusal(_o, _qq, now)
            if _why:
                self.log("ARMING_BLOCKED_STALE_QUOTE", cid=cand.get("cid"), occ=_o, reason=_why, limit_sec=QUOTE_MAX_AGE_SEC)
                return [_why + "; not armed"]
        em = RI.straddle_em((q.get(lo["occ"]) or {}).get("mid"), (oq or {}).get("mid"))
        be = (kl + net - spot) if call else (spot - (kl - net))
        g = G.expected_move_gate(max(be, 0.0), em, trend)
        if not g["ok"]:
            out.append("expected move: " + g["reason"])
        inv = cand.get("invalidate")
        T = years_to_expiry(now, plan["expiry"])
        lmid = (q.get(lo["occ"]) or {}).get("iv")
        iv = lmid if lmid else implied_vol(float((q.get(lo["occ"]) or {}).get("mid") or 0), spot, kl, T, call)
        mv = stop_move(plan, spot, net, CATA_RATIO * net, T, iv) if (iv and net) else None
        ps = G.premium_stop_gate(mv, abs(spot - float(inv["level"])) if inv else None)
        if not ps["ok"]:
            out.append("premium stop: " + ps["reason"])
        return out

    def score(self, now: datetime, label: str, hhmm: str, regime: dict) -> dict:
        for sym in SYMBOLS:
            self.ctx[sym] = self._context(sym, now, full=True)
        cands: List[dict] = []
        for t in self.data.tickets(now):
            iss = t.get("issued")
            if iss is not None and iss > now:
                continue                                 # not written yet at this time
            cands.append(t)
        for sym in SYMBOLS:
            c = self.ctx[sym]
            cands += S.strategy_candidates(sym, c["comp"], c.get("walls"), self.session, now, c["bars5"])
        rows, newly = [], []
        seen = set()
        for cand in cands:
            cid = cand["cid"]
            if cid in seen:
                continue
            seen.add(cid)
            if cand["source"] == "ticket" and (cand.get("trigger") or {}).get("kind") == "zone_close":
                self._history_check(cand, (self.ctx.get(cand.get("symbol")) or {}).get("bars5") or [], now,
                                    after_ts=cand["issued"].timestamp() if isinstance(cand.get("issued"), datetime) else None)
            if cand.get("no_fit") and not self.ledger.is_terminal(cid):
                TI.skip_no_fit(self.ledger, cid, cand["no_fit"], self.log)
            armed = self.st["armed"].get(cid)
            res = self.evaluate(armed or cand, regime, now)
            if res["ok"]:
                if armed:
                    status = "armed (kept)"
                else:
                    cand = dict(cand)
                    cand.update(armed_ts=now.timestamp(), armed_ct=now.isoformat(timespec="seconds"), armed_by=label,
                                plan=res["plan"], qty_cap=res["qty_cap"], size_factor=res["size_factor"], flags=res["flags"])
                    cand.pop("ticket", None)
                    if isinstance(cand.get("issued"), datetime):
                        cand["issued"] = cand["issued"].isoformat()
                    self.st["armed"][cid] = cand
                    newly.append(cid); status = "armed"
                    self.log("CANDIDATE_ARMED", cid=cid, symbol=cand["symbol"], strategy=cand["strategy"],
                             structure=res["plan"]["structure"], trigger=cand.get("trigger"),
                             plan=plan_label(res["plan"]), flags=res["flags"], by=label)
            else:
                if armed:
                    self.st["armed"].pop(cid, None)
                    self.log("CANDIDATE_UNARMED", cid=cid, reasons=res["reasons"], by=label)
                status = "finished" if res.get("terminal") or self.ledger.is_terminal(cid) else "refused"
            if any(p["cid"] == cid for p in self.st["positions"] + self.st["closed"]):
                status = "entered"
            src = armed or cand
            rows.append({"cid": cid, "strategy": src.get("strategy"), "label": src.get("label"), "symbol": src.get("symbol"),
                         "direction": src.get("direction"), "structure": ((armed or {}).get("plan") or res.get("plan") or {}).get("structure") or src.get("structure"),
                         "trigger": src.get("trigger"), "status": status,
                         "reasons": res["reasons"], "flags": res.get("flags", []),
                         "plan": plan_label((armed or {}).get("plan") or res.get("plan") or {}),
                         "composite": ((self.ctx.get(src.get("symbol")) or {}).get("comp") or {}).get("composite")})
        rsig = {"gamma": (regime.get("gamma") or {}).get("sign"),
                "vol": None if not regime.get("vol_term") else regime["vol_term"]["state"]}
        flip = []
        last = self.st.get("regime_last")
        if last:
            if last.get("gamma") and rsig["gamma"] and last["gamma"] != rsig["gamma"]:
                flip.append(f"gamma regime {last['gamma']} to {rsig['gamma']}")
            if last.get("vol") and rsig["vol"] and last["vol"] != rsig["vol"]:
                flip.append(f"volatility term {last['vol']} to {rsig['vol']}")
        self.st["regime_last"] = rsig
        snap = self.snapshot(now, label, regime)
        self._write(f"snapshot_{hhmm}.json", snap)
        self._write(f"candidates_{hhmm}.json", {"label": label, "ct": now.isoformat(timespec="seconds"), "candidates": rows})
        self.st["scorings"].append({"label": label, "hhmm": hhmm, "ct": now.isoformat(timespec="seconds"),
                                    "armed": [r["cid"] for r in rows if r["status"].startswith("armed")],
                                    "newly_armed": newly, "refused": len([r for r in rows if r["status"] == "refused"]),
                                    "regime_flip": flip})
        self.log("RESCORED", label=label, candidates=len(rows), newly_armed=newly,
                 armed=[r["cid"] for r in rows if r["status"].startswith("armed")], regime_flip=flip)
        if newly or flip:
            self.maybe_wake(now, label, newly, flip, rows)
        return {"rows": rows, "newly": newly, "flip": flip}

    def snapshot(self, now: datetime, label: str, regime: dict) -> dict:
        syms = {}
        for sym, c in self.ctx.items():
            comp = c.get("comp") or {}
            syms[sym] = {"price": c.get("price"), "open": c.get("open"), "composite": comp.get("composite"),
                         "grade": comp.get("grade"), "direction": comp.get("direction"), "trend_confirmed": comp.get("trend_confirmed"),
                         "contributions": comp.get("contributions"), "unavailable": comp.get("unavailable"),
                         "indicators": {k: (comp.get("indicators") or {}).get(k) for k in ("vwap", "upper_2sd", "lower_2sd", "or30_high", "or30_low", "ib_high", "ib_low", "dev_poc")},
                         "implied_move_iv": c.get("em_iv"), "iv_source": c.get("iv_source"),
                         "expected_move": c.get("em"), "em_bounds": c.get("em_bounds"), "walls": c.get("walls")}
        return {"label": label, "ct": now.isoformat(timespec="seconds"), "session": self.session.isoformat(),
                "regime": regime, "symbols": syms, "kill_flag": bool(RO.is_killed([self.run_dir], root=self.root)),
                "entries": self.st["entries"], "open_positions": [self._pos_view(p) for p in self.st["positions"]],
                "modules": IMPL}

    def _write(self, name: str, obj: Any) -> None:
        p = self.run_dir / name
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, indent=1, default=str))
        os.replace(tmp, p)

    # ------------------------------------------------------------ CIO wake
    def maybe_wake(self, now: datetime, label: str, newly: List[str], flip: List[str], rows: List[dict]) -> Optional[dict]:
        sig = json.dumps({"armed": sorted(newly), "flip": flip}, sort_keys=True)
        if sig in self.st["wake_sigs"]:
            return None
        self.st["wake_sigs"].append(sig)
        armed_rows = [r for r in rows if r["cid"] in newly]
        payload = {"event": "paper_runner_wake", "is_ceo_decision": False, "session": self.session.isoformat(),
                   "ct": now.isoformat(timespec="seconds"), "checkpoint": label, "regime_flip": flip,
                   "armed": [{"symbol": r["symbol"], "setup": r["label"], "plan": r["plan"],
                              "trigger": "5m close " + ("above " if (r.get("trigger") or {}).get("op") == ">" else "below ")
                                         + str((r.get("trigger") or {}).get("level"))} for r in armed_rows],
                   "note": "Paper runner: a candidate passed the firewall or the regime flipped. Paper only."}
        res = self.wake_fn(payload) or {}
        self.log("CIO_WAKE", result=res.get("status"), armed=newly, flip=flip)
        return res

    def _wake_default(self, payload: dict) -> dict:
        url, key = os.environ.get("HORSEY_CIO_WEBHOOK_URL"), os.environ.get("HORSEY_CIO_WEBHOOK_KEY")
        if url and key and self.mode == "live":
            try:
                rq = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                                     "X-Webhook-Secret": key, "X-Horsey-Event": "paper_runner"})
                with urllib.request.urlopen(rq, timeout=20) as r:
                    return {"status": f"sent (HTTP {r.status})"}
            except Exception as e:
                self._file_wake(payload, "webhook failed: " + type(e).__name__)
                return {"status": "webhook failed; wake request filed"}
        self._file_wake(payload, "webhook secrets not set on this box" if self.mode == "live" else f"{self.mode} mode: never sends")
        return {"status": "wake request filed (no webhook)"}

    def _file_wake(self, payload: dict, why: str) -> None:
        rec = {**payload, "filed_because": why}
        with open(self.run_dir / "wake_requests.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        if self.mode == "live":
            d = RO.control_dir(self.root); d.mkdir(parents=True, exist_ok=True)
            (d / "cio_wake_request.json").write_text(json.dumps(rec, indent=1, default=str))
        self.log("WAKE_REQUEST_FILED", why=why)

    # ------------------------------------------------------------ quotes / values
    def _quotes(self, plan: dict, now: datetime) -> Dict[str, dict]:
        try:
            return self.data.quotes([l["occ"] for l in plan["legs"]], now) or {}
        except Exception as e:
            self.log("QUOTE_READ_FAILED", err=str(e)[:160])
            return {}

    def _value(self, plan: dict, q: Dict[str, dict]) -> Optional[float]:
        if any(l["occ"] not in q for l in plan["legs"]):
            return None
        if plan["structure"] == "vertical":
            return V.net_mid(q[plan["legs"][0]["occ"]], q[plan["legs"][1]["occ"]])
        return q[plan["legs"][0]["occ"]].get("mid")

    def _same_dir_other_symbol_worst(self, cand: dict) -> float:
        return sum(p["worst_case"] for p in self.st["positions"]
                   if p["direction"] == cand["direction"] and p["symbol"] != cand["symbol"])

    # ------------------------------------------------------------ entries
    def manage_entries(self, now: datetime, new_bars: Dict[str, List[dict]], killed: Optional[dict]) -> None:
        for cid, cand in list(self.st["armed"].items()):
            for bar in new_bars.get(cand["symbol"], []):
                if cid not in self.st["armed"]:
                    break
                if self._bar_updates(cand, bar, now):
                    break
                if TI.bar_end_ts(bar) <= max(cand.get("armed_ts") or 0, self.run_start_ts):
                    continue
                trig = cand["trigger"]
                met, code, why = TI.close_trigger_met(bar, trig["op"], float(trig["level"]), now.timestamp())
                if trig.get("kind") == "zone_close" and not (self.st["zone"].get(cid) or {}).get("touched"):
                    met = False
                if not met:
                    continue
                ev = TI.make_evidence(bar, True, op=trig["op"], level=float(trig["level"]))
                self.try_entry(cand, ev, now, killed)

    def _bar_updates(self, cand: dict, bar: dict, now: datetime) -> bool:
        """Per completed bar, before the trigger test: zone touch / disarm / kill / pre-entry invalidation. True = stop."""
        cid = cand["cid"]
        if TI.bar_end_ts(bar) <= max(cand.get("armed_ts") or 0, self.run_start_ts):
            return False
        c, h, l = float(bar["c"]), float(bar["h"]), float(bar["l"])
        z = (cand.get("trigger") or {}).get("zone")
        if z:
            zs = self.st["zone"].setdefault(cid, {})
            if z["dir"] == "up":
                if c < z["disarm_below"]:
                    TI.mark_disarmed(self.ledger, cid, f"5m close {c:g} below disarm level {z['disarm_below']:g}", self.log, close=c)
                    self.st["armed"].pop(cid, None)
                    return True
                if l <= z["zh"] and h >= z["zl"]:
                    zs["touched"] = True
            else:
                if z.get("kill_above") is not None and c > z["kill_above"]:
                    self.ledger.mark(cid, "skipped", f"5m close {c:g} above kill level {z['kill_above']:g}")
                    self.log("TICKET_SKIPPED_KILL_LEVEL", tid=cid, close=c)
                    self.st["armed"].pop(cid, None)
                    return True
                if c > z["reset_above"]:
                    zs["touched"] = False
                    return False
                if h >= z["zl"] and l <= z["zh"]:
                    zs["touched"] = True
        inv = cand.get("invalidate")
        if inv and ((inv["op"] == "<" and c < inv["level"]) or (inv["op"] == ">" and c > inv["level"])):
            if cand["source"] == "ticket":
                TI.expire_ticket(self.ledger, cid, f"invalidated before entry: 5m close {c:g} through {inv['level']:g}", self.log)
            else:
                self.log("CANDIDATE_UNARMED", cid=cid, reason=f"5m close {c:g} through its stop level before entry")
            self.st["armed"].pop(cid, None)
            return True
        return False

    @staticmethod
    def identity_of(cand: dict, plan: dict) -> dict:
        ident = {"underlying": plan["underlying"], "expiry": plan["expiry"], "right": plan["right"],
                 "structure": plan["structure"], "legs": [l["occ"] for l in plan["legs"]], "direction": cand["direction"]}
        if plan["structure"] == "single":
            ident["strike"] = float(plan["legs"][0]["strike"])
        return ident

    # ------------------------------------------------------------ broker-truth entry guard + adoption (Dec 28 fix)
    def _orders_since(self, days_back: int = 7) -> List[dict]:
        """All orders (any status, nested legs) from the last few days. Raises on any read problem."""
        after = (self.session - timedelta(days=days_back)).isoformat() + "T00:00:00-06:00"
        rows = self.req("GET", "/v2/orders", params={"status": "all", "limit": 500, "nested": "true",
                                                     "direction": "desc", "after": after})
        if not isinstance(rows, list):
            raise RuntimeError("orders read returned a non-list")
        return [o for o in rows if isinstance(o, dict)]

    def _positions_raw(self) -> List[dict]:
        rows = self.req("GET", "/v2/positions")
        if not isinstance(rows, list):
            raise RuntimeError("positions read returned a non-list")
        return [p for p in rows if isinstance(p, dict) and p.get("symbol")]

    @staticmethod
    def _coid(o: dict) -> str:
        return str(o.get("client_order_id") or (o.get("body") or {}).get("client_order_id") or "")

    @classmethod
    def _is_own_entry(cls, o: dict) -> bool:
        c = cls._coid(o)
        return c.startswith(DPR_PREFIX) and "-in-" in c

    @classmethod
    def _is_own_exit(cls, o: dict) -> bool:
        c = cls._coid(o)
        return c.startswith(DPR_PREFIX) and "-out-" in c

    @staticmethod
    def _order_legs(o: dict) -> List[dict]:
        """[{occ, side}] for a single or mleg order."""
        legs = o.get("legs") or []
        if legs:
            return [{"occ": l.get("symbol"), "side": str(l.get("side") or "buy").lower()} for l in legs if l.get("symbol")]
        sym = o.get("symbol") or (o.get("body") or {}).get("symbol")
        return [{"occ": sym, "side": str(o.get("side") or "buy").lower()}] if sym else []

    @staticmethod
    def _filled_qty(o: dict) -> int:
        try:
            return int(float(o.get("filled_qty") or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _working(o: dict) -> bool:
        return str(o.get("status") or "").lower() in WORKING_STATUSES

    def _plan_occs(self, plan: dict) -> set:
        return {l["occ"] for l in (plan.get("legs") or []) if l.get("occ")}

    def _prior_entry_orders(self, orders: List[dict], plan: dict) -> List[dict]:
        occs = self._plan_occs(plan)
        return [o for o in orders if self._is_own_entry(o) and ({l["occ"] for l in self._order_legs(o)} & occs)]

    def _pending_meta(self, cid: Optional[str] = None, occs: Optional[set] = None) -> Optional[dict]:
        """Candidate saved just before an entry order left (this session or an earlier session's run folder)."""
        pend = dict(self.st.get("pending_entries") or {})
        base = self.run_dir.parent
        try:
            for d in sorted(base.glob("20*"), reverse=True):
                if d == self.run_dir or not (d / "state.json").exists():
                    continue
                try:
                    other = json.loads((d / "state.json").read_text()).get("pending_entries") or {}
                except Exception:
                    continue
                for k, v in other.items():
                    pend.setdefault(k, v)
        except Exception:
            pass
        if cid and cid in pend:
            return pend[cid]
        for k, v in pend.items():
            legs = {l.get("occ") for l in ((v.get("cand") or {}).get("plan") or {}).get("legs") or []}
            if occs and legs & occs:
                return v
        return None

    def _record_position(self, cand: dict, plan: dict, fq: int, fill_px: float, fill_ts: float, now: datetime,
                         evidence_bar: Optional[dict], q: Dict[str, dict], coid: Optional[str], how: str) -> dict:
        cid = cand["cid"]
        self.ledger.mark(cid, "entered", "filled on a completed 5m close trigger")
        self.st["armed"].pop(cid, None)
        self.st["entries"] += 1
        _ectx = self.ctx.get(cand["symbol"]) or {}
        _epx = (evidence_bar or {}).get("c")
        _eem = (_ectx.get("em") or {}).get("em")
        _tp, _tps = self.take_profit_level(cand["direction"], float(_epx) if _epx is not None else None, _eem, cand.get("target"))
        # Record-keeping only (sit-out score): grade this fill from the composite the runner already holds. The rule is
        # documented at PM.entry_grade; it never gates, sizes or exits anything.
        _ecomp = _ectx.get("comp") or {}
        _grade = PM.entry_grade(_ecomp.get("composite") if _ecomp.get("composite") is not None else cand.get("composite"),
                                cand["direction"],
                                _ecomp.get("trend_confirmed") if _ecomp.get("composite") is not None else cand.get("trend_confirmed"))
        _grade["entry_number"] = self.st["entries"]          # which entry of the day this was
        filled_ct = datetime.fromtimestamp(fill_ts, CT).isoformat(timespec="seconds")
        pos = {"cid": cid, "strategy": cand["strategy"], "label": cand.get("label"), "symbol": cand["symbol"],
               "entry_px": _epx, "em_entry": _eem, "tp_underlying": _tp, "tp_source": _tps,
               "wall_tags_entry": self.wall_tags(cand["symbol"], float(_epx) if _epx is not None else None, _eem),
               "direction": cand["direction"], "structure": plan["structure"], "plan": plan, "qty": fq, "entry_net": round(fill_px, 4),
               "worst_case": V.worst_case(fill_px, fq), "filled_ct": filled_ct, "filled_ts": fill_ts,
               "invalidate": cand.get("invalidate"), "target": cand.get("target"),
               "dte0": plan["expiry"] == self.session.isoformat(), "be_armed": False,
               "mae_mfe": {"entry": fill_px, "low": fill_px, "high": fill_px}, "flags": cand.get("flags", []),
               "evidence_bar": {k: (evidence_bar or {}).get(k) for k in ("t", "o", "h", "l", "c")},
               "trigger": cand.get("trigger"), "source": cand.get("source"), "armed_ct": cand.get("armed_ct"),
               "armed_by": cand.get("armed_by"), "exit_attempts": 0,
               "entry_leg_mids": {l["occ"]: (q.get(l["occ"]) or {}).get("mid") for l in plan["legs"]},
               "entry_client_order_id": coid, **_grade}
        if how != "entry":
            pos["recorded_by"] = how
        self.st["positions"].append(pos)
        (self.st.get("pending_entries") or {}).pop(cid, None)
        self._log_fill("entry", pos, q, fill_px, fq, now)
        self.log("ENTRY_FILLED", cid=cid, symbol=cand["symbol"], structure=plan["structure"], plan=plan_label(plan), qty=fq, net=fill_px,
                 worst_case=pos["worst_case"], bar_close=(evidence_bar or {}).get("c"), entry_tag=_grade["entry_tag"],
                 entry_composite=_grade["entry_composite"], entry_gate_margin=_grade["entry_gate_margin"],
                 **({} if how == "entry" else {"recorded_by": how, "client_order_id": coid}))
        self.save()
        return pos

    def _order_fill_ts(self, o: dict, default: datetime) -> float:
        fa = o.get("filled_at")
        if fa:
            try:
                return datetime.fromisoformat(str(fa).replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        c = self._coid(o)
        try:
            return float(c.rsplit("-in-", 1)[1])
        except (IndexError, ValueError):
            return default.timestamp()

    def _adopt_from_order(self, cand: dict, plan: dict, o: dict, now: datetime, evidence: Optional[dict],
                          q: Optional[Dict[str, dict]], how: str) -> Optional[dict]:
        fq = self._filled_qty(o)
        if fq <= 0:
            return None
        try:
            q = q if q is not None else self._quotes(plan, now)
        except Exception:
            q = {}
        px = o.get("filled_avg_price")
        fill_px = abs(float(px)) if px not in (None, "") else float(self._value(plan, q) or 0.0)
        bar = (evidence or {}).get("bar")
        return self._record_position(cand, plan, fq, fill_px, self._order_fill_ts(o, now), now, bar, q, self._coid(o), how)

    def _pre_entry_broker_check(self, cand: dict, plan: dict, now: datetime, evidence: dict) -> Optional[str]:
        """Before any entry: look at the broker for this runner's own earlier entry orders on the same contract(s).
        Returns None when it is safe to send, or a block reason. Records an untracked earlier fill as a position."""
        cid = cand["cid"]
        try:
            orders = self._orders_since()
            positions = self._positions_raw()
        except Exception as e:
            self.log("ENTRY_BLOCKED_BROKER_CHECK_FAILED", cid=cid, err=str(e)[:160])
            return "broker_check_failed"
        prior = self._prior_entry_orders(orders, plan)
        filled = [o for o in prior if self._filled_qty(o) > 0]
        working = [o for o in prior if self._working(o)]
        if filled:
            held = {p["symbol"]: p for p in positions}
            occs = self._plan_occs(plan)
            if any(s in held for s in occs) and not any(p["cid"] == cid for p in self.st["positions"]):
                if not any({l["occ"] for l in p["plan"]["legs"]} & occs for p in self.st["positions"]):
                    self._adopt_from_order(cand, plan, filled[0], now, evidence, None, "broker_fill_recovered")
                    self.log("ENTRY_BLOCKED_ALREADY_FILLED", cid=cid, client_order_id=self._coid(filled[0]),
                             filled_qty=self._filled_qty(filled[0]), recorded=True)
                    return "already_filled_recorded"
            self.st["armed"].pop(cid, None)
            self.log("ENTRY_BLOCKED_ALREADY_FILLED", cid=cid, client_order_id=self._coid(filled[0]),
                     filled_qty=self._filled_qty(filled[0]), recorded=False)
            return "already_filled"
        if working:
            self.log("ENTRY_BLOCKED_WORKING_ORDER", cid=cid, client_order_id=self._coid(working[0]),
                     status=working[0].get("status"))
            return "working_order"
        return None

    def _settle_after_cancel(self, o: dict) -> dict:
        """After a cancel request, re-read the order: it may have filled (fully or partly) before the cancel landed."""
        oid = o.get("id")
        if not oid:
            return o
        for _ in range(3):
            try:
                cur = self.req("GET", f"/v2/orders/{oid}")
            except Exception:
                cur = None
            if isinstance(cur, dict) and cur.get("status"):
                o = cur
                if not self._working(o) and str(o.get("status")).lower() != "pending_cancel":
                    return o
            self.sleep(1)
        return o

    # ------------------------------------------------------------ adoption of the runner's own untracked fills
    def _closed_order_ids(self) -> set:
        return {p.get("entry_client_order_id") for p in self.st.get("closed") or [] if p.get("entry_client_order_id")}

    def adopt_own_positions(self, now: datetime, where: str, dry_run: bool = False) -> List[dict]:
        """Adopt broker option positions opened by this runner's own horsey-dpr- entry orders but not tracked in state
        (e.g. a fill the runner missed, or a position carried overnight). Never adopts horsey-p3- or foreign positions.
        Adopts at most the quantity filled by its own orders net of its own exits."""
        self.now = now
        try:
            orders = self._orders_since()
            positions = self._positions_raw()
        except Exception as e:
            self.log("ADOPT_BROKER_READ_FAILED", where=where, err=str(e)[:160])
            return []
        tracked = {l["occ"] for p in self.st["positions"] for l in p["plan"]["legs"]}
        closed_ids = self._closed_order_ids()
        own_exit_qty: Dict[str, float] = {}
        for o in orders:
            if self._is_own_exit(o):
                for l in self._order_legs(o):
                    fq = self._filled_qty(o)
                    if o.get("legs"):
                        try:
                            fq = int(float(l.get("filled_qty") or o.get("filled_qty") or 0))
                        except (TypeError, ValueError):
                            pass
                    own_exit_qty[l["occ"]] = own_exit_qty.get(l["occ"], 0.0) + fq
        held: Dict[str, float] = {}
        for p in positions:
            q = float(p.get("qty") or 0)
            if str(p.get("side") or "").lower() == "short":
                q = -abs(q)
            held[p["symbol"]] = q
        adopted = []
        for o in sorted([o for o in orders if self._is_own_entry(o)], key=lambda x: str(x.get("submitted_at") or "")):
            legs = self._order_legs(o)
            occs = {l["occ"] for l in legs}
            if self._filled_qty(o) <= 0 or not occs or (occs & tracked) or self._coid(o) in closed_ids:
                continue
            if any(TI.parse_occ(s) is None for s in occs):
                continue                                   # options only: never adopt shares (P3 holds SPY/QQQ/IWM)
            live = []
            for l in legs:
                h = held.get(l["occ"], 0.0)
                live.append(h if l["side"] == "buy" else -h)
            if not any(x > 0 for x in live):
                continue
            own_net = self._filled_qty(o) - max(own_exit_qty.get(s, 0.0) for s in occs)
            qty = int(min([own_net] + [x for x in live if x > 0]))
            if qty <= 0:
                continue
            plan = self._plan_from_order(o, legs)
            if plan is None:
                self.log("ADOPT_SKIPPED_PLAN_UNKNOWN", client_order_id=self._coid(o), where=where)
                continue
            meta = self._pending_meta(occs=occs)
            cand = dict((meta or {}).get("cand") or {})
            parsed = TI.parse_occ(legs[0]["occ"])
            if not cand:
                right = plan.get("right")
                cand = {"cid": "ADOPTED-" + self._coid(o), "strategy": "adopted", "label": "Adopted own fill",
                        "symbol": parsed["underlying"], "direction": "long" if right == "C" else "short",
                        "source": "adopted", "flags": []}
            cand["plan"] = plan
            fill_ts = self._order_fill_ts(o, now)
            px = o.get("filled_avg_price")
            fill_px = abs(float(px)) if px not in (None, "") else 0.0
            info = {"cid": cand["cid"], "client_order_id": self._coid(o), "qty": qty, "entry_net": fill_px,
                    "plan": plan_label(plan), "structure": plan["structure"], "where": where,
                    "filled_ct": datetime.fromtimestamp(fill_ts, CT).isoformat(timespec="seconds"),
                    "stops": "stop policy v2: structure stop, -60% catastrophe stop, breakeven after +50%, 75-minute no-progress, take profit; time stops and hard flat",
                    "invalidate": cand.get("invalidate")}
            adopted.append(info)
            tracked |= occs
            if dry_run:
                continue
            before = len(self.st["positions"])
            pos = self._record_position(cand, plan, qty, fill_px, fill_ts, now, None, {}, self._coid(o), f"adopted_{where}")
            if len(self.st["positions"]) > before:
                pos["adopted"] = where
            self.log("POSITION_ADOPTED", **info)
        return adopted

    def _plan_from_order(self, o: dict, legs: List[dict]) -> Optional[dict]:
        parsed = [(l, TI.parse_occ(l["occ"])) for l in legs]
        if any(p is None for _, p in parsed):
            return None
        if len(parsed) == 1:
            l, p = parsed[0]
            return {"structure": "single", "underlying": p["underlying"], "expiry": p["expiry"], "right": p["right"],
                    "legs": [{"occ": l["occ"], "strike": p["strike"], "side": "buy"}]}
        if len(parsed) == 2:
            parsed.sort(key=lambda x: 0 if x[0]["side"] == "buy" else 1)
            (l0, p0), (l1, p1) = parsed
            return {"structure": "vertical", "underlying": p0["underlying"], "expiry": p0["expiry"], "right": p0["right"],
                    "width": abs(float(p0["strike"]) - float(p1["strike"])),
                    "legs": [{"occ": l0["occ"], "strike": p0["strike"], "side": "buy"},
                             {"occ": l1["occ"], "strike": p1["strike"], "side": "sell"}]}
        return None


    def try_entry(self, cand: dict, evidence: dict, now: datetime, killed: Optional[dict],
                  proposed_plan: Optional[dict] = None) -> Optional[dict]:
        cid = cand["cid"]; plan = cand["plan"]
        original = self.identity_of(cand, plan)
        if cand["source"] == "ticket" and cand.get("contract") and plan["structure"] == "single":
            k = cand["contract"]                         # the ticket as written is the reference, not our copy of it
            original.update(underlying=k["underlying"], expiry=k["expiry"], right=k["right"], strike=float(k["strike"]))
        proposed = self.identity_of(cand, proposed_plan or plan)
        cutoff = at(self.session, *self.sched["no_new_risk"]).timestamp()
        dec = TI.authorize_entry(tid=cid, original=original, proposed=proposed, evidence=evidence, now_ts=now.timestamp(),
                                 ledger=self.ledger, expire_ts=cutoff,
                                 min_bar_end_ts=max(cand.get("armed_ts") or 0, self.run_start_ts), log=self.log,
                                 max_trigger_age_sec=TI.TRIGGER_MAX_AGE_SEC)
        if not dec.ok:
            if dec.code == TI.EV_STALE_TRIGGER:
                # tightening only: no order; the candidate stays armed and can enter on a later, fresh trigger bar
                return None
        resume = getattr(self, "pause_resume_ts", None)
        if dec.ok and resume is not None:
            try:
                end = TI.bar_end_ts(evidence.get("bar") or {})
            except Exception:
                end = None
            if end is None or end <= resume:
                # after a detected loop pause, bars that closed before the loop resumed are backlog: never enter on them
                self.log("ENTRY_BLOCKED_STALE_TRIGGER", tid=cid, bar_close_ct=(None if end is None else
                         datetime.fromtimestamp(end, CT).isoformat(timespec="seconds")),
                         age_sec=(None if end is None else round(now.timestamp() - end, 1)), limit_sec=TI.TRIGGER_MAX_AGE_SEC,
                         pause_resume_ct=datetime.fromtimestamp(resume, CT).isoformat(timespec="seconds"),
                         reason="trigger bar closed before the loop resumed after a pause; candidate stays armed for a fresh trigger bar")
                return None
        if not dec.ok:
            if dec.code == TI.EV_SWAP_REFUSED:
                TI.skip_no_fit(self.ledger, cid, dec.reason, self.log)
                self.st["armed"].pop(cid, None)
            if dec.code in (TI.EV_EXPIRED, TI.EV_TERMINAL):
                self.st["armed"].pop(cid, None)
            return None
        if killed or RO.is_killed([self.run_dir], root=self.root):
            self.log("ENTRY_SKIPPED_KILLED", cid=cid)
            return None
        tg = G.time_gate(now, plan["expiry"] == self.session.isoformat())
        if not tg["ok"]:
            self.log("ENTRY_REFUSED_TIME", cid=cid, reason=tg["reason"])
            return None
        if hm(now) >= self.sched["no_new_risk"]:
            self.log("ENTRY_REFUSED_TIME", cid=cid, reason=f"no new entries at/after {_hm_fmt_12h(self.sched['no_new_risk'])} CT")
            return None
        if self.st["entries"] >= MAX_ENTRIES:
            self.log("ENTRY_REFUSED_CAP", cid=cid)
            return None
        oe = G.one_expression_per_view(cand, [{"cid": p["cid"], "symbol": p["symbol"], "direction": p["direction"]} for p in self.st["positions"]])
        if not oe["ok"]:
            self.log("ENTRY_REFUSED_ONE_VIEW", cid=cid, reason=oe["reason"])
            return None
        q = self._quotes(plan, now)
        net = self._value(plan, q)
        if net is None or net <= 0:
            self.log("ENTRY_NO_QUOTE", cid=cid)
            return None
        if plan["structure"] == "vertical":
            qty = V.size_vertical(net, cap=PER_TICKET_CAP)
        elif cand.get("source") == "ticket":
            capd = PM.cap_worst_case(min(int(cand.get("ticket_qty") or 1), SINGLE_MAX_CONTRACTS), net, cap=PER_TICKET_CAP)
            qty = int(capd.get("qty") or 0)
        else:
            qty = size_single(net, cap=PER_TICKET_CAP, max_qty=SINGLE_MAX_CONTRACTS)
        if cand.get("source") == "ticket" and cand.get("ticket_qty") and qty:
            qty = min(qty, int(cand["ticket_qty"]))
        if cand.get("qty_cap") and qty:
            qty = min(qty, int(cand["qty_cap"]))
        if float(cand.get("size_factor") or 1.0) < 1.0 and qty > 1:
            qty = max(1, int(math.floor(qty * float(cand["size_factor"]))))
        if not qty or V.worst_case(net, qty) > PER_TICKET_CAP + 1e-9:
            self.log("ENTRY_REFUSED_WORST_CASE", cid=cid, net=net, cap=PER_TICKET_CAP)
            return None
        open_rows = [{"ticket_id": p["cid"], "symbol": p["symbol"], "direction": p["direction"], "worst_case": p["worst_case"]}
                     for p in self.st["positions"]]
        pc = {"ok": False, "reason": ""}
        while qty > 0:
            pc = V.pair_cap_ok(open_rows, {"ticket_id": cid, "symbol": cand["symbol"], "direction": cand["direction"],
                                           "worst_case": V.worst_case(net, qty)})
            if pc["ok"]:
                break
            qty -= 1
        if qty <= 0:
            self.log("ENTRY_REFUSED_PAIR_CAP", cid=cid, other=self._same_dir_other_symbol_worst(cand), cap=PAIR_CAP,
                     reason=pc.get("reason"))
            return None
        coid = _entry_coid(self.session, cid, now)
        if plan["structure"] == "vertical":
            try:
                body = V.open_payload(plan, qty, net, q, cid, coid)
            except ValueError as e:
                self.log("ENTRY_REFUSED_SPREAD_CHECK", cid=cid, reason=str(e)[:160])
                return None
            body["client_order_id"] = coid[:48]
        else:
            body = {"symbol": plan["legs"][0]["occ"], "qty": str(qty), "side": "buy", "type": "limit",
                    "limit_price": f"{net:.2f}", "time_in_force": "day", "client_order_id": coid}
        if RO.is_killed([self.run_dir], root=self.root):        # last look right before the order leaves
            self.log("ENTRY_SKIPPED_KILLED", cid=cid)
            return None
        if self._pre_entry_broker_check(cand, plan, now, evidence) is not None:
            return None
        self.st.setdefault("pending_entries", {})[cid] = {"cand": cand, "coid": coid,
                                                        "saved_ct": now.isoformat(timespec="seconds")}
        self.save()                                             # survives an interruption after the order leaves
        try:
            o = self.req("POST", "/v2/orders", body=body)
        except Exception as e:
            self.log("ENTRY_SUBMIT_FAILED", cid=cid, err=str(e)[:160])
            self._pre_entry_broker_check(cand, plan, now, evidence)   # records it if the broker did receive it
            return None
        o = self._wait_fill(o)
        fq = int(float(o.get("filled_qty") or 0))
        if o.get("status") != "filled" or fq <= 0:
            if fq <= 0:
                try:
                    self.req("DELETE", f"/v2/orders/{o.get('id')}")
                except Exception:
                    pass
            o = self._settle_after_cancel(o)
            fq = int(float(o.get("filled_qty") or 0))
            if fq > 0:
                # filled (fully or partly) before the cancel landed, or a partial fill: keep it as a tracked position
                self.log("ENTRY_FILL_FOUND_AFTER_WAIT", cid=cid, status=o.get("status"), filled_qty=fq,
                         client_order_id=o.get("client_order_id") or coid)
                if self._working(o):
                    try:
                        self.req("DELETE", f"/v2/orders/{o.get('id')}")
                    except Exception:
                        pass
                    o = self._settle_after_cancel(o)
                    fq = max(fq, int(float(o.get("filled_qty") or 0)))
            elif self._working(o):
                # cancel not confirmed: leave it for the broker check / adoption; never mark it unfilled
                self.log("ENTRY_CANCEL_UNCONFIRMED", cid=cid, status=o.get("status"), client_order_id=coid)
                return None
            else:
                self.ledger.mark(cid, "cancelled", "entry limit at the net mid did not fill; no chase")
                self.log("ENTRY_UNFILLED", cid=cid)
                self.st["armed"].pop(cid, None)
                (self.st.get("pending_entries") or {}).pop(cid, None)
                return None
        fill_px = float(o.get("filled_avg_price") or net)
        fill_ts = now.timestamp()
        viol = TI.audit_fill(fill_ts, evidence)
        if viol:
            self.log("FILL_AUDIT_VIOLATION", cid=cid, violation=viol)
        return self._record_position(cand, plan, fq, fill_px, fill_ts, now, evidence.get("bar"), q, coid, "entry")

    def _wait_fill(self, o: dict) -> dict:
        if o.get("status") == "filled":
            return o
        t0 = time.time()
        while time.time() - t0 < self.wait_fill_sec:
            try:
                o = self.req("GET", f"/v2/orders/{o['id']}")
            except Exception:
                pass
            if o.get("status") in ("filled", "canceled", "rejected", "expired"):
                return o
            self.sleep(2)
        return o

    def _log_fill(self, kind: str, pos: dict, q: Dict[str, dict], px: float, qty: int, now: datetime) -> None:
        legs = []
        for l in pos["plan"]["legs"]:
            v = q.get(l["occ"]) or {}
            leg = {"occ": l["occ"], "side": "long" if l["side"] == "buy" else "short", "ratio": 1,
                   "bid": v.get("bid"), "ask": v.get("ask")}
            if v.get("iv"):
                leg["iv"] = v.get("iv")
            if all(v.get(k) is not None for k in ("delta", "gamma", "theta", "vega")):
                leg["greeks"] = {k: v.get(k) for k in ("delta", "gamma", "theta", "vega")}
            legs.append(leg)
        spot = None
        try:
            spot = (self.ctx.get(pos["symbol"]) or {}).get("price")
        except Exception:
            spot = None
        try:
            FL.log_fill(str(self.run_dir / "fills.jsonl"), pos["cid"], legs, spot=spot, now=now, event=kind,
                        fill_price=px, qty=qty, extra={"strategy": pos.get("strategy"), "structure": pos["plan"]["structure"],
                                                        "mae_mfe": pos.get("mae_mfe"), "entry_tag": pos.get("entry_tag"),
                                                        "entry_composite": pos.get("entry_composite"),
                                                        "entry_gate_margin": pos.get("entry_gate_margin")})
        except Exception as e:
            self.log("FILL_LOG_FAILED", err=str(e)[:120])

    # ------------------------------------------------------------ exits
    # ------------------------------------------------------------ wall tags (LOG-ONLY)
    def wall_tags(self, sym: str, price: Optional[float], em: Optional[float]) -> dict:
        """Distance to the call and put wall in points and as a fraction of the expected move. Recorded on the trade; never an
        input to any entry or exit decision (CIO firewall policy, Dec 15). Missing wall -> None values, nothing blocked."""
        w = ((self.ctx.get(sym) or {}).get("walls")) or {}
        cw, pw = w.get("call_wall"), w.get("put_wall")
        out: Dict[str, Any] = {"call_wall": cw, "put_wall": pw, "price": price, "em": em, "call_dist_pts": None, "put_dist_pts": None,
                               "call_dist_em": None, "put_dist_em": None}
        try:
            if price is not None and cw is not None:
                out["call_dist_pts"] = round(float(cw) - float(price), 2)
            if price is not None and pw is not None:
                out["put_dist_pts"] = round(float(price) - float(pw), 2)
            if em:
                for k in ("call", "put"):
                    if out[k + "_dist_pts"] is not None:
                        out[k + "_dist_em"] = round(out[k + "_dist_pts"] / float(em), 3)
        except (TypeError, ValueError):
            pass
        return out

    @staticmethod
    def take_profit_level(direction: str, entry_px: Optional[float], em: Optional[float], ticket_target: Optional[float]) -> Tuple[Optional[float], str]:
        """Underlying take-profit: entry +/- 0.5 x expected move; the ticket's own target replaces it only when it is
        TIGHTER (closer to entry in our favor). Never a wall."""
        if entry_px is None or not em:
            return (ticket_target, "ticket target") if ticket_target is not None else (None, "")
        sgn = 1 if direction == "long" else -1
        lvl, src = entry_px + sgn * TP_EM_FRACTION * float(em), f"{TP_EM_FRACTION:g} expected move in our favor"
        if ticket_target is not None and sgn * (ticket_target - entry_px) > 0 and sgn * (ticket_target - lvl) < 0:
            lvl, src = float(ticket_target), "the ticket's own target (tighter)"
        return round(lvl, 2), src

    def exit_reason(self, pos: dict, value: Optional[float], bars: List[dict], now: datetime) -> Optional[str]:
        """Spread exit order (CIO, Dec 15): 1) take profit: net spread value >= 70% of its max value (the width) OR the
        underlying 0.5 x expected move in our favor from entry (a tighter ticket target wins), whichever comes first;
        2) the structure stop (and the -60% catastrophe stop); 3) the 75-minute no-progress exit; 4) the time stops
        (14:45 0DTE, in by 14:49, flat by 14:55). No wall targets."""
        t = hm(now)
        e = pos["entry_net"]
        plan = pos.get("plan") or {}
        width = plan.get("width")
        if value is not None:
            mm = pos["mae_mfe"]; mm["low"] = min(mm["low"], value); mm["high"] = max(mm["high"], value)
            if width and plan.get("structure") == "vertical" and value >= TP_MAX_VALUE_FRACTION * float(width) - 1e-9:
                return f"take profit: spread value {value:.2f} reached 70% of its {float(width):g} maximum"
        tp, tp_src = pos.get("tp_underlying"), pos.get("tp_source") or ""
        for b in bars:
            if TI.bar_end_ts(b) <= pos["filled_ts"]:
                continue
            c = float(b["c"])
            if tp is not None and ((pos["direction"] == "long" and c >= tp) or (pos["direction"] == "short" and c <= tp)):
                return f"take profit: 5m close {c:g} reached {tp:g} ({tp_src})"
            inv = pos.get("invalidate")
            if inv and ((inv["op"] == "<" and c < inv["level"]) or (inv["op"] == ">" and c > inv["level"])):
                return f"structure stop: 5m close {c:g} through {inv['level']:g}"
        if value is not None:
            if value <= CATA_RATIO * e:
                return "catastrophe stop (-60% of the debit)"
            if value >= TRAIL_TRIGGER * e:
                pos["be_armed"] = True
            if now.timestamp() - pos["filled_ts"] >= NO_PROGRESS_MIN * 60 and value <= e:
                self.log("NO_PROGRESS_EXIT", cid=pos.get("cid"), minutes_since_entry=round((now.timestamp() - pos["filled_ts"]) / 60.0, 1),
                         limit_min=NO_PROGRESS_MIN)
                return "no progress in 75 minutes"
        if t >= self.sched["hard_flat"]:
            return f"hard flat {_hm_fmt_12h(self.sched['hard_flat'])}"
        if t >= self.sched["exits_in"]:
            return f"exits in by {_hm_fmt_12h(self.sched['exits_in'])}"
        if pos.get("dte0") and t >= self.sched["zero_dte_flat"]:
            return f"same-day contract flat by {_hm_fmt_12h(self.sched['zero_dte_flat'])}"
        if value is not None:                      # older profit protection, kept (it only ever exits earlier)
            if t >= self.sched["afternoon"] and value >= TRAIL_TRIGGER * e:
                return "afternoon target (+50%)"
            if pos.get("be_armed") and value <= e:
                return "breakeven stop after +50%"
        return None

    def manage_exits(self, now: datetime, new_bars: Dict[str, List[dict]], killed: Optional[dict]) -> None:
        for pos in list(self.st["positions"]):
            q = self._quotes(pos["plan"], now)
            value = self._value(pos["plan"], q)
            r = self.exit_reason(pos, value, new_bars.get(pos["symbol"], []), now)
            reason = pos.get("pending_exit") or r
            if not reason:
                continue
            if killed:
                if not pos.get("kill_logged"):
                    self.log("EXIT_HELD_KILL_FLAG", cid=pos["cid"], reason=reason)
                    pos["kill_logged"] = True
                pos["pending_exit"] = reason
                continue
            self.close_position(pos, reason, value, q, now)

    def close_position(self, pos: dict, reason: str, value: Optional[float], q: Dict[str, dict], now: datetime) -> dict:
        """Both legs together through ONE mleg order sized by the live broker position of BOTH legs (reduce-only).
        A leg the broker no longer holds is never re-opened; a lone remaining leg goes through the single-leg guard."""
        plan = pos["plan"]
        pos["pending_exit"] = reason
        if RO.is_killed([self.run_dir], root=self.root):
            self.log("EXIT_SKIPPED_KILLED", cid=pos["cid"])
            return {"action": "killed"}
        try:
            live = RO.read_positions(self.req)
            pend: List[dict] = []
            for l in plan["legs"]:
                pend += RO.read_open_orders(self.req, l["occ"])
        except RO.BrokerReadError as e:
            self.log("EXIT_SKIPPED_BROKER_READ_FAILED", cid=pos["cid"], err=str(e)[:160])
            return {"action": "broker_read_failed"}
        if pend:
            for o in pend:
                try:
                    self.req("DELETE", f"/v2/orders/{o['id']}")
                except Exception:
                    pass
            self.log("EXIT_PENDING_CANCELLED", cid=pos["cid"], n=len(pend))
            return {"action": "pending_cancelled"}
        attempt = int(pos.get("exit_attempts") or 0) + 1
        exit_coid = _exit_coid(pos["cid"], attempt, now)
        if plan["structure"] == "vertical":
            mkt = hm(now) >= self.sched["exits_in"] or int(pos.get("exit_attempts") or 0) >= 1 or value is None
            cp = V.close_plan(plan, pos["qty"], live, None if mkt else value, exit_coid)
            if not cp.get("ok"):
                if cp.get("code") == "NOT_OPEN":
                    self.log("EXIT_SKIPPED_NOT_HELD", cid=pos["cid"], note="broker holds neither leg; closed outside the runner")
                    self._book_exit(pos, value if value is not None else 0.0, reason + " (closed outside the runner)", now, external=True)
                    return {"action": "not_held"}
                # legs not both open: lone-leg policy (short -> buy back now; long -> keep as a single-leg position)
                return self._lone_leg(pos, live, q, now, killed=False)
            qty = int(cp["qty"])
            body = cp["payload"]
        else:
            held = live.get(plan["legs"][0]["occ"], 0.0)
            qty = int(min(pos["qty"], max(held, 0)))
            if qty <= 0:
                self.log("EXIT_SKIPPED_NOT_LONG", cid=pos["cid"])
                self._book_exit(pos, value if value is not None else 0.0, reason + " (closed outside the runner)", now, external=True)
                return {"action": "not_long"}
            pos["exit_attempts"] = attempt
            r = RO.guarded_exit(self.req, plan["legs"][0]["occ"], qty, exit_side="sell", log=self.log, tag=pos["cid"],
                                run_dirs=[self.run_dir], root=self.root, sleep=self.sleep,
                                build_order=lambda qq: {"symbol": plan["legs"][0]["occ"], "qty": str(int(qq)), "side": "sell",
                                                        "type": "market", "time_in_force": "day",
                                                        "client_order_id": exit_coid})
            if r.get("action") == "sent":
                o = self._wait_fill(r.get("order") or {})
                if o.get("status") == "filled":
                    self._book_exit(pos, float(o.get("filled_avg_price") or value or 0), reason, now, q=q)
                else:
                    try:
                        self.req("DELETE", f"/v2/orders/{o.get('id')}")
                    except Exception:
                        pass
                    self.log("EXIT_UNFILLED_RETRY", cid=pos["cid"], reason=reason, attempt=attempt,
                             client_order_id=exit_coid)
                    return {"action": "unfilled", "client_order_id": exit_coid}
            return r
        if RO.is_killed([self.run_dir], root=self.root):
            self.log("EXIT_SKIPPED_KILLED", cid=pos["cid"])
            return {"action": "killed"}
        pos["exit_attempts"] = attempt
        try:
            o = self.req("POST", "/v2/orders", body=body)
        except Exception as e:
            self.log("EXIT_SUBMIT_FAILED", cid=pos["cid"], err=str(e)[:160])
            return {"action": "submit_failed"}
        o = self._wait_fill(o)
        if o.get("status") != "filled":
            try:
                self.req("DELETE", f"/v2/orders/{o.get('id')}")
            except Exception:
                pass
            self.log("EXIT_UNFILLED_RETRY", cid=pos["cid"], reason=reason, attempt=attempt, client_order_id=exit_coid)
            return {"action": "unfilled", "client_order_id": exit_coid}
        filled = int(float(o.get("filled_qty") or qty))
        px = float(o["filled_avg_price"]) if o.get("filled_avg_price") is not None else float(value or 0)
        if filled < pos["qty"]:
            part = dict(pos); part["qty"] = filled
            pos["qty"] -= filled
            self.log("EXIT_PARTIAL", cid=pos["cid"], closed=filled, left=pos["qty"])
            self._book_exit(part, px, reason + " (partial)", now, q=q, keep_open=True)
            return {"action": "partial"}
        self._book_exit(pos, px, reason, now, q=q)
        return {"action": "sent", "qty": qty}

    def _book_exit(self, pos: dict, exit_net: float, reason: str, now: datetime, external: bool = False, q=None,
                   keep_open: bool = False) -> None:
        if not keep_open:
            self.st["positions"] = [p for p in self.st["positions"] if p["cid"] != pos["cid"]]
        proceeds = exit_proceeds(pos, exit_net, reason)
        pnl = round((proceeds - pos["entry_net"]) * pos["qty"] * 100.0, 2)
        pos = dict(pos) if keep_open else pos
        _xc = self.ctx.get(pos["symbol"]) or {}
        pos["wall_tags_exit"] = self.wall_tags(pos["symbol"], _xc.get("price"), pos.get("em_entry") or (_xc.get("em") or {}).get("em"))
        pos.update(exit_net=round(exit_net, 4), exit_ct=now.isoformat(timespec="seconds"), exit_reason=reason, pnl=pnl,
                   external=external)
        pos.pop("pending_exit", None)
        self.st["closed"].append(pos)
        self._log_fill("exit", pos, q or {}, exit_net, pos["qty"], now)
        self.log("EXIT_FILLED", cid=pos["cid"], structure=pos["plan"]["structure"], reason=reason, net=exit_net, pnl=pnl)
        self._append_trade(pos)

    def _append_trade(self, pos: dict) -> None:
        src = {"setup_type": pos.get("label"), "tag": pos["strategy"]}
        tags = PM.trade_tags(src, "Daily paper runner")
        pnl = pos.get("pnl") or 0
        row = {"trade_id": f"DPR-{self.session.strftime('%m%d')}-{pos['cid']}", "ticket_id": pos["cid"],
               "execution_source": "alpaca_paper" if self.mode == "live" else f"{self.mode}_fake_broker",
               "strategy": pos["strategy"], "strategy_label": pos.get("label"), "symbol": pos["symbol"],
               "structure": pos["plan"]["structure"],
               "instrument": "option_debit_spread" if pos["plan"]["structure"] == "vertical" else ("option_call" if pos["plan"]["right"] == "C" else "option_put"),
               "direction": pos["direction"], "qty": pos["qty"], "opened_ct": pos["filled_ct"], "closed_ct": pos.get("exit_ct"),
               "entry_price": pos["entry_net"], "exit_price": pos.get("exit_net"), "realized_pnl_dollars": pnl,
               "worst_case_usd": pos["worst_case"], "exit_reason": pos.get("exit_reason"),
               "outcome": "win" if pnl > 0 else ("loss" if pnl < 0 else "flat"),
               "contract_label": plan_label(pos["plan"]), "mae_mfe": pos.get("mae_mfe"),
               "wall_tags_entry": pos.get("wall_tags_entry"), "wall_tags_exit": pos.get("wall_tags_exit"),   # log-only tags
               "take_profit_underlying": pos.get("tp_underlying"), "take_profit_basis": pos.get("tp_source"),
               "entry_tag": pos.get("entry_tag"), "entry_composite": pos.get("entry_composite"),
               "entry_trend_confirmed": pos.get("entry_trend_confirmed"), "entry_gate_margin": pos.get("entry_gate_margin"),
               "entry_number": pos.get("entry_number"), **tags}
        self.track_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.track_path, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")


    # ------------------------------------------------------------ lone legs (CIO policy, Dec 15)
    def wake_once(self, now: datetime, key: str, label: str, note: str) -> Optional[dict]:
        sig = "once:" + key
        if sig in self.st["wake_sigs"]:
            return None
        self.st["wake_sigs"].append(sig)
        payload = {"event": "paper_runner_wake", "is_ceo_decision": False, "session": self.session.isoformat(),
                   "ct": now.isoformat(timespec="seconds"), "checkpoint": label, "regime_flip": [], "armed": [], "note": note}
        res = self.wake_fn(payload) or {}
        self.log("CIO_WAKE", result=res.get("status"), reason=label)
        return res

    @staticmethod
    def _held(live: Dict[str, float], leg: dict) -> float:
        v = float(live.get(leg["occ"], 0.0) or 0.0)
        return max(v, 0.0) if leg["side"] == "buy" else max(-v, 0.0)

    def lone_leg_check(self, now: datetime, killed: Optional[dict]) -> None:
        """Every loop: a spread whose broker position has only ONE leg is handled at once (short: buy back; long: keep)."""
        vs = [p for p in self.st["positions"] if p["plan"].get("structure") == "vertical" and len(p["plan"].get("legs") or []) == 2]
        if not vs:
            return
        try:
            live = RO.read_positions(self.req)
        except RO.BrokerReadError:
            return
        for pos in vs:
            lo, sh = pos["plan"]["legs"][0], pos["plan"]["legs"][1]
            if (self._held(live, lo) > 0) != (self._held(live, sh) > 0):
                self._lone_leg(pos, live, {}, now, killed=bool(killed))

    def _lone_leg(self, pos: dict, live: Dict[str, float], q: Dict[str, dict], now: datetime, killed: bool) -> dict:
        plan = pos["plan"]
        lo, sh = plan["legs"][0], plan["legs"][1]
        try:                                                    # confirm on a fresh read: one lagging row is not a lone leg
            self.sleep(2)
            live = RO.read_positions(self.req)
            pend = RO.read_open_orders(self.req, lo["occ"]) + RO.read_open_orders(self.req, sh["occ"])
        except RO.BrokerReadError as e:
            self.log("LONE_LEG_CHECK_BROKER_READ_FAILED", cid=pos["cid"], err=str(e)[:160])
            return {"action": "broker_read_failed"}
        hl, hs = self._held(live, lo), self._held(live, sh)
        if (hl > 0) == (hs > 0):
            return {"action": "not_lone"}
        if pend:
            self.log("LONE_LEG_WORKING_ORDER", cid=pos["cid"], n=len(pend))
            return {"action": "pending"}
        label = pos.get("label") or pos["symbol"]
        if hs > 0:
            return self._lone_short(pos, sh, lo, hs, now, killed or bool(RO.is_killed([self.run_dir], root=self.root)), label)
        return self._lone_long(pos, lo, hl, now, label)

    def _leg_mid(self, occ: str, now: datetime) -> Optional[float]:
        try:
            v = (self.data.quotes([occ], now) or {}).get(occ)
        except Exception:
            v = None
        return None if not v or v.get("mid") is None else float(v["mid"])

    def _lone_short(self, pos: dict, sh: dict, lo: dict, held: float, now: datetime, killed: bool, label: str) -> dict:
        """Lone SHORT: never leave it uncovered. Buy it back reduce-only (never more than held) with a marketable limit at
        mid +10%, up to 3 tries. This is the ONE order allowed while the kill flag is set (CIO, Dec 15): it only closes the
        uncovered short leg, never opens, never touches a long, a spread exit or an entry. Never re-opens the long leg."""
        key = pos["cid"]
        if killed and not pos.get("kill_exception_logged"):
            pos["kill_exception_logged"] = True
            self.log("KILL_EXCEPTION_SHORT_COVER", cid=pos["cid"], contract=sh["occ"],
                     note="kill flag is set; buying back ONLY the uncovered short leg, reduce-only")
            self.wake_once(now, key + ":kill_exception", "kill-flag exception: short cover",
                           f"{label}: the kill flag is set and only the short leg is open at the broker; buying it back reduce-only (the one permitted order under the kill flag).")
        intended = min(held, float(pos["qty"]))
        for attempt in range(1, LONE_SHORT_RETRIES + 1):
            mid = self._leg_mid(sh["occ"], now)
            if mid is None or mid <= 0:
                self.log("LONE_SHORT_NO_QUOTE", cid=pos["cid"], attempt=attempt)
                continue
            lim = max(round(mid * (1.0 + LONE_SHORT_PAD), 2), 0.01)
            r = RO.guarded_exit(self.req, sh["occ"], intended, exit_side="buy", log=self.log, tag=pos["cid"],
                                run_dirs=[self.run_dir], root=self.root, sleep=self.sleep, allow_under_kill=True,
                                build_order=lambda qq, o=sh["occ"], lm=lim: {"symbol": o, "qty": str(int(qq)), "side": "buy", "type": "limit",
                                                                              "limit_price": f"{lm:.2f}", "time_in_force": "day",
                                                                              "position_intent": "buy_to_close"})
            act = r.get("action")
            if act == "not_long":
                self.log("LONE_SHORT_ALREADY_FLAT", cid=pos["cid"])
                self._book_exit(pos, 0.0, "lone short leg no longer held (closed outside the runner)", now, external=True)
                return {"action": "not_held"}
            if act != "sent":
                self.log("LONE_SHORT_BUYBACK_NOT_SENT", cid=pos["cid"], attempt=attempt, action=act)
                continue
            o = self._wait_fill(r.get("order") or {})
            if o.get("status") == "filled":
                fill = float(o.get("filled_avg_price") or lim)
                long_mid = self._leg_mid(lo["occ"], now) or 0.0
                self.log("LONE_SHORT_COVERED", cid=pos["cid"], attempt=attempt, price=fill, qty=int(float(o.get("filled_qty") or intended)))
                self._book_exit(pos, long_mid - fill, "lone short leg bought back (the long leg had already closed outside the runner; P&L approximate)",
                                now, external=True)
                self.wake_once(now, key, "lone short leg covered", f"{label}: the long leg was gone; the short leg was bought back reduce-only (attempt {attempt}). Review the P&L.")
                return {"action": "covered", "attempt": attempt}
            try:
                self.req("DELETE", f"/v2/orders/{o.get('id')}")
            except Exception:
                pass
            self.log("LONE_SHORT_BUYBACK_UNFILLED", cid=pos["cid"], attempt=attempt, limit=lim)
        self.log("LONE_SHORT_BUYBACK_FAILED", cid=pos["cid"], tries=LONE_SHORT_RETRIES)
        self.wake_once(now, key, "uncovered short leg", f"{label}: the short leg could not be bought back after {LONE_SHORT_RETRIES} tries; the runner keeps trying every loop. Needs you.")
        return {"action": "buyback_failed"}

    def _lone_long(self, pos: dict, lo: dict, held: float, now: datetime, label: str) -> dict:
        """Lone LONG: no order. It becomes a single-leg position under the ticket's own exits (structure stop, -60%
        catastrophe stop, 75-minute no-progress, 2:49 PM exits-in, 2:55 PM hard flat). Never re-opens the short leg."""
        plan = {k: v for k, v in pos["plan"].items() if k not in ("legs", "width")}
        plan.update(structure="single", legs=[dict(lo)])
        basis = (pos.get("entry_leg_mids") or {}).get(lo["occ"]) or self._leg_mid(lo["occ"], now) or pos["entry_net"]
        pos.update(plan=plan, structure="single", qty=int(min(held, float(pos["qty"]))), entry_net=round(float(basis), 4), lone_leg="long",
                   mae_mfe={"entry": basis, "low": basis, "high": basis}, be_armed=False)
        self.log("LONE_LONG_KEPT_AS_SINGLE", cid=pos["cid"], qty=pos["qty"], basis=pos["entry_net"])
        self.wake_once(now, pos["cid"], "lone long leg", f"{label}: the short leg is gone; the long leg stays open as a single-leg position under the ticket's exits (stop basis is the leg's entry price). No new order was sent.")
        return {"action": "lone_long_kept"}

    # ------------------------------------------------------------ reconciliation
    def reconcile(self) -> dict:
        self.adopt_own_positions(self.now, "recon")
        sq: Dict[str, float] = {}
        for p in self.st["positions"]:
            for l in p["plan"]["legs"]:
                sq[l["occ"]] = sq.get(l["occ"], 0.0) + (p["qty"] if l["side"] == "buy" else -p["qty"])
        closed = {l["occ"] for p in self.st["closed"] for l in p["plan"]["legs"]} - set(sq)
        return RO.run_recon(self.req, sq, self.log, extra_symbols=closed, recon_path=self.run_dir / "recon.jsonl",
                            key=f"dpr-{self.session}", now=lambda: self.now.timestamp())

    # ------------------------------------------------------------ one loop
    def tick(self, now: datetime) -> dict:
        prev = getattr(self, "_last_tick_ts", None)
        if prev is not None and now.timestamp() - prev > LOOP_PAUSE_SEC:
            # loop pause (e.g. the host was suspended): entries may only use bars that close after this resume
            self.pause_resume_ts = now.timestamp()
            self.log("LOOP_PAUSE_DETECTED", gap_sec=round(now.timestamp() - prev, 1), limit_sec=LOOP_PAUSE_SEC)
        self._last_tick_ts = now.timestamp()
        self.now = now
        killed = RO.is_killed([self.run_dir], root=self.root)
        if killed and not self.st["kill_seen"]:
            self.log("KILL_FLAG_SET_NO_ORDERS", flag="global" if "runner_control" in str(killed.get("path")) else "run folder")
            self.st["kill_seen"] = True
        elif not killed and self.st["kill_seen"]:
            self.log("KILL_FLAG_CLEARED")
            self.st["kill_seen"] = False
        self.reconcile()
        self.lone_leg_check(now, killed)
        new_bars: Dict[str, List[dict]] = {}
        for sym in SYMBOLS:
            b5 = self._bars5(sym, now)
            last = self.st["last_bar"].get(sym)
            nb = [b for b in b5 if last is None or C.bar_start(b).timestamp() > last]
            if nb:
                self.st["last_bar"][sym] = C.bar_start(nb[-1]).timestamp()
                self.ctx[sym] = self._context(sym, now, full=sym not in self.ctx)
            new_bars[sym] = nb
        if any(new_bars.values()):
            self._watch_tickets(now)
        regime = self._regime(now)
        cp = self.due_checkpoint(now)
        scored = None
        if cp:
            self.st["checkpoints_done"].append(cp)
            scored = self.score(now, f"checkpoint {cp}", cp.replace(":", ""), regime)
            self.st["signals"] = self._signal_state(regime)
            self._new_tickets(now)                      # tickets scored here are not "new" any more
            for sym, bars in new_bars.items():          # touches inside a checkpoint bar count as already seen
                self._level_touches(sym, bars)
        elif self.st["checkpoints_done"] and hm(now) < self.sched["no_new_risk"]:
            ev = self.detect_events(regime, new_bars, now)
            if ev:
                scored = self.score(now, "event: " + "; ".join(ev[:3]), now.strftime("%H%M") + "_event", regime)
        self.manage_exits(now, new_bars, killed)
        self.manage_entries(now, new_bars, killed)
        if hm(now) >= self.sched["no_new_risk"]:
            for cid, cand in list(self.st["armed"].items()):
                if cand["source"] == "ticket":
                    TI.expire_ticket(self.ledger, cid, f"no trigger by {_hm_fmt_12h(self.sched['no_new_risk'])}", self.log)
                self.st["armed"].pop(cid, None)
        self.save()
        return {"scored": scored, "new_bars": {k: len(v) for k, v in new_bars.items()}}

    def _watch_tickets(self, now: datetime) -> None:
        """Every new bar: disarm / kill levels of every issued zone ticket, armed or not, from the session's own bars."""
        try:
            tickets = self.data.tickets(now)
        except Exception as e:
            self.log("TICKET_LOAD_FAILED", err=str(e)[:160])
            return
        for t in tickets:
            iss = t.get("issued")
            if (iss is not None and iss > now) or (t.get("trigger") or {}).get("kind") != "zone_close":
                continue
            if self.ledger.is_terminal(t["cid"]):
                continue
            self._history_check(t, (self.ctx.get(t.get("symbol")) or {}).get("bars5") or self._bars5(t["symbol"], now), now,
                                after_ts=iss.timestamp() if isinstance(iss, datetime) else None)

    # ------------------------------------------------------------ end of day
    def finish(self, now: datetime) -> dict:
        self.now = now
        rows = self.st["closed"]
        by: Dict[str, dict] = {}
        by_struct: Dict[str, dict] = {}
        for p in rows:
            s = by.setdefault(p["strategy"], {"label": S.STRATEGY_LABELS.get(p["strategy"], p["strategy"]), "trades": 0, "wins": 0, "pnl": 0.0})
            s["trades"] += 1
            s["wins"] += 1 if (p.get("pnl") or 0) > 0 else 0
            s["pnl"] = round(s["pnl"] + (p.get("pnl") or 0), 2)
            st_key = (p.get("plan") or {}).get("structure") or p.get("structure") or "vertical"
            bs = by_struct.setdefault(st_key, {"trades": 0, "wins": 0, "pnl": 0.0})
            bs["trades"] += 1
            bs["wins"] += 1 if (p.get("pnl") or 0) > 0 else 0
            bs["pnl"] = round(bs["pnl"] + (p.get("pnl") or 0), 2)
        card = {"session": self.session.isoformat(), "built_ct": now.isoformat(timespec="seconds"), "mode": self.mode,
                "trades": len(rows), "wins": sum(1 for p in rows if (p.get("pnl") or 0) > 0),
                "pnl": round(sum(p.get("pnl") or 0 for p in rows), 2), "by_strategy": by, "by_structure": by_struct,
                "open_positions_left": len(self.st["positions"]), "checkpoints": self.st["checkpoints_done"],
                "scorings": len(self.st["scorings"])}
        # Sit-out score for today (display only): realized P&L vs $0 for staying flat, and the A-grade / quota split.
        _day = {"trades": len(rows), "pnl": card["pnl"], "flat": 0.0, "vs_flat": card["pnl"],
                "result": "ahead" if card["pnl"] > 0 else ("behind" if card["pnl"] < 0 else "even"),
                "target": "under" if len(rows) < PM.DAILY_TARGET_MIN else ("over" if len(rows) > PM.DAILY_TARGET_MAX else "in")}
        for _k in (PM.TAG_A, PM.TAG_QUOTA, PM.TAG_NONE):
            _rs = [p for p in rows if PM.row_tag(p) == _k]
            _day[_k] = {"trades": len(_rs), "pnl": round(sum(p.get("pnl") or 0 for p in _rs), 2)}
        card["sitout_today"] = _day
        try:
            trades = [json.loads(l) for l in Path(self.track_path).read_text().splitlines() if l.strip()]
            card["week"] = PM.build_scorecard(trades, now).get("week")
            wk: Dict[str, dict] = {}
            wk_struct: Dict[str, dict] = {}
            ws = PM.week_start_ct(now)
            for t in trades:
                if not str(t.get("trade_id", "")).startswith("DPR-"):
                    continue
                d = PM._ct_dt(t.get("closed_ct"))
                if d is None or d < ws:
                    continue
                s = wk.setdefault(t.get("strategy") or "unknown", {"trades": 0, "wins": 0, "pnl": 0.0})
                s["trades"] += 1
                s["wins"] += 1 if (t.get("realized_pnl_dollars") or 0) > 0 else 0
                s["pnl"] = round(s["pnl"] + (t.get("realized_pnl_dollars") or 0), 2)
                st_key = t.get("structure") or ("vertical" if t.get("instrument") == "option_debit_spread" else "single")
                ws_ = wk_struct.setdefault(st_key, {"trades": 0, "wins": 0, "pnl": 0.0})
                ws_["trades"] += 1
                ws_["wins"] += 1 if (t.get("realized_pnl_dollars") or 0) > 0 else 0
                ws_["pnl"] = round(ws_["pnl"] + (t.get("realized_pnl_dollars") or 0), 2)
            card["week_by_strategy"] = wk
            card["week_by_structure"] = wk_struct
        except FileNotFoundError:
            pass
        self._write("scorecard.json", card)
        self.log("RUNNER_DONE", trades=card["trades"], pnl=card["pnl"], open_left=card["open_positions_left"])
        self.save()
        return card

    def _pos_view(self, p: dict) -> dict:
        return {"cid": p["cid"], "symbol": p["symbol"], "structure": (p.get("plan") or {}).get("structure") or p.get("structure"), "plan": plan_label(p["plan"]), "qty": p["qty"],
                "entry_net": p["entry_net"], "worst_case": p["worst_case"], "filled_ct": p["filled_ct"]}


# ---------------------------------------------------------------- live session
def engine_order_guard(root: Optional[Path] = None) -> Optional[str]:
    """One order path: refuse to start while the engine tick may still place paper ticket orders. Returns a plain message or None."""
    import _engine_flag as EF
    if EF.enabled(root or ROOT):
        return ("Not starting: the engine tick is still allowed to place paper ticket orders (" + EF.how(root or ROOT) +
                "). Turn that off first so the daily runner is the only order path.")
    return None


def run_live(args) -> int:
    import fcntl
    now = datetime.now(CT)
    session = now.date()
    broker = PaperBroker()
    cal = resolve_session_calendar(session, broker=broker)
    if not cal["is_trading_day"]:
        print(f"not a trading day ({cal['reason']}): nothing to do")
        return 0
    sched = cal["schedule"]
    if hm(now) >= sched["session_end"]:
        print(f"after the close ({_hm_fmt_12h(sched['session_end'])} CT): nothing to do")
        return 0
    msg = engine_order_guard()
    if msg:
        print(msg)
        return 3
    lock = open("/tmp/horsey_daily_paper_runner.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another daily paper runner is already running: exit")
        return 0
    run_dir = ROOT / "pod" / "paper_runs" / session.isoformat()
    data = LiveData(session)
    data.cache_dir = run_dir
    if getattr(args, "no_tickets", False):
        # strategy modules only: Tactician tickets stay with the RTH engine (one execution path per ticket)
        data.tickets = lambda *a, **k: []
    r = DailyPaperRunner(session, data, broker, run_dir=run_dir,
                         track_path=ROOT / "pod" / "track_record" / "trades.jsonl", mode="live",
                         session_close_ct=sched["session_end"])
    while hm(datetime.now(CT)) < sched["open_ct"]:
        time.sleep(15)
    r.start(datetime.now(CT))
    if sched["is_early_close"]:
        r.log("EARLY_CLOSE_SCHEDULE", close_ct=f"{sched['session_end'][0]:02d}:{sched['session_end'][1]:02d}",
              no_new_risk=f"{sched['no_new_risk'][0]:02d}:{sched['no_new_risk'][1]:02d}",
              zero_dte_flat=f"{sched['zero_dte_flat'][0]:02d}:{sched['zero_dte_flat'][1]:02d}",
              exits_in=f"{sched['exits_in'][0]:02d}:{sched['exits_in'][1]:02d}",
              hard_flat=f"{sched['hard_flat'][0]:02d}:{sched['hard_flat'][1]:02d}",
              source=cal["source"])
    while True:
        now = datetime.now(CT)
        if hm(now) >= sched["session_end"] and not r.st["positions"]:
            break
        if hm(now) >= sched["loop_hard_stop"]:
            break
        try:
            r.tick(now)
        except Exception as e:
            r.log("TICK_ERROR", err=str(e)[:300])
        time.sleep(LOOP_SEC)
    r.finish(datetime.now(CT))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Horsey daily multi-strategy paper runner (paper host only)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    rn = sp.add_parser("run", help="live paper session (08:30-15:00 CT)")
    rn.add_argument("--no-tickets", action="store_true", help="strategy modules only; leave Tactician tickets to the RTH engine")
    rp = sp.add_parser("replay", help="offline replay with a fake broker (no orders)")
    rp.add_argument("--date", default="2026-12-11")
    rp.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run_live(a)
    import daily_paper_replay as DR
    return DR.main_replay(a.date, a.out)


if __name__ == "__main__":
    sys.exit(main())
