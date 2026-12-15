#!/usr/bin/env python3
"""Paper data-collection mode helpers (Dec 11 2026). Pure functions, no network, no broker calls.

1) paper_min_one_contract  - PAPER-ONLY one-contract floor. Default OFF. Only a literal JSON true in
   pod/risk/limits.json -> "paper_engine" turns it on (CEO approval recorded there). R21 and the stacked
   half-size factors are still computed and logged; the floor only stops a paper entry from sizing to 0
   when the full (unfactored) size was at least 1. It can never raise a size above the staged size, and
   it never applies unless the caller proves a paper context (paper host, no live/real-money marker).
2) Paper universe: SPY and IWM, 0DTE-5DTE. IWM is listed, but the engine's bars, relative-volume and wall
   feeds are SPY-only, so IWM is held (fail closed) until an IWM feed exists (FEED_READY).
3) Trade tags and the weekly paper scorecard builder.
4) Sit-out score (Dec 15 2026, CIO request, display and record-keeping ONLY): each day's realized paper P&L against
   the $0 you get by staying flat, a running "trades vs sitting out" total, and the A-grade / quota tag (entry_grade).
   Nothing here feeds any entry, exit, risk or sizing decision.
"""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

PAPER_HOST_MARK = "paper-api.alpaca.markets"
LIVE_MARKERS = ("live", "real", "robinhood", "margin")
DEFAULT_UNIVERSE = ("SPY", "IWM")
FEED_READY = frozenset({"SPY"})     # underlyings whose bars / RVOL / walls the engine actually has
MAX_DTE = 5

OCC_RE = re.compile(r"\b[A-Z]{1,6}\d{6}[CP]\d{8}\b")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


# ------------------------------------------------------------------ floor
def flag_from_config(cfg: Optional[dict]) -> bool:
    """Only a literal JSON true turns the floor on (anything else, including "true" or 1, is off)."""
    return isinstance(cfg, dict) and cfg.get("paper_min_one_contract") is True


def load_flag(limits_path) -> bool:
    try:
        doc = json.loads(Path(limits_path).read_text(encoding="utf-8"))
        sec = doc.get("paper_engine") if isinstance(doc, dict) else None
        return flag_from_config(sec)
    except Exception:
        return False


def is_paper_context(host: Optional[str], ticket: Optional[dict] = None) -> bool:
    """True only for the Alpaca PAPER host and a ticket carrying no live / real-money marker.
    Unknown host => False (fail closed)."""
    if not isinstance(host, str) or PAPER_HOST_MARK not in host.lower():
        return False
    t = ticket or {}
    if t.get("live") is True or t.get("real_money") is True:
        return False
    for k in ("execution_source", "execution_mode", "account_mode", "venue", "broker", "account_type"):
        v = t.get(k)
        if isinstance(v, str) and any(m in v.lower() for m in LIVE_MARKERS):
            return False
    return True


def apply_floor(factor_sized_qty: Any, full_qty: Any, enabled: bool, paper: bool) -> Dict[str, Any]:
    """factor_sized_qty = what the stacked factors alone allow (may be 0); full_qty = the unfactored size.
    Floor to 1 only when enabled AND paper AND the unfactored size was >= 1 (so 1 <= full_qty: the floor
    never exceeds the staged size and never rescues a ticket whose own budget cannot buy a contract)."""
    try:
        q = int(factor_sized_qty)
    except Exception:
        q = 0
    try:
        full = int(full_qty)
    except Exception:
        full = 0
    if enabled is True and paper is True and q < 1 and full >= 1:
        return {"qty": 1, "floor_applied": True, "factor_sized_qty": q}
    return {"qty": q, "floor_applied": False, "factor_sized_qty": q}


# ------------------------------------------------------------------ stop policy v2 + $550 worst-case cap (paper only)
PAPER_WORST_CASE_CAP = 550.0   # premium x qty x 100 per ticket (runner4 WORST_CASE_CAP)


