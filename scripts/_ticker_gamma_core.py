#!/usr/bin/env python3
"""Pure-Python core for the ticker gamma monitor (SPY / IWM). No numpy/scipy, so tests run on system Python.

Data only: walls, zero-gamma model levels, net GEX totals, OI tables and expected-move distances.
No trade ideas, no directional calls. Our net-GEX SIGN convention is unverified (long call / short put
OI proxy), so these numbers are LEVELS ONLY and never set the regime; the regime input stays the
SqueezeMetrics prior-day GEX (see pod/knowledge/by_owner/gamma_monitor.md).
"""
import datetime as dt
import math
import re
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
UTC = dt.timezone.utc

SCOPE_KEYS = ("next_session", "second_expiry", "upcoming_45d", "monthly_opex", "upcoming_all")
FIXED_SLOTS_CT = ("13:30", "14:00", "14:30", "14:45", "15:00")
FIXED_SLOT_TOLERANCE_MIN = 7
EM_STRADDLE_MULT = 1.25   # 1-sigma expected move ~= 1.25 x ATM straddle (pod decision, Dec 11 2026)
LEVELS_ONLY_NOTE = ("GEX sign convention unverified: levels only, never a regime input. "
                    "Regime input = SqueezeMetrics prior-day GEX.")
OCC_RE = re.compile(r"(.+?)(\d{6})([CP])(\d{8})")


