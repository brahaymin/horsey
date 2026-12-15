#!/usr/bin/env python3
"""v1.1-C trend composite (pro_trader_engine_spec_v1 section 3.2), pure Python, no numpy/scipy.

composite = mean of 8 standardized factors (vwap_z, vwap_slope_30m, ret_since_open, opening_range_state,
initial_balance_state, dev_value_area_pos, vwap_beyond_2sd, rvol_x_trend). Z_i = clip((x_i - mean_2025_i)/sd_2025_i, -4, 4)
with the frozen 2025 means/SDs from research score_model_v1_1.json (copied below; no fitted weights).
grade = TRADE if |composite| >= 1.09, LEAN if >= 0.89, else NO_EDGE.

Inputs are the session's COMPLETED bars only (1-minute preferred for VWAP / value area, 5-minute accepted), the
implied 1-day move em = prior close x IV/100/sqrt(252) (IV = prior VIX for SPY, prior RVX for IWM) and an optional
time-of-day RVOL. Factors the box has no data for (breadth proxy, NYSE TICK, cumulative delta) are listed in
"unavailable" and never guessed. Data only: no orders, no sizing.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))

VERSION = "v1.1-C"
TRADE_CUT = 1.09
LEAN_CUT = 0.89
FACTORS = ("vwap_z", "vwap_slope_30m", "ret_since_open", "opening_range_state",
           "initial_balance_state", "dev_value_area_pos", "vwap_beyond_2sd", "rvol_x_trend")
# 2025 in-sample mean / sd (research/pro_signals/results/score_model_v1_1.json, frozen)
MEAN = {"vwap_z": 0.14153371896263345, "vwap_slope_30m": -0.0006503600970326096, "ret_since_open": 0.005784309986824689,
        "opening_range_state": 0.06079418344519016, "initial_balance_state": 0.0607662192393736,
        "dev_value_area_pos": 0.029809843400447428, "vwap_beyond_2sd": -6.523785778628413e-05,
        "rvol_x_trend": -0.03596883543426088}
SD = {"vwap_z": 1.2942395617004414, "vwap_slope_30m": 0.05906597209784098, "ret_since_open": 0.5049767807508716,
      "opening_range_state": 0.7645021831578259, "initial_balance_state": 0.6516065929947706,
      "dev_value_area_pos": 0.6787499079884397, "vwap_beyond_2sd": 0.14661607580129885, "rvol_x_trend": 0.40417773685010916}
ALWAYS_UNAVAILABLE = ("breadth_proxy", "nyse_tick", "cum_delta")
# BY DESIGN unavailable: these three are NOT inputs to the 8-factor v1.1-C composite (no feed exists for them), so they are
# listed for display only and never block anything. The 8 factors below are REQUIRED: if one cannot be computed, the
# composite is a refusal (required_unavailable), never a neutral guess.
REQUIRED_FACTORS = FACTORS
BIN = {"SPY": 0.10, "IWM": 0.05}
OR_END = (9, 0)      # opening range 08:30-09:00 CT
IB_END = (9, 30)     # initial balance 08:30-09:30 CT
SESSION_START = (8, 30)


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(float(v), timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def bar_start(b: dict) -> datetime:
    return _dt(b.get("_dt") or b["t"])


def _secs(b: dict) -> int:
    """Bar length in seconds, inferred from an explicit 'tf' key (1 or 5), default 60."""
    return 300 if int(b.get("tf") or 1) == 5 else 60


def _hm(d: datetime):
    d = d.astimezone(CT)
    return d.hour, d.minute


def clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def sgn(x: float) -> float:
    return 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)


def session_bars(bars: List[dict], day=None) -> List[dict]:
    """Regular-session bars (08:30-15:00 CT) of one CT date, sorted."""
    out = []
    for b in bars or []:
        d = bar_start(b).astimezone(CT)
        if day is not None and d.date() != day:
            continue
        if SESSION_START <= (d.hour, d.minute) < (15, 0):
            out.append(b)
    return sorted(out, key=lambda b: bar_start(b))


def aggregate_5m(bars1: List[dict]) -> List[dict]:
    """1-minute bars -> 5-minute bars labelled by START (spec section 1)."""
    groups: Dict[datetime, dict] = {}
    for b in bars1:
        s = bar_start(b)
        k = s.replace(minute=s.minute - s.minute % 5, second=0, microsecond=0)
        g = groups.get(k)
        if g is None:
            groups[k] = {"t": k.isoformat(), "o": float(b["o"]), "h": float(b["h"]), "l": float(b["l"]), "c": float(b["c"]),
                         "v": float(b.get("v") or 0), "tf": 5, "n1": 1}
        else:
            g["h"] = max(g["h"], float(b["h"])); g["l"] = min(g["l"], float(b["l"])); g["c"] = float(b["c"])
            g["v"] += float(b.get("v") or 0); g["n1"] += 1
    return [groups[k] for k in sorted(groups)]


def vwap_series(bars: List[dict]) -> List[tuple]:
    """Running (vwap, sd) after each bar; tp = (H+L+C)/3 volume-weighted (spec rows 1-2)."""
    sv = svp = svp2 = 0.0
    out = []
    for b in bars:
        tp = (float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0
        v = float(b.get("v") or 0) or 1e-9
        sv += v; svp += v * tp; svp2 += v * tp * tp
        vw = svp / sv
        var = max(0.0, svp2 / sv - vw * vw)
        out.append((vw, math.sqrt(var)))
    return out


def value_area(bars: List[dict], bin_size: float, pct: float = 0.70):
    """(poc, vah, val) from closes binned to bin_size with volume summed per bin (spec row 7)."""
    vol: Dict[int, float] = {}
    for b in bars:
        k = int(round(float(b["c"]) / bin_size))
        vol[k] = vol.get(k, 0.0) + float(b.get("v") or 0)
    if not vol:
        return None, None, None
    keys = sorted(vol)
    poc = max(keys, key=lambda k: (vol[k], -abs(k)))
    total = sum(vol.values()); acc = vol[poc]
    lo = hi = keys.index(poc)
    while acc < pct * total and (lo > 0 or hi < len(keys) - 1):
        down = vol[keys[lo - 1]] if lo > 0 else -1
        up = vol[keys[hi + 1]] if hi < len(keys) - 1 else -1
        if up >= down:
            hi += 1; acc += vol[keys[hi]]
        else:
            lo -= 1; acc += vol[keys[lo]]
    return poc * bin_size, keys[hi] * bin_size, keys[lo] * bin_size


def compute(symbol: str, bars: List[dict], em: Optional[float], *, rvol_cum: Optional[float] = None,
            now: Optional[datetime] = None) -> Dict[str, Any]:
    """Composite at the close of the last bar in bars (completed bars only, caller's responsibility).
    bars: 1-minute (preferred) or 5-minute bars ('tf': 5) of today's session."""
    sym = str(symbol).upper()
    unavailable = list(ALWAYS_UNAVAILABLE)
    res: Dict[str, Any] = {"symbol": sym, "version": VERSION, "composite": None, "grade": "UNAVAILABLE", "direction": 0,
                           "display": 0, "factors": {}, "z": {}, "contributions": {}, "unavailable": unavailable,
                           "required_unavailable": [], "indicators": {}}
    bars = session_bars(bars)
    if not bars or not em or em <= 0:
        res["reason"] = "no session bars yet" if not bars else "implied move unavailable (no prior close / IV)"
        return res
    one_min = _secs(bars[0]) == 60
    b5 = aggregate_5m(bars) if one_min else bars
    vw = vwap_series(bars)
    c = float(bars[-1]["c"]); opn = float(bars[0]["o"])
    vwap, vsd = vw[-1]
    # vwap 6 five-minute bars ago (30 minutes) from the running series at that bar's end
    lag_vwap = None
    if len(b5) > 6:
        cut = bar_start(b5[-7]) + timedelta(minutes=5)
        for (v_, _), b in zip(vw, bars):
            if bar_start(b) + timedelta(seconds=_secs(b)) <= cut:
                lag_vwap = v_
    last_end = bar_start(bars[-1]) + timedelta(seconds=_secs(bars[-1]))
    hm = _hm(last_end)
    orb = [b for b in bars if _hm(bar_start(b)) < OR_END]
    ibb = [b for b in bars if _hm(bar_start(b)) < IB_END]
    orh, orl = (max(float(b["h"]) for b in orb), min(float(b["l"]) for b in orb)) if orb else (None, None)
    ibh, ibl = (max(float(b["h"]) for b in ibb), min(float(b["l"]) for b in ibb)) if ibb else (None, None)
    poc, vah, val = value_area(bars, BIN.get(sym, 0.05))
    z = (c - vwap) / vsd if vsd > 0 else 0.0

    def state(hi, lo, active):
        if not active or hi is None:
            return 0.0
        return 1.0 if c > hi else (-1.0 if c < lo else 0.0)

    required_unavailable: List[str] = []
    if rvol_cum is None:
        unavailable.append("rvol")
        required_unavailable.append("rvol_x_trend")
    x = {
        "vwap_z": clip(z, -3, 3),
        "vwap_slope_30m": ((vwap - lag_vwap) / em) if lag_vwap is not None else 0.0,
        "ret_since_open": clip((c - opn) / em, -2, 2),
        "opening_range_state": state(orh, orl, hm > OR_END),
        "initial_balance_state": state(ibh, ibl, hm > IB_END),
        "dev_value_area_pos": state(vah, val, True),
        "vwap_beyond_2sd": sgn(z) * clip(abs(z) - 2, 0, 1.5),
        "rvol_x_trend": clip((rvol_cum if rvol_cum is not None else 1.0) - 1, -1, 2) * sgn(c - opn),
    }
    if lag_vwap is None:
        unavailable.append("vwap_slope_30m (under 30 minutes of bars)")
        required_unavailable.append("vwap_slope_30m")
    zz = {k: clip((x[k] - MEAN[k]) / SD[k], -4, 4) for k in FACTORS}
    comp = sum(zz.values()) / len(FACTORS)
    grade = "TRADE" if abs(comp) >= TRADE_CUT else ("LEAN" if abs(comp) >= LEAN_CUT else "NO_EDGE")
    ema9 = ema(b5, 9); ema21 = ema(b5, 21)
    res.update({
        "required_unavailable": required_unavailable,
        "composite": round(comp, 4), "grade": grade, "direction": int(sgn(comp)),
        "display": int(round(100 * min(abs(comp) / 1.5, 1))),
        "factors": {k: round(v, 5) for k, v in x.items()}, "z": {k: round(v, 4) for k, v in zz.items()},
        "contributions": {k: round(v / len(FACTORS), 4) for k, v in zz.items()},
        "asof": last_end.isoformat(), "em": round(em, 4),
        "indicators": {"price": c, "open": opn, "vwap": round(vwap, 4), "vwap_sd": round(vsd, 4),
                       "upper_2sd": round(vwap + 2 * vsd, 4), "lower_2sd": round(vwap - 2 * vsd, 4),
                       "or30_high": orh, "or30_low": orl, "ib_high": ibh, "ib_low": ibl,
                       "dev_poc": poc, "dev_vah": vah, "dev_val": val,
                       "session_high": max(float(b["h"]) for b in bars), "session_low": min(float(b["l"]) for b in bars),
                       "ema9": ema9, "ema21": ema21, "rvol_cum": rvol_cum,
                       "vwap_source": "1m" if one_min else "5m (approximation)"},
    })
    res["trend_confirmed"] = trend_confirmed(res)
    return res


def ema(b5: List[dict], span: int) -> Optional[float]:
    if not b5:
        return None
    a = 2.0 / (span + 1)
    e = float(b5[0]["c"])
    for b in b5[1:]:
        e = a * float(b["c"]) + (1 - a) * e
    return round(e, 4)


def trend_confirmed(res: Dict[str, Any]) -> bool:
    """Confirmed trend in the composite's direction: price on that side of VWAP, VWAP slope and EMA9-21 agree."""
    d = res.get("direction") or 0
    ind = res.get("indicators") or {}
    f = res.get("factors") or {}
    if not d or ind.get("ema9") is None or ind.get("ema21") is None:
        return False
    return (sgn(ind["price"] - ind["vwap"]) == d and sgn(f.get("vwap_slope_30m", 0)) == d
            and sgn(ind["ema9"] - ind["ema21"]) == d)


def em_from_iv(prior_close: Optional[float], iv: Optional[float]) -> Optional[float]:
    """Implied 1-day 1-sigma move ($) = prior close x IV/100/sqrt(252)."""
    if not prior_close or not iv:
        return None
    return float(prior_close) * float(iv) / 100.0 / math.sqrt(252.0)


def rvol_from_curve(bars: List[dict], slot_curves: Optional[List[dict]]) -> Optional[float]:
    """Time-of-day RVOL: cumulative session volume / average cumulative volume through the same 5m slot."""
    if not slot_curves or not bars:
        return None
    b5 = aggregate_5m(session_bars(bars)) if _secs(bars[0]) == 60 else session_bars(bars)
    if not b5:
        return None
    slot = bar_start(b5[-1]).astimezone(CT).strftime("%H:%M")
    ref = {r.get("slot_ct"): r.get("avg_cum_volume") for r in slot_curves}
    avg = ref.get(slot)
    if not avg:
        return None
    return sum(float(b.get("v") or 0) for b in b5) / float(avg)


def slot_curves_from_bars(bars: List[dict], before, n_sessions: int = 20, min_bars: int = 70) -> Optional[List[dict]]:
    """Look-ahead-free time-of-day volume curves from 5-minute bars of the n_sessions COMPLETE sessions strictly before the
    date 'before' (same feed as the live bars, so the ratio is like-for-like). Half days (fewer than min_bars) are skipped.
    Returns [{'slot_ct', 'avg_volume', 'avg_cum_volume'}] or None when there are not enough sessions (never guessed)."""
    by_day: Dict[Any, List[dict]] = {}
    for b in bars or []:
        d = bar_start(b).astimezone(CT).date()
        if d < before:
            by_day.setdefault(d, []).append(b)
    days = [d for d in sorted(by_day) if len(session_bars(by_day[d], d)) >= min_bars][-n_sessions:]
    if len(days) < max(5, n_sessions // 2):
        return None
    vol: Dict[str, List[float]] = {}
    cum: Dict[str, List[float]] = {}
    for d in days:
        run = 0.0
        for b in session_bars(by_day[d], d):
            slot = bar_start(b).astimezone(CT).strftime("%H:%M")
            v = float(b.get("v") or 0)
            run += v
            vol.setdefault(slot, []).append(v)
            cum.setdefault(slot, []).append(run)
    return [{"slot_ct": k, "avg_volume": round(sum(vol[k]) / len(vol[k]), 2), "avg_cum_volume": round(sum(cum[k]) / len(cum[k]), 2),
             "sessions": len(vol[k])} for k in sorted(vol)]