def stop_policy_v2_from_config(cfg: Optional[dict]) -> bool:
    """Stop policy v2 is the PAPER default only when paper_engine.stop_policy_v2 is the literal JSON true
    (CEO approval Dec 11 2026 13:17 CT). Code default is off; live paths never read this."""
    return isinstance(cfg, dict) and cfg.get("stop_policy_v2") is True


def load_stop_policy_v2(limits_path) -> bool:
    try:
        doc = json.loads(Path(limits_path).read_text(encoding="utf-8"))
        sec = doc.get("paper_engine") if isinstance(doc, dict) else None
        return stop_policy_v2_from_config(sec)
    except Exception:
        return False


def cap_worst_case(qty: Any, premium: Any, cap: float = PAPER_WORST_CASE_CAP) -> Dict[str, Any]:
    """Largest qty' <= qty with premium x qty' x 100 <= cap. Never raises a size. If even ONE contract's full
    premium exceeds the cap, returns 0 (reject) instead of the runner's max(1, ...) which could breach it.
    Unknown / non-positive premium => 0 (fail closed)."""
    try:
        q = int(qty)
    except Exception:
        q = 0
    try:
        prem = float(premium)
    except Exception:
        prem = 0.0
    if q < 1:
        return {"qty": max(q, 0) if q >= 0 else 0, "cap_applied": False, "worst_case": 0.0}
    if not (prem > 0) or prem != prem:
        return {"qty": 0, "cap_applied": True, "worst_case": None, "why": "premium unknown; fail closed"}
    max_q = int((cap + 1e-9) // (prem * 100))
    nq = max(0, min(q, max_q))
    return {"qty": nq, "cap_applied": nq != q, "worst_case": round(prem * 100 * nq, 2)}


def floor_then_cap(factor_sized_qty: Any, full_qty: Any, enabled: bool, paper: bool, premium: Any,
                  v2: bool) -> Dict[str, Any]:
    """Paper one-contract floor, then (paper + stop policy v2 only) the $550 worst-case cap."""
    fl = apply_floor(factor_sized_qty, full_qty, enabled, paper)
    out = dict(fl)
    out["worst_case_cap_applied"] = False
    if paper is True and v2 is True:
        c = cap_worst_case(fl["qty"], premium)
        out["qty"] = c["qty"]
        out["worst_case_cap_applied"] = c["cap_applied"]
        out["worst_case"] = c.get("worst_case")
    return out


# ------------------------------------------------------------------ universe
def universe_symbols(cfg: Optional[dict]) -> List[str]:
    u = (cfg or {}).get("paper_universe")
    if isinstance(u, (list, tuple)) and u and all(isinstance(x, str) and re.fullmatch(r"[A-Za-z]{1,6}", x) for x in u):
        return [x.upper() for x in u]
    return list(DEFAULT_UNIVERSE)


def feed_pending(symbol: Optional[str], cfg: Optional[dict] = None) -> bool:
    """True for a paper-universe underlying the engine has no data feed for (today: IWM)."""
    s = (symbol or "SPY").upper()
    return s in universe_symbols(cfg) and s not in FEED_READY


def dte_of(ticket: dict, today) -> Optional[int]:
    exp = ticket.get("option_expiration") or ticket.get("expiry")
    if not exp:
        return None
    try:
        return (datetime.strptime(str(exp)[:10], "%Y-%m-%d").date() - today).days
    except Exception:
        return None


def universe_gate(ticket: dict, cfg: Optional[dict], today) -> Dict[str, Any]:
    """Arm-time gate for the paper universe. ok=False => hold (fail closed), with a plain reason."""
    sym = (ticket.get("symbol") or "SPY").upper()
    if feed_pending(sym, cfg):
        return {"ok": False, "code": "FEED_PENDING",
                "why": f"{sym} is in the paper universe, but the engine's price, relative-volume and wall data are SPY-only; entry held (fail closed)"}
    if sym != "SPY" and sym in universe_symbols(cfg) and not str(ticket.get("instrument") or "stock").startswith("stock"):
        d = dte_of(ticket, today)
        if d is not None and not (0 <= d <= MAX_DTE):
            return {"ok": False, "code": "DTE_OUT_OF_RANGE",
                    "why": f"{sym} option expires in {d} days; the paper universe allows 0 to {MAX_DTE}; entry held"}
    return {"ok": True, "code": "ok", "why": ""}


# ------------------------------------------------------------------ labels
REGIME_LABELS = {
    "short_gamma_backwardation": "Short-gamma backwardation",
    "positive_gamma_contango": "Positive-gamma contango",
    "below_200sma": "Below the 200-day average",
    "unknown": "Unknown",
}
RULE_LABELS = {
    "ITT-ORB-SHORT-GAMMA": "Opening-range break, short gamma",
    "ITT-POS-GAMMA-FADE": "Positive-gamma fade",
    "PTJ-200SMA-INFLECTION": "200-day average inflection",
}


def plain_label(v: Any, default: str = "Unknown") -> str:
    """Human label for a tag value: no snake_case, OCC strings, UUIDs or paths ever reach the dashboard."""
    if v is None:
        return default
    s = str(v).strip()
    if not s or s.lower() in ("unknown", "none", "null"):
        return default
    if s.lower() == "untagged":
        return "Untagged"
    if s in REGIME_LABELS:
        return REGIME_LABELS[s]
    if s in RULE_LABELS:
        return RULE_LABELS[s]
    if OCC_RE.search(s) or UUID_RE.search(s) or "/" in s or "\\" in s or ".json" in s or ".md" in s:
        return default
    s = re.sub(r"[_]+", " ", s).strip()
    if s.isupper() and len(s) > 4:
        s = s.capitalize()
    return s[:60][0].upper() + s[1:60] if s else default


# ------------------------------------------------------------------ tag derivation
_SETUP_KEYS = ("setup_type", "setup", "leg_name", "setup_id", "leg_type", "tag", "rule_id", "setup_note", "setup_notes")
_GAMMA_SHORT = re.compile(r"short[ _-]?gamma|negative[ _-]?gamma", re.I)
_GAMMA_POS = re.compile(r"positive[ _-]?gamma|long[ _-]?gamma", re.I)
_BELOW_200 = re.compile(r"below[ _-]+(the[ _-]+)?200[ _-]?(sma|day|-day|dma)", re.I)


def _num(x) -> Optional[float]:
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


_GENERIC_TAGS = {"PAPER_TICKET", "PAPER TICKET"}


def derive_setup_type(src: dict) -> str:
    for k in _SETUP_KEYS:
        v = src.get(k)
        if isinstance(v, str) and v.strip() and v.strip().upper() not in _GENERIC_TAGS:
            return v.strip()
    return "unknown"


def derive_regime_tags(src: dict) -> List[str]:
    tags = src.get("regime_tags")
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,;|]", tags) if x.strip()]
    if isinstance(tags, list) and tags:
        return [str(t) for t in tags if str(t).strip()]
    # strictly from the row's own words and rule id
    txt = " ".join(str(src.get(k) or "") for k in ("regime", "regime_tag", "regime_note", "regime_notes", "rule_id", "setup_id",
                                                    "setup", "setup_note", "setup_notes", "tag", "leg_name", "trigger_written",
                                                    "invalidation_written", "entry_note", "note", "notes"))
    out = []
    if _GAMMA_SHORT.search(txt):
        out.append("short_gamma_backwardation")
    if _GAMMA_POS.search(txt):
        out.append("positive_gamma_contango")
    if _BELOW_200.search(txt):
        out.append("below_200sma")
    return out or ["unknown"]