def _f(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def parse_chain(j, now, root):
    """Cboe delayed chain -> standard-root, unexpired contract rows (same filters as the SPY monitor)."""
    rows, excluded, expired = [], {}, 0
    today = now.astimezone(NY).date()
    for o in ((j or {}).get("data") or {}).get("options") or []:
        m = OCC_RE.fullmatch(str(o.get("option", "")))
        if not m:
            continue
        r, ds, cp, k = m.groups()
        if r != root:
            excluded[r] = excluded.get(r, 0) + 1
            continue
        expiry = dt.datetime.strptime(ds, "%y%m%d").replace(hour=16, minute=15, tzinfo=NY)
        if expiry <= now:
            expired += 1
            continue
        oi, g, vol = _f(o.get("open_interest")), _f(o.get("gamma")), _f(o.get("volume"))
        if oi is None or g is None or vol is None or oi < 0 or g < 0 or vol < 0:
            continue
        rows.append({"contract": o["option"], "expiry": expiry.date().isoformat(), "expiry_at": expiry.isoformat(),
                     "strike": int(k) / 1000, "type": cp, "oi": oi, "volume": vol, "gamma": g,
                     "iv": _f(o.get("iv")) or 0.0, "delta": _f(o.get("delta")),
                     "bid": _f(o.get("bid")), "ask": _f(o.get("ask")),
                     "dte": (expiry.date() - today).days})
    return rows, {"nonstandard_roots_excluded": excluded, "expired_contracts_excluded": expired}


def monthly_opex(d):
    """Third Friday of d's month, rolled to next month once it has passed."""
    def third_friday(y, m):
        first = dt.date(y, m, 1)
        return first + dt.timedelta(days=(4 - first.weekday()) % 7 + 14)
    t = third_friday(d.year, d.month)
    if t < d:
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        t = third_friday(y, m)
    return t


def build_groups(rows, asof):
    dates = sorted(set(o["expiry"] for o in rows))
    nxt = dates[0] if dates else None
    sec = dates[1] if len(dates) > 1 else None
    opex = monthly_opex(asof).isoformat()
    return {
        "next_session": [o for o in rows if o["expiry"] == nxt],
        "second_expiry": [o for o in rows if o["expiry"] == sec],
        "upcoming_45d": [o for o in rows if o["dte"] <= 45],
        "monthly_opex": [o for o in rows if o["expiry"] == opex],
        "upcoming_all": list(rows),
    }, {"next_session_expiry": nxt, "second_expiry": sec, "monthly_opex_expiry": opex}


def aggregate(rows, spot):
    """Strike profile, identical math to spy_gamma_monitor.aggregate (call GEX +, put GEX -, $ per 1% move)."""
    a = {}
    for o in rows:
        k = o["strike"]
        z = a.setdefault(k, {"strike": k, "call_oi": 0, "put_oi": 0, "call_volume": 0, "put_volume": 0,
                             "call_gamma_oi": 0.0, "put_gamma_oi": 0.0})
        side = "call" if o["type"] == "C" else "put"
        z[side + "_oi"] += int(o["oi"])
        z[side + "_volume"] += int(o["volume"])
        z[side + "_gamma_oi"] += o["gamma"] * o["oi"]
    for z in a.values():
        z["call_gex"] = z["call_gamma_oi"] * spot ** 2
        z["put_gex"] = -z["put_gamma_oi"] * spot ** 2
        z["net_gex"] = z["call_gex"] + z["put_gex"]
    return sorted(a.values(), key=lambda z: z["strike"])


def scope_summary(rows, spot, zero_gamma=None):
    p = aggregate(rows, spot)
    tot = {k: sum(z[k] for z in p) for k in ("call_oi", "put_oi", "call_volume", "put_volume",
                                              "call_gex", "put_gex", "net_gex", "call_gamma_oi", "put_gamma_oi")}
    tot["put_call_oi_ratio"] = tot["put_oi"] / tot["call_oi"] if tot["call_oi"] else None
    tot["put_call_volume_ratio"] = tot["put_volume"] / tot["call_volume"] if tot["call_volume"] else None
    g = tot["call_gamma_oi"] + tot["put_gamma_oi"]
    tot["call_gamma_share"] = tot["call_gamma_oi"] / g if g else None
    cw = sorted(p, key=lambda z: z["call_gex"], reverse=True)[:3]
    pw = sorted(p, key=lambda z: z["put_gex"])[:3]
    cum, prev, cross = 0.0, None, []
    for z in p:
        cum += z["net_gex"]
        if prev is not None and prev[1] < 0 <= cum:
            cross.append({"lower_strike": prev[0], "upper_strike": z["strike"]})
        prev = (z["strike"], cum)
    return {
        "contracts": len(rows),
        "expirations": sorted(set(o["expiry"] for o in rows)),
        "totals": tot,
        "call_wall": cw[0]["strike"] if cw and cw[0]["call_gex"] > 0 else None,
        "put_wall": pw[0]["strike"] if pw and pw[0]["put_gex"] < 0 else None,
        "call_walls": [{"strike": z["strike"], "call_gex": z["call_gex"], "call_oi": z["call_oi"]} for z in cw],
        "put_walls": [{"strike": z["strike"], "put_gex": z["put_gex"], "put_oi": z["put_oi"]} for z in pw],
        "call_wall_by_oi": (max(p, key=lambda z: z["call_oi"])["strike"] if p else None),
        "put_wall_by_oi": (max(p, key=lambda z: z["put_oi"])["strike"] if p else None),
        "zero_gamma": zero_gamma,
        "cumulative_crossings": cross[:5],
        "profile": p,
    }


def profile_window(profile, spot, pct=0.08):
    lo, hi = spot * (1 - pct), spot * (1 + pct)
    keep = ("strike", "call_oi", "put_oi", "call_gex", "put_gex", "net_gex")
    return [{k: z[k] for k in keep} for z in profile if lo <= z["strike"] <= hi]


def _mid(o):
    b, a = o.get("bid"), o.get("ask")
    if b is None or a is None or a <= 0 or b < 0 or a < b:
        return None
    return (a + b) / 2


def atm_straddle_em(rows, spot):
    """1-sigma expected move from the actual ATM straddle of one expiry (no VIX scaling)."""
    if not rows or not spot:
        return None
    by = {}
    for o in rows:
        by.setdefault(o["strike"], {})[o["type"]] = o
    cands = [k for k, v in by.items() if "C" in v and "P" in v and _mid(v["C"]) is not None and _mid(v["P"]) is not None]
    if not cands:
        return None
    k = min(cands, key=lambda x: abs(x - spot))
    c, p = _mid(by[k]["C"]), _mid(by[k]["P"])
    straddle = c + p
    return {"expiry": rows[0]["expiry"], "strike": k, "call_mid": round(c, 4), "put_mid": round(p, 4),
            "straddle": round(straddle, 4), "em_1sigma": round(EM_STRADDLE_MULT * straddle, 4),
            "em_pct": round(EM_STRADDLE_MULT * straddle / spot * 100, 3),
            "method": "1-sigma = 1.25 x ATM straddle mid (Cboe delayed bid/ask)"}


def skew(rows, spot):
    """IV skew for one expiry from the chain's own IVs: ATM IV (nearest strike, call/put average),
    25-delta put IV and 25-delta call IV (nearest |delta| to 0.25). Data only."""
    if not rows or not spot:
        return None
    ivs = [o for o in rows if o.get("iv") and o["iv"] > 0]
    if not ivs:
        return None
    k = min({o["strike"] for o in ivs}, key=lambda x: abs(x - spot))
    atm = [o["iv"] for o in ivs if o["strike"] == k]
    puts = [o for o in ivs if o["type"] == "P" and o.get("delta") is not None]
    calls = [o for o in ivs if o["type"] == "C" and o.get("delta") is not None]
    p25 = min(puts, key=lambda o: abs(abs(o["delta"]) - 0.25)) if puts else None
    c25 = min(calls, key=lambda o: abs(abs(o["delta"]) - 0.25)) if calls else None
    atm_iv = sum(atm) / len(atm)
    out = {"expiry": rows[0]["expiry"], "dte": rows[0]["dte"], "atm_strike": k, "atm_iv": atm_iv,
           "put25_strike": p25["strike"] if p25 else None, "put25_iv": p25["iv"] if p25 else None,
           "call25_strike": c25["strike"] if c25 else None, "call25_iv": c25["iv"] if c25 else None}
    out["put25_minus_atm"] = out["put25_iv"] - atm_iv if p25 else None
    out["put25_minus_call25"] = out["put25_iv"] - out["call25_iv"] if p25 and c25 else None
    return out


def nearest_dte_expiry(rows, target=30):
    dates = {}
    for o in rows:
        dates.setdefault(o["expiry"], o["dte"])
    if not dates:
        return None
    return min(dates, key=lambda e: abs(dates[e] - target))


def dist_em(level, spot, em):
    if level is None or spot is None or not em:
        return None
    return round((level - spot) / em, 3)


def pin_candidate(rows, spot, em, today_iso):
    """Expiry-day only: a strike within 0.3 em of spot with >= 2x the OI of the next-largest strike. Logged test tag."""
    if not rows or not em or rows[0]["expiry"] != today_iso:
        return None
    oi = {}
    for o in rows:
        oi[o["strike"]] = oi.get(o["strike"], 0) + o["oi"]
    ranked = sorted(oi.items(), key=lambda kv: kv[1], reverse=True)
    if len(ranked) < 2:
        return None
    (k1, v1), (_, v2) = ranked[0], ranked[1]
    if abs(k1 - spot) <= 0.3 * em and v2 > 0 and v1 >= 2 * v2:
        return {"strike": k1, "oi": v1, "next_oi": v2, "tag": "pin candidate (logged test only)"}
    return None


def oi_rows(rows, max_dte=45):
    cols = ("expiry", "dte", "strike", "type", "oi", "volume", "gamma", "iv", "delta", "bid", "ask")
    out = [{c: o.get(c) for c in cols} for o in rows if o["dte"] <= max_dte]
    return sorted(out, key=lambda r: (r["expiry"], r["strike"], r["type"]))


def oi_fingerprint(rows):
    return int(sum(o["oi"] for o in rows))


def fixed_slot(now_ct, slots=FIXED_SLOTS_CT, tol_min=FIXED_SLOT_TOLERANCE_MIN):
    """Nearest fixed wall-snapshot slot within tolerance of now (CT), else None."""
    best = None
    for s in slots:
        h, m = map(int, s.split(":"))
        t = now_ct.replace(hour=h, minute=m, second=0, microsecond=0)
        d = abs((now_ct - t).total_seconds()) / 60
        if d <= tol_min and (best is None or d < best[1]):
            best = (s, d)
    return best[0] if best else None


def run_tag(now_ct):
    if now_ct.hour < 8 or (now_ct.hour == 8 and now_ct.minute < 30):
        return "pre-open"
    if now_ct.hour >= 15:
        return "post-close"
    return "rth-hourly"


def direction_agreement(spy_chg, iwm_chg):
    """Breadth proxy until a TICK feed exists: SPY / IWM direction since the open."""
    if spy_chg is None or iwm_chg is None:
        return None
    s = (spy_chg > 0) - (spy_chg < 0)
    i = (iwm_chg > 0) - (iwm_chg < 0)
    if s == i == 1:
        return "Both up"
    if s == i == -1:
        return "Both down"
    if s == i == 0:
        return "Both flat"
    return "Split"


def wall_levels(summaries, spot, em):
    """Compact per-scope walls with distance from spot in expected moves (for fixed-time snapshots)."""
    out = {}
    for k, s in summaries.items():
        if not s:
            continue
        zg = s.get("zero_gamma")
        out[k] = {"expiries": s.get("expirations")[:1] if k in ("next_session", "second_expiry", "monthly_opex") else len(s.get("expirations") or []),
                  "call_wall": s.get("call_wall"), "put_wall": s.get("put_wall"), "zero_gamma": zg,
                  "net_gex": s["totals"]["net_gex"],
                  "call_wall_em": dist_em(s.get("call_wall"), spot, em),
                  "put_wall_em": dist_em(s.get("put_wall"), spot, em),
                  "zero_gamma_em": dist_em(zg, spot, em)}
    return out


def flat_row(doc):
    sc = doc.get("scopes") or {}
    def g(scope, key):
        return (sc.get(scope) or {}).get(key)
    def t(scope):
        return ((sc.get(scope) or {}).get("totals") or {}).get("net_gex")
    em = (doc.get("expected_move") or {}).get("em_1sigma")
    return {"ticker": doc.get("ticker"), "timestamp_ct": doc.get("timestamp_ct"), "run_tag": doc.get("run_tag"),
            "spot": doc.get("spot"), "em_1sigma": em,
            "call_wall_0dte": g("next_session", "call_wall"), "put_wall_0dte": g("next_session", "put_wall"),
            "zero_gamma_0dte": g("next_session", "zero_gamma"),
            "call_wall_45d": g("upcoming_45d", "call_wall"), "put_wall_45d": g("upcoming_45d", "put_wall"),
            "zero_gamma_45d": g("upcoming_45d", "zero_gamma"),
            "call_wall_opex": g("monthly_opex", "call_wall"), "put_wall_opex": g("monthly_opex", "put_wall"),
            "net_gex_0dte": t("next_session"), "net_gex_45d": t("upcoming_45d"),
            "net_gex_opex": t("monthly_opex"), "net_gex_all": t("upcoming_all"),
            "tod_rvol": (doc.get("rvol") or {}).get("tod_rvol"),
            "atm_iv_30d": ((doc.get("skew") or {}).get("d30") or {}).get("atm_iv"),
            "put25_minus_atm_30d": ((doc.get("skew") or {}).get("d30") or {}).get("put25_minus_atm")}
