#!/usr/bin/env python3
"""Thin stand-ins for the parallel job's modules (scripts/_verticals.py, scripts/_entry_gates.py, scripts/_fill_log.py).

The daily paper runner imports the real modules when they exist and falls back to these only when they do not, so the
runner, its tests and the Dec 11 replay can run before the real modules land. Every stand-in is conservative: it can
refuse, shrink or flag, never widen a cap. Remove once the real modules are on main.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime
from typing import Any, Dict, List, Optional

PER_TICKET_CAP = 550.0
PAIR_CAP = 825.0
WIDTH = {"SPY": 5.0, "IWM": 2.0}           # CIO Dec 13: SPY $3-5, IWM $1-2 further out
FOMC_DECISION_DAYS_2026 = {"2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16",
                           "2026-10-28", "2026-12-09"}
FOMC_BLACKOUT_FROM = (12, 0)               # decision days: no new entries from 12:00 CT (stand-in, conservative)


def occ(u: str, expiry: date, right: str, k: float) -> str:
    return f"{u}{expiry.strftime('%y%m%d')}{right}{int(round(float(k) * 1000)):08d}"


# ------------------------------------------------------------------ verticals
def default_strikes(symbol: str, spot: float, right: str):
    long_k = float(round(spot))
    w = WIDTH.get(symbol.upper(), 2.0)
    return long_k, (long_k + w if right == "C" else long_k - w)


def build_vertical(symbol: str, expiry: date, right: str, long_k: float, short_k: float) -> dict:
    return {"structure": "vertical", "underlying": symbol.upper(), "expiry": expiry.isoformat(), "right": right,
            "width": abs(short_k - long_k),
            "legs": [{"occ": occ(symbol, expiry, right, long_k), "strike": long_k, "side": "buy"},
                     {"occ": occ(symbol, expiry, right, short_k), "strike": short_k, "side": "sell"}]}


def net_mid(long_q: Optional[dict], short_q: Optional[dict]) -> Optional[float]:
    if not long_q or not short_q or long_q.get("mid") is None or short_q.get("mid") is None:
        return None
    return round(float(long_q["mid"]) - float(short_q["mid"]), 4)


def worst_case(net_debit: float, qty: int) -> float:
    return round(float(net_debit) * int(qty) * 100.0, 2)


def size_vertical(net_debit: float, cap: float = PER_TICKET_CAP, floor_one: bool = True) -> int:
    """Largest qty with net debit x qty x 100 <= cap; the 1-contract floor never overrides the cap (0 = skip)."""
    if not net_debit or net_debit <= 0:
        return 0
    q = int(math.floor(cap / (float(net_debit) * 100.0) + 1e-9))
    return max(q, 0) if not floor_one else (q if q >= 1 else 0)


def pair_cap_ok(existing_same_dir_other_symbol: float, new_worst: float, cap: float = PAIR_CAP) -> bool:
    return float(existing_same_dir_other_symbol) + float(new_worst) <= cap + 1e-9


def mleg_order_payload(vert: dict, qty: int, limit: float, coid: str) -> dict:
    return {"order_class": "mleg", "qty": str(int(qty)), "type": "limit", "limit_price": f"{float(limit):.2f}",
            "time_in_force": "day", "client_order_id": coid,
            "legs": [{"symbol": vert["legs"][0]["occ"], "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_open"},
                     {"symbol": vert["legs"][1]["occ"], "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_open"}]}


def close_payload(vert: dict, qty: int, limit: Optional[float], coid: str) -> dict:
    b = {"order_class": "mleg", "qty": str(int(qty)), "type": "limit" if limit is not None else "market",
         "time_in_force": "day", "client_order_id": coid,
         "legs": [{"symbol": vert["legs"][0]["occ"], "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_close"},
                  {"symbol": vert["legs"][1]["occ"], "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_close"}]}
    if limit is not None:
        b["limit_price"] = f"{max(float(limit), 0.01):.2f}"
    return b


# ------------------------------------------------------------------ entry gates
def _hm(now: datetime):
    return now.hour, now.minute


def structure_gate(ticket: dict, composite: Optional[float], trend_confirmed: bool, now_ct: datetime) -> dict:
    """Debit vertical is the default. A single leg only when the ticket is trend-grade (|composite| >= 0.89 with a
    confirmed trend); a 0DTE single only before 12:00 CT."""
    want = str(ticket.get("structure") or "vertical").lower()
    if want != "single":
        return {"ok": True, "structure": "vertical", "reason": "debit vertical (default)"}
    if composite is None or abs(composite) < 0.89 or not trend_confirmed:
        return {"ok": False, "structure": "single", "reason": "single leg needs a trend-grade composite (0.89 or more) with a confirmed trend"}
    if int(ticket.get("dte") or 0) == 0 and _hm(now_ct) >= (12, 0):
        return {"ok": False, "structure": "single", "reason": "same-day single legs only before noon"}
    return {"ok": True, "structure": "single", "reason": "trend-grade single leg"}


def time_gate(now_ct: datetime, is_0dte: bool) -> dict:
    if _hm(now_ct) >= (14, 30):
        return {"ok": False, "reason": "no new risk after 2:30 PM"}
    if _hm(now_ct) < (8, 30):
        return {"ok": False, "reason": "before the open"}
    return {"ok": True, "reason": "inside the entry window"}


def fomc_blackout(now_ct: datetime) -> dict:
    if now_ct.date().isoformat() in FOMC_DECISION_DAYS_2026 and _hm(now_ct) >= FOMC_BLACKOUT_FROM:
        return {"blocked": True, "reason": "Fed decision day entry blackout"}
    return {"blocked": False, "reason": ""}


def month_end_half(now_ct: datetime) -> dict:
    d = now_ct.date()
    nxt = d
    from datetime import timedelta
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    if nxt.month != d.month:
        return {"factor": 0.5, "reason": "month-end: half size"}
    return {"factor": 1.0, "reason": ""}


def expected_move_gate(direction: str, trigger_level: float, anchor: Optional[float], em: Optional[float]) -> dict:
    """Refuse when the expected move is unavailable (fail closed) or the trigger sits beyond the 1-sigma band around the
    session open (the move is already spent)."""
    if not em or anchor is None:
        return {"ok": False, "reason": "expected move unavailable"}
    if direction == "long" and trigger_level > anchor + em:
        return {"ok": False, "reason": "trigger is above the 1-sigma expected move"}
    if direction == "short" and trigger_level < anchor - em:
        return {"ok": False, "reason": "trigger is below the 1-sigma expected move"}
    return {"ok": True, "reason": "inside the expected move"}


def premium_stop_gate(*_a: Any, **_k: Any) -> dict:
    return {"ok": True, "reason": "not evaluated (stand-in; the firewall module is pending)"}


def one_expression_per_view(cand: dict, others: List[dict]) -> dict:
    for o in others:
        if o.get("cid") != cand.get("cid") and o.get("symbol") == cand.get("symbol") and o.get("direction") == cand.get("direction"):
            return {"ok": False, "reason": "one position per view: same symbol and direction already working"}
    return {"ok": True, "reason": ""}


# ------------------------------------------------------------------ fill log
def log_fill(path: str, record: Dict[str, Any]) -> None:
    with open(path, "a") as f:
        f.write(json.dumps(record, default=str) + "\n")


class MaeMfeTracker:
    def __init__(self, entry: float):
        self.entry = float(entry); self.lo = self.hi = float(entry)

    def update(self, value: Optional[float]) -> None:
        if value is None:
            return
        self.lo = min(self.lo, float(value)); self.hi = max(self.hi, float(value))

    def to_dict(self) -> dict:
        return {"entry": self.entry, "mae": round(self.lo - self.entry, 4), "mfe": round(self.hi - self.entry, 4),
                "low": self.lo, "high": self.hi}