def derive_active_factors(src: dict) -> List[Dict[str, Any]]:
    """[{factor, multiplier}] from what the ticket or row already records. [] when it records that no
    factor applied (size_factor 1.0); [{factor: unknown}] when it records nothing either way."""
    af = src.get("active_rule_factors")
    if isinstance(af, list):
        return af
    out: List[Dict[str, Any]] = []
    pre = src.get("size_factors_applied")
    pre_r = src.get("size_factors_applied_reasons")
    if isinstance(pre, list):
        for i, x in enumerate(pre):
            f = _num(x.get("factor")) if isinstance(x, dict) else _num(x)
            name = (x.get("rule") or x.get("reason")) if isinstance(x, dict) else (pre_r[i] if isinstance(pre_r, list) and i < len(pre_r) else None)
            if f is not None:
                out.append({"factor": str(name or "Card size cut"), "multiplier": f})
    reasons = src.get("size_reasons")
    sf = src.get("size_factors")
    if isinstance(reasons, list) and isinstance(sf, list) and len(reasons) == len(sf):
        for r, f in zip(reasons, sf):
            if _num(f) is not None:
                out.append({"factor": str(r), "multiplier": _num(f)})
    elif isinstance(reasons, list):
        for r in reasons:
            out.append({"factor": str(r), "multiplier": None})
    if out:
        return out
    if src.get("size_factor") is not None or src.get("size_factors_applied") is not None or src.get("size_reasons") is not None:
        return []
    return [{"factor": "unknown", "multiplier": None}]


