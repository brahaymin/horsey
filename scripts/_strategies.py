#!/usr/bin/env python3
"""Setup generators for the daily paper runner: Tactician ticket files + three rule-based strategy modules.

Every generator returns CANDIDATE dicts. A candidate states its trigger as a completed-5m-close condition on a fixed
level chosen at scoring time; the runner never moves that level, never flips the direction and never changes a
ticket's contract or structure (scripts/_ticket_integrity.py). Strategy rules come from the CIO's specs
(pro_trader_engine_spec_v1 3.2-3.4, gamma_regime_rulebook_v1, market_mechanics_v1); nothing here sizes or sends orders.

Strategy modules (tag -> rule):
  opening_range_break      after 09:00 CT, |composite| >= 0.89 with a confirmed trend: 5m close beyond the 30-minute
                           opening range in the composite's direction. Stop: 5m close back through VWAP.
  vwap_2sd_continuation    first touch of VWAP +/- 2 sd in the composite's direction (no earlier 5m close beyond the
                           band today), |composite| >= 0.89: 5m close beyond the band. Stop: back inside +/- 1 sd.
  composite_swing          |composite| >= 1.09 (TRADE) with a confirmed trend: 1-2DTE, 5m close beyond the last
                           completed bar's extreme. Stop: 5m close back through VWAP.
Default structure for standard LEAN (0.89 <= |composite| < 1.09) or unconfirmed-trend setups is the 1-2DTE debit
vertical. Strongest confirmed-trend setups (TRADE grade: |composite| >= 1.09 with trend_confirmed) use single-leg
directional calls/puts (1-2DTE, or 0DTE strictly before 12:00 PM CT per structure_gate; capped at 1-3 contracts).
"""
from __future__ import annotations

import glob
import json
import os
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

import _composite as C

STRATEGY_LABELS = {
    "tactician_ticket": "Tactician ticket",
    "opening_range_break": "Opening-range break with trend",
    "vwap_2sd_continuation": "VWAP 2-sigma first-touch continuation",
    "composite_swing": "1-2 day swing on a strong composite",
}
NUM = r"(\d+(?:\.\d+)?)"
SINGLE_MAX_CONTRACTS = 3


def select_structure(composite: Any, trend_confirmed: bool) -> str:
    """1-2 DTE debit vertical is the default for standard LEAN setups (0.89 <= |composite| < 1.09) and any
    unconfirmed trend. Strongest confirmed-trend setups (TRADE grade: |composite| >= 1.09 with trend_confirmed)
    use single-leg directional calls/puts (CEO paper authorization, Dec 20)."""
    try:
        x = abs(float(composite))
    except (TypeError, ValueError):
        return "vertical"
    return "single" if (x >= C.TRADE_CUT - 1e-12 and bool(trend_confirmed)) else "vertical"


def next_trading_day(d: date, n: int = 1) -> date:
    """n weekdays after d (exchange holidays are not modelled; an expiry that does not list is skipped at quote time)."""
    out = d
    while n > 0:
        out += timedelta(days=1)
        if out.weekday() < 5:
            n -= 1
    return out


def _cid(strategy: str, sym: str, direction: str, session: date, n: int = 1) -> str:
    return f"{strategy.upper().replace('_', '-')}-{sym}-{direction.upper()}-{session.strftime('%m%d')}-{n}"


def _target(c: float, direction: str, dist: float, walls: Optional[dict] = None) -> float:
    """Price target = c +/- dist (a fraction of the expected move). Walls are LOG-ONLY (CIO firewall policy, Dec 15): the
    'walls' argument is accepted for call compatibility and is deliberately ignored."""
    t = c + dist if direction == "long" else c - dist
    return round(t, 2)