def trade_tags(src: dict, specialist: Optional[str]) -> Dict[str, Any]:
    return {
        "setup_type": derive_setup_type(src),
        "regime_tags": derive_regime_tags(src),
        "active_rule_factors": derive_active_factors(src),
        "specialist": specialist or "unknown",
    }


def is_tagged(row: dict) -> bool:
    return bool(row.get("setup_type")) and isinstance(row.get("regime_tags"), list) and "specialist" in row \
        and isinstance(row.get("active_rule_factors"), list)


# ------------------------------------------------------------------ A-grade vs quota tag (record-keeping only)
# RULE (deterministic; uses only what the daily runner already computes at the moment of the fill):
#   A-grade trigger   = the composite at entry points the SAME way as the trade, |composite| >= 0.89, AND the trend is
#                       confirmed. This is exactly the bar the runner already sets for a single-leg trend trade and for
#                       its own strategy modules (scripts/_composite.py LEAN_CUT, scripts/_entry_gates.py
#                       TREND_GRADE_COMPOSITE), so the tag adds no new threshold.
#   Quota trade       = anything else that filled (composite weaker than 0.89, pointing the other way, or trend not
#                       confirmed). It still passed every entry gate; it simply was not an A-grade setup, so on a day
#                       that ends inside the 2-4 trade target it is read as "taken to meet the quota".
#   Not graded        = no composite was recorded (older records, or a fill with no composite). Never guessed.
# gate_margin = (composite in the trade's direction) - 0.89: positive = cleared the A-grade bar by that much, negative =
# short of it. These numbers are logged with the fill; the tag never changes whether a trade is allowed.
A_GRADE_COMPOSITE = 0.89          # mirrors _composite.LEAN_CUT / _entry_gates.TREND_GRADE_COMPOSITE (a test asserts they match)
DAILY_TARGET_MIN, DAILY_TARGET_MAX = 2, 4     # CEO's paper target: 2-4 trades a day
TAG_A, TAG_QUOTA, TAG_NONE = "a_grade", "quota", "ungraded"
TAG_LABELS = {TAG_A: "A-grade trigger", TAG_QUOTA: "Taken to meet the quota", TAG_NONE: "Not graded (older record)"}


def entry_grade(composite: Any, direction: Any, trend_confirmed: Any) -> Dict[str, Any]:
    c = _num(composite)
    d = str(direction or "").lower()
    if c is None or d not in ("long", "short"):
        return {"entry_tag": TAG_NONE, "entry_composite": None, "entry_trend_confirmed": None, "entry_gate_margin": None}
    aligned = c if d == "long" else -c
    margin = round(aligned - A_GRADE_COMPOSITE, 4)
    trend = trend_confirmed is True
    a = margin >= -1e-12 and trend
    return {"entry_tag": TAG_A if a else TAG_QUOTA, "entry_composite": round(c, 4),
            "entry_trend_confirmed": trend, "entry_gate_margin": margin}


def row_tag(row: dict) -> str:
    """The tag recorded on a trade row; rows without one (older records) are Not graded."""
    t = row.get("entry_tag")
    return t if t in (TAG_A, TAG_QUOTA) else TAG_NONE


# ------------------------------------------------------------------ scorecard
CT = ZoneInfo("America/Chicago")
CLOSED_OUTCOMES = ("win", "loss", "scratch", "flat")     # the daily runner writes "flat" for an exactly-zero trade


def _ct_dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            return None
        return d
    except Exception:
        try:
            return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%S%z")
        except Exception:
            return None


def _stats(rows: List[dict]) -> Dict[str, Any]:
    n = len(rows)
    wins = sum(1 for r in rows if r.get("outcome") == "win")
    rs = [float(r["realized_r"]) for r in rows if _num(r.get("realized_r")) is not None]
    pn = [float(r["realized_pnl_dollars"]) for r in rows if _num(r.get("realized_pnl_dollars")) is not None]
    return {"trades": n, "wins": wins,
            "win_rate": round(wins / n, 4) if n else None,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
            "total_r": round(sum(rs), 3) if rs else 0.0,
            "pnl": round(sum(pn), 2) if pn else 0.0}


def _group(rows: List[dict], keyfn) -> List[Dict[str, Any]]:
    g: Dict[str, List[dict]] = {}
    for r in rows:
        for k in keyfn(r):
            g.setdefault(k, []).append(r)
    out = [{"label": k, **_stats(v)} for k, v in g.items()]
    out.sort(key=lambda x: (-x["trades"], x["label"]))
    return out


def _bucket(rows: List[dict]) -> Dict[str, Any]:
    pn = [float(r["realized_pnl_dollars"]) for r in rows]
    return {"trades": len(rows), "wins": sum(1 for x in pn if x > 0), "pnl": round(sum(pn), 2)}


def build_sitout(closed: List[dict]) -> Dict[str, Any]:
    """Sit-out score over closed paper trades. 'Sitting out' = stay flat all day = $0, so the comparison is just each
    day's realized P&L (by the day the trade closed, Chicago time) against $0. Rows with no recorded P&L are not scored
    (counted in 'unpriced'). Days with no closed trade are not listed (the strategy and flat both made $0 there)."""
    priced, unpriced = [], 0
    for r in closed:
        if _num(r.get("realized_pnl_dollars")) is None:
            unpriced += 1
            continue
        d = _ct_dt(r.get("closed_ct")) or _ct_dt(r.get("opened_ct"))
        if d is None:
            unpriced += 1
            continue
        priced.append((d.astimezone(CT).date().isoformat(), r))
    by_day: Dict[str, List[dict]] = {}
    for day, r in priced:
        by_day.setdefault(day, []).append(r)
    days, running = [], 0.0
    for day in sorted(by_day):
        rs = by_day[day]
        b = _bucket(rs)
        running = round(running + b["pnl"], 2)
        n = b["trades"]
        tags = {t: _bucket([r for r in rs if row_tag(r) == t]) for t in (TAG_A, TAG_QUOTA, TAG_NONE)}
        days.append({"date": day, "trades": n, "wins": b["wins"], "pnl": b["pnl"], "flat": 0.0, "vs_flat": b["pnl"],
                     "result": "ahead" if b["pnl"] > 0 else ("behind" if b["pnl"] < 0 else "even"),
                     "running": running, "running_flat": 0.0,
                     "target": "under" if n < DAILY_TARGET_MIN else ("over" if n > DAILY_TARGET_MAX else "in"),
                     "a_grade": tags[TAG_A]["trades"], "quota": tags[TAG_QUOTA]["trades"], "ungraded": tags[TAG_NONE]["trades"]})
    allr = [r for _, r in priced]
    t = _bucket(allr)
    return {"days": days, "unpriced": unpriced,
            "totals": {"days": len(days), "trades": t["trades"], "wins": t["wins"], "pnl": t["pnl"], "flat": 0.0, "vs_flat": t["pnl"],
                       "days_ahead": sum(1 for d in days if d["result"] == "ahead"),
                       "days_behind": sum(1 for d in days if d["result"] == "behind"),
                       "days_even": sum(1 for d in days if d["result"] == "even"),
                       "days_on_target": sum(1 for d in days if d["target"] == "in"),
                       "target_min": DAILY_TARGET_MIN, "target_max": DAILY_TARGET_MAX},
            "by_tag": [{"tag": k, "label": TAG_LABELS[k], **_bucket([r for r in allr if row_tag(r) == k])}
                       for k in (TAG_A, TAG_QUOTA, TAG_NONE)]}