def _base(strategy, sym, direction, session, trigger_level, invalidate, target, dte, comp, now, extra=None,
          structure: Optional[str] = None):
    struct = structure if structure is not None else select_structure(comp.get("composite"), bool(comp.get("trend_confirmed")))
    d = {
        "cid": _cid(strategy, sym, direction, session), "source": "strategy", "strategy": strategy,
        "label": STRATEGY_LABELS[strategy], "symbol": sym, "direction": direction, "right": "C" if direction == "long" else "P",
        "trigger": {"op": ">" if direction == "long" else "<", "level": round(float(trigger_level), 2), "kind": "close"},
        "invalidate": {"op": "<" if direction == "long" else ">", "level": round(float(invalidate), 2)},
        "target": target, "dte": dte, "structure": struct, "fade": False,
        "composite": comp.get("composite"), "grade": comp.get("grade"), "trend_confirmed": bool(comp.get("trend_confirmed")),
        "scored_ct": now.isoformat(timespec="seconds"),
    }
    if extra:
        d.update(extra)
    return d


def strategy_candidates(sym: str, comp: Dict[str, Any], walls: Optional[dict], session: date, now: datetime,
                        bars5: List[dict]) -> List[dict]:
    """Rule-based setups for one symbol from its OWN composite / bars (never another symbol's data). 'walls' is log-only and unused."""
    out: List[dict] = []
    if comp.get("composite") is None:
        return out
    ind = comp["indicators"]; em = comp["em"]; c = ind["price"]; x = float(comp["composite"])
    direction = "long" if x > 0 else "short"
    hm = (now.astimezone(C.CT).hour, now.astimezone(C.CT).minute)
    trend = bool(comp.get("trend_confirmed"))
    # opening-range break with trend
    if hm >= C.OR_END and ind.get("or30_high") is not None and abs(x) >= C.LEAN_CUT and trend:
        lvl = ind["or30_high"] if direction == "long" else ind["or30_low"]
        out.append(_base("opening_range_break", sym, direction, session, lvl, ind["vwap"],
                         _target(c, direction, 0.5 * em, walls), 1, comp, now))
    # VWAP +/- 2 sd first-touch continuation
    if abs(x) >= C.LEAN_CUT and ind.get("vwap_sd"):
        band = ind["upper_2sd"] if direction == "long" else ind["lower_2sd"]
        one_sd = ind["vwap"] + (ind["vwap_sd"] if direction == "long" else -ind["vwap_sd"])
        prior_closes_beyond = [b for b in bars5[:-1] if (float(b["c"]) > band if direction == "long" else float(b["c"]) < band)]
        touched = ind["session_high"] >= band if direction == "long" else ind["session_low"] <= band
        if touched and not prior_closes_beyond:
            out.append(_base("vwap_2sd_continuation", sym, direction, session, band, one_sd,
                             _target(band, direction, 0.4 * em, walls), 1, comp, now))
    # 1-2DTE swing on a strong composite
    if abs(x) >= C.TRADE_CUT and trend and bars5:
        last = bars5[-1]
        lvl = float(last["h"]) if direction == "long" else float(last["l"])
        out.append(_base("composite_swing", sym, direction, session, lvl, ind["vwap"],
                         _target(c, direction, 1.0 * em, walls), 2 if hm >= (12, 0) else 1, comp, now))
    return out


# ------------------------------------------------------------------ Tactician ticket files
def ticket_files(root: str, session: date) -> List[str]:
    return sorted(glob.glob(os.path.join(root, "pod", "intraday_tape_gamma", f"{session.isoformat()}_paper_tickets*.json")))


def _issued(j: dict, session: date, tz) -> Optional[datetime]:
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*CT", str(j.get("quote_timestamp", "")))
    if not m:
        return None
    return datetime(session.year, session.month, session.day, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), tzinfo=tz)