def _period(rows: List[dict]) -> Dict[str, Any]:
    closed = [r for r in rows if r.get("outcome") in CLOSED_OUTCOMES]
    open_ = len(rows) - len(closed)
    tagged = [r for r in closed if is_tagged(r)]

    def setup(r):
        return [plain_label(r["setup_type"])] if is_tagged(r) else ["Untagged"]

    def regime(r):
        if not is_tagged(r):
            return ["Untagged"]
        return sorted({plain_label(t) for t in (r.get("regime_tags") or ["unknown"])}) or ["Unknown"]

    def spec(r):
        return [plain_label(r.get("specialist"))] if is_tagged(r) else ["Untagged"]

    # actual R vs R at strict factor size (0 where the factors alone would have sized to nothing)
    floor_rows = [r for r in tagged if r.get("paper_floor_applied") is True]
    act = fac = 0.0
    for r in tagged:
        rr = _num(r.get("r_multiple", r.get("realized_r")))
        if rr is None:
            continue
        aq = _num(r.get("actual_qty", r.get("qty"))) or 0.0
        fq = _num(r.get("factor_sized_qty"))
        fq = aq if fq is None else fq
        act += rr
        fac += rr * (fq / aq if aq > 0 else 1.0)
    act, fac = round(act, 3), round(fac, 3)
    if not tagged:
        verdict = "none"
    elif not floor_rows:
        verdict = "same"
    elif fac > act + 1e-9:
        verdict = "yes"
    elif fac < act - 1e-9:
        verdict = "no"
    else:
        verdict = "same"
    return {
        "closed": len(closed), "open": open_, "tagged": len(tagged), "untagged": len(closed) - len(tagged),
        "overall": _stats(closed),
        "by_setup": _group(closed, setup),
        "by_regime": _group(closed, regime),
        "by_specialist": _group(closed, spec),
        "sitout": build_sitout(closed),
        "factor_compare": {"floor_trades": len(floor_rows), "tagged_trades": len(tagged),
                           "actual_r": act, "factor_sized_r": fac, "verdict": verdict},
    }


def week_start_ct(now: datetime) -> datetime:
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def build_scorecard(trades: List[dict], now: datetime, flag_on: Optional[bool] = None) -> Dict[str, Any]:
    # OPS_ERROR rows (e.g. the Dec 11 accidental short) are kept in the trade log but are not strategy trades.
    trades = [r for r in trades if not (isinstance(r, dict) and (r.get("ops_error") is True or r.get("exclude_from_strategy") is True))]
    ws = week_start_ct(now)
    wk = []
    for r in trades:
        d = _ct_dt(r.get("closed_ct")) or _ct_dt(r.get("opened_ct"))
        if d is not None and d >= ws:
            wk.append(r)
    return {"schema": 1, "updated_ct": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "week_start_ct": ws.strftime("%Y-%m-%d"),
            "floor_enabled": flag_on,
            "week": _period(wk), "all": _period(list(trades))}