def parse_ticket(j: dict, session: date, tz=C.CT) -> dict:
    """Tactician ticket JSON -> candidate. Trigger text is parsed only when it is a plain completed-5m-close of a stated
    level, or the zone-then-close-back pattern; anything else is marked no_fit (the runner expires it, never guesses)."""
    tid = j["ticket_id"]
    cand: Dict[str, Any] = {"cid": tid, "source": "ticket", "strategy": "tactician_ticket", "label": STRATEGY_LABELS["tactician_ticket"],
                            "ticket": j, "fade": bool(re.search(r"fade|rejection|pin", str(j.get("setup_type", "")), re.I))}
    m = re.search(r"^(\w+)\s+" + NUM + r"([CP])\s+exp\s+(\d{4})-(\d\d)-(\d\d)", str(j.get("contract", "")))
    if not m:
        cand.update(no_fit="contract text not parseable", symbol=str(j.get("symbol") or "?"))
        return cand
    u, k, right, yy, mm, dd = m.groups()
    exp = date(int(yy), int(mm), int(dd))
    cand.update(symbol=u, right=right, direction="long" if right == "C" else "short",
                contract={"underlying": u, "strike": float(k), "right": right, "expiry": exp.isoformat()},
                dte=(exp - session).days if exp >= session else -1,
                structure=str(j.get("structure") or "single").lower(), issued=_issued(j, session, tz))
    legs = j.get("legs")
    if isinstance(legs, list) and len(legs) == 2:
        cand["structure"] = "vertical"; cand["legs"] = legs
    try:
        cand["invalidate"] = {"op": "<" if right == "C" else ">", "level": float(j["underlying_stop"])}
        cand["target"] = float(j["target_underlying"])
        cand["ticket_qty"] = int(j.get("contracts") or 1)
    except (KeyError, TypeError, ValueError):
        cand["no_fit"] = "stop / target fields missing"
        return cand
    txt = str(j.get("underlying_trigger", ""))
    zone = re.search(r"(?:into|down into|up into)\s+" + NUM + r"\s*-\s*" + NUM, txt)
    back = re.search(r"CLOSES back\s+(above|below)\s+" + NUM, txt, re.I)
    simp = re.search(r"CLOSES\s+(above|below)\s+" + NUM, txt, re.I)
    if zone and back:
        zl, zh = sorted((float(zone.group(1)), float(zone.group(2))))
        up = back.group(1).lower() == "above"; lvl = float(back.group(2))
        z: Dict[str, Any] = {"zl": zl, "zh": zh, "dir": "up" if up else "down", "level": lvl}
        if up:
            md = re.search(r"closed a 5-min bar below\s+" + NUM, txt)
            z["disarm_below"] = float(md.group(1)) if md else cand["invalidate"]["level"]
        else:
            mr = re.search(r"without a 5-min close above\s+" + NUM, txt)
            mk = re.search(r"closed a 5-min bar above\s+" + NUM, txt)
            z["reset_above"] = float(mr.group(1)) if mr else cand["invalidate"]["level"]
            z["kill_above"] = float(mk.group(1)) if mk else None
        cand["trigger"] = {"op": ">" if up else "<", "level": lvl, "kind": "zone_close", "zone": z}
    elif simp and not zone and not re.search(r"vwap|reclaim|volume|rvol", txt, re.I):
        above = simp.group(1).lower() == "above"
        cand["trigger"] = {"op": ">" if above else "<", "level": float(simp.group(2)), "kind": "close"}
    else:
        cand["no_fit"] = "trigger text is not a plain completed 5-minute close of a stated level"
    return cand


def load_tickets(root: str, session: date) -> List[dict]:
    out = []
    for f in ticket_files(root, session):
        try:
            with open(f) as fh:
                j = json.load(fh)
        except Exception:
            continue
        for t in (j.get("tickets") if isinstance(j, dict) else j) or []:
            if isinstance(t, dict) and t.get("ticket_id"):
                c = parse_ticket(t, session)
                c["file_generated"] = (j.get("generated") if isinstance(j, dict) else None)
                out.append(c)
    return out
