#!/usr/bin/env python3
"""expected_move.py - expected-move toolkit for SPY/IWM options tickets (paper research tooling; places no orders).

Reusable by Platform (pod_engine / runners) and the Intraday Tape & Gamma Tactician. Pure Python (math + json only).

Conventions
- iv_pct: annualised implied vol in percent (VIX for SPY, RVX for IWM, or the option's own IV).
- Daily expected move (em): spot * iv/100 / sqrt(252) = implied 1-sigma close-to-close move in $.
- Remaining move by time of day uses an EMPIRICAL U-shaped variance profile (SPY/IWM 5-minute bars, Jan 2025 - Dec 2026,
  research/gamma_regime/variance_profile.py): about 40% of close-to-close variance is overnight, about 13% of the RTH
  variance is in the first 30 minutes and about 8% in the last 30. Linear time understates the morning, overstates midday.
- Straddle math: an ATM straddle ~= sqrt(2/pi) * sigma_move ~= 0.80 x the 1-sigma move. So 1-sigma ~= 1.25 x straddle, and
  the straddle itself ~= the AVERAGE absolute move. The street shortcut "expected move = 0.85 x straddle" is roughly a
  60-65% range, NOT a 1-sigma range. This module reports both and labels them.
- Times are minutes after midnight US Central (CT). RTH = 08:30-15:00 CT. Paper rules: no entries after 14:45 CT, flat 14:55 CT.
- Trading-time year = 252 x 390 RTH minutes, matching the pod's existing Black-Scholes option model.
- Alpaca IVs are calendar-time (days/365); convert with alpaca_iv_to_pod() before mixing them with this module's IVs.
"""
import json, math, argparse
from datetime import date

TRADING_MIN_YEAR = 252 * 390
SQRT_2_OVER_PI = math.sqrt(2 / math.pi)          # 0.7979
OPEN_CT, CLOSE_CT, LAST_ENTRY_CT, FLAT_CT = 510, 900, 885, 895
# share of close-to-close variance still ahead AFTER the 5-minute bar ending at this CT minute (empirical, 2025-2026)
REM_FRAC = {
    "SPY": {515: 0.5675, 520: 0.5551, 525: 0.5431, 530: 0.5313, 535: 0.5189, 540: 0.5088, 545: 0.495, 550: 0.4859, 555: 0.4514, 560: 0.4429, 565: 0.4185, 570: 0.4118, 575: 0.4033, 580: 0.3936, 585: 0.3841, 590: 0.3772, 595: 0.3653, 600: 0.3563, 605: 0.3486, 610: 0.34, 615: 0.3312, 620: 0.3257, 625: 0.3186, 630: 0.3108, 635: 0.3051, 640: 0.2992, 645: 0.2923, 650: 0.2877, 655: 0.2828, 660: 0.2762, 665: 0.2708, 670: 0.2654, 675: 0.2612, 680: 0.2558, 685: 0.2509, 690: 0.2465, 695: 0.2401, 700: 0.234, 705: 0.2294, 710: 0.2254, 715: 0.2211, 720: 0.2161, 725: 0.2097, 730: 0.2038, 735: 0.1984, 740: 0.1865, 745: 0.1756, 750: 0.1688, 755: 0.1605, 760: 0.154, 765: 0.1491, 770: 0.1437, 775: 0.14, 780: 0.1357, 785: 0.1282, 790: 0.1223, 795: 0.1183, 800: 0.1138, 805: 0.1096, 810: 0.1044, 815: 0.0999, 820: 0.0947, 825: 0.0903, 830: 0.086, 835: 0.0818, 840: 0.0762, 845: 0.0702, 850: 0.0649, 855: 0.0608, 860: 0.0561, 865: 0.0514, 870: 0.0472, 875: 0.0407, 880: 0.0353, 885: 0.0296, 890: 0.0238, 895: 0.0085, 900: 0},
    "IWM": {515: 0.6004, 520: 0.583, 525: 0.5661, 530: 0.5491, 535: 0.5346, 540: 0.5222, 545: 0.4996, 550: 0.4878, 555: 0.444, 560: 0.4335, 565: 0.4127, 570: 0.403, 575: 0.3934, 580: 0.383, 585: 0.3739, 590: 0.3663, 595: 0.3533, 600: 0.3446, 605: 0.3354, 610: 0.327, 615: 0.3173, 620: 0.3111, 625: 0.3048, 630: 0.2975, 635: 0.2917, 640: 0.2856, 645: 0.2784, 650: 0.2743, 655: 0.2699, 660: 0.2647, 665: 0.2591, 670: 0.254, 675: 0.2499, 680: 0.2445, 685: 0.24, 690: 0.2356, 695: 0.2297, 700: 0.224, 705: 0.2189, 710: 0.2153, 715: 0.211, 720: 0.2066, 725: 0.1988, 730: 0.1924, 735: 0.1873, 740: 0.1772, 745: 0.1636, 750: 0.1583, 755: 0.1496, 760: 0.1439, 765: 0.1391, 770: 0.1347, 775: 0.131, 780: 0.1262, 785: 0.1158, 790: 0.1093, 795: 0.1048, 800: 0.1005, 805: 0.0969, 810: 0.0919, 815: 0.0866, 820: 0.0796, 825: 0.0748, 830: 0.071, 835: 0.0658, 840: 0.0598, 845: 0.054, 850: 0.0501, 855: 0.0463, 860: 0.0413, 865: 0.0365, 870: 0.0323, 875: 0.0266, 880: 0.0224, 885: 0.0177, 890: 0.0134, 895: 0.0054, 900: 0},
}
OVERNIGHT_SHARE = {"SPY": 0.416, "IWM": 0.367}

def ncdf(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))

def ct(hhmm):
    """'13:30' -> 810 (minutes CT)."""
    h, m = str(hhmm).split(":"); return int(h) * 60 + int(m)

# ---------------- expected moves ----------------
def daily_em(spot, iv_pct):
    """Implied 1-sigma close-to-close move in $ for one trading day."""
    return spot * iv_pct / 100 / math.sqrt(252)

def em_minutes(spot, iv_pct, minutes):
    """1-sigma move over N RTH minutes with flat (linear) trading time. Prefer remaining_em()/window_em() intraday."""
    return spot * iv_pct / 100 * math.sqrt(max(minutes, 0) / TRADING_MIN_YEAR)

def remaining_frac(ct_minute, sym="SPY"):
    """Share of the day's close-to-close variance still ahead at ct_minute (interpolated)."""
    prof = REM_FRAC.get(sym, REM_FRAC["SPY"]); on = OVERNIGHT_SHARE.get(sym, 0.4)
    if ct_minute >= CLOSE_CT: return 0.0
    if ct_minute <= OPEN_CT: return 1.0 - on
    keys = sorted(prof)
    if ct_minute <= keys[0]:
        a, b, fa, fb = OPEN_CT, keys[0], 1.0 - on, prof[keys[0]]
    else:
        a = max(k for k in keys if k <= ct_minute); later = [k for k in keys if k > ct_minute]
        b = later[0] if later else CLOSE_CT; fa = prof[a]; fb = prof[b] if later else 0.0
    w = (ct_minute - a) / (b - a) if b > a else 0
    return max(fa + (fb - fa) * w, 0.0)

def remaining_em(spot, iv_pct, ct_minute, sym="SPY", extra_days=0):
    """1-sigma move from now to today's close (+ extra full days incl. overnight), using the U-shaped variance profile."""
    return daily_em(spot, iv_pct) * math.sqrt(remaining_frac(ct_minute, sym) + extra_days)

def window_em(spot, iv_pct, ct_start, ct_end, sym="SPY"):
    """1-sigma move expected between two intraday CT times (e.g., entry -> time stop)."""
    v = max(remaining_frac(ct_start, sym) - remaining_frac(min(ct_end, CLOSE_CT), sym), 0.0)
    return daily_em(spot, iv_pct) * math.sqrt(v)

def bands(spot, sigma_move):
    """1- and 2-sigma price bands around spot."""
    return {"-2s": spot - 2 * sigma_move, "-1s": spot - sigma_move, "spot": spot, "+1s": spot + sigma_move, "+2s": spot + 2 * sigma_move}

def straddle_to_sigma(straddle):  return straddle / SQRT_2_OVER_PI       # 1-sigma move implied by an ATM straddle (~1.25x)
def sigma_to_straddle(sigma_move): return sigma_move * SQRT_2_OVER_PI      # fair ATM straddle for a 1-sigma move
def street_expected_move(straddle, factor=0.85): return factor * straddle  # shortcut range, ~60-65% containment, NOT 1-sigma

def realized_vs_implied(realized_abs_moves, implied_sigmas):
    """Ratio stats of realized |move| to implied 1-sigma. Fair pricing: mean ratio ~0.80 and P(|move| > 1 sigma) ~31.7%."""
    rat = sorted(r / s for r, s in zip(realized_abs_moves, implied_sigmas) if s and s > 0)
    if not rat: return {}
    n = len(rat)
    return {"n": n, "mean_ratio": sum(rat) / n, "median_ratio": rat[n // 2], "share_beyond_1s": sum(x > 1 for x in rat) / n,
            "fair_mean_ratio": SQRT_2_OVER_PI, "fair_share_beyond_1s": 0.3173}

# ---------------- probabilities ----------------
def prob_finish_beyond(spot, strike, sigma_move):
    """P(price at the horizon is beyond strike); driftless normal approximation with $ sigma over the horizon."""
    if sigma_move <= 0: return 0.0
    return 1 - ncdf(abs(strike - spot) / sigma_move)

def prob_touch(spot, strike, sigma_move):
    """P(price trades through strike at any time before the horizon) ~= 2 x P(finish beyond) (reflection principle)."""
    if sigma_move <= 0: return 0.0
    return min(1.0, 2 * prob_finish_beyond(spot, strike, sigma_move))

# ---------------- option pricing helpers ----------------
def T_years(ct_minute, dte=0):
    return (max(CLOSE_CT - ct_minute, 0) + dte * 390) / TRADING_MIN_YEAR

# ---------------- Alpaca IV convention ----------------
# Alpaca's snapshot impliedVolatility / greeks come from Black-Scholes (gopriceoptions) with CALENDAR time:
# T = calendar days to expiry / 365 (whole days; 0DTE contracts get no IV). This module prices in TRADING time
# (252 x 390 RTH minutes). The same option price implies a different sigma under each clock, so an Alpaca IV must be
# converted (equal total variance: iv_pod^2 * T_pod = iv_alpaca^2 * T_alpaca) before it is used here, and back again
# before comparing a pod IV with Alpaca's.
ALPACA_DAYS_YEAR = 365.0

def alpaca_T_years(cal_days):
    """Alpaca's time to expiry in years for a contract cal_days calendar days out (None for 0DTE: Alpaca has no IV)."""
    return cal_days / ALPACA_DAYS_YEAR if cal_days and cal_days > 0 else None

def _iv_pct(iv):
    """Accept a fraction (0.18, Alpaca's format) or a percent (18.0)."""
    return iv * 100.0 if iv is not None and iv < 3.0 else iv

def alpaca_iv_to_pod(iv_alpaca, ct_minute, dte, cal_days):
    """Alpaca IV (fraction or percent) -> this module's trading-time IV in percent. dte = trading days to expiry (as in
    T_years), cal_days = calendar days to expiry (as Alpaca counts). None when Alpaca would have no IV."""
    Ta, Tp = alpaca_T_years(cal_days), T_years(ct_minute, dte)
    if iv_alpaca is None or Ta is None or Tp <= 0: return None
    return _iv_pct(iv_alpaca) * math.sqrt(Ta / Tp)

def pod_iv_to_alpaca(iv_pod_pct, ct_minute, dte, cal_days):
    """Inverse of alpaca_iv_to_pod (returns percent)."""
    Ta, Tp = alpaca_T_years(cal_days), T_years(ct_minute, dte)
    if iv_pod_pct is None or Ta is None or Tp <= 0: return None
    return iv_pod_pct * math.sqrt(Tp / Ta)

def bs(S, K, T, iv_pct, call):
    sig = iv_pct / 100
    if T <= 1e-9 or sig <= 0: return max(S - K, 0) if call else max(K - S, 0)
    d1 = (math.log(S / K) + 0.5 * sig * sig * T) / (sig * math.sqrt(T)); d2 = d1 - sig * math.sqrt(T)
    return S * ncdf(d1) - K * ncdf(d2) if call else K * ncdf(-d2) - S * ncdf(-d1)

def implied_vol(price, S, K, T, call, lo=1.0, hi=300.0):
    """Back out IV (percent) by bisection; None if the price is at or below intrinsic."""
    intrinsic = max(S - K, 0) if call else max(K - S, 0)
    if price <= intrinsic: return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs(S, K, T, mid, call) > price: hi = mid
        else: lo = mid
    return (lo + hi) / 2

def breakeven_at_expiry(spot, strike, premium, call):
    """Underlying move in $ needed (in the trade's favour) to break even at expiry."""
    return (strike + premium - spot) if call else (spot - (strike - premium))

def breakeven_after_hold(spot, strike, premium, call, iv_pct, ct_minute, dte, hold_min, cost=0.0):
    """Underlying move in $ needed so the option is worth premium + cost after hold_min minutes (constant IV, BS).
    This is what matters for paper tickets, which are always flat by 14:55 CT even for 1-2DTE."""
    t1 = max(T_years(ct_minute, dte) - hold_min / TRADING_MIN_YEAR, 0.0)
    tgt = premium + cost; sgn = 1 if call else -1
    if bs(spot, strike, t1, iv_pct, call) >= tgt: return 0.0
    lo, hi = 0.0, spot * 0.2
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs(spot + sgn * mid, strike, t1, iv_pct, call) >= tgt: hi = mid
        else: lo = mid
    return hi

def underlying_move_for_premium_stop(spot, strike, premium, call, iv_pct, ct_minute, dte, stop_frac=0.60):
    """Adverse underlying move ($) that takes the option down by stop_frac instantly (catastrophe-stop distance)."""
    tgt = premium * (1 - stop_frac); sgn = -1 if call else 1; T = T_years(ct_minute, dte)
    lo, hi = 0.0, spot * 0.2
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs(spot + sgn * mid, strike, T, iv_pct, call) <= tgt: hi = mid
        else: lo = mid
    return hi

def contracts_for(premium, worst_case_usd=550.0, cat_stop=0.60):
    n = max(1, int(worst_case_usd // (cat_stop * premium * 100)))
    return n, n * cat_stop * premium * 100

# ---------------- ticket rules ----------------
def ticket_check(sym, spot, strike, premium, call, iv_pct, ct_minute, dte=0, target_px=None, und_stop_px=None,
                 regime="neutral", hold_min=75, cost=0.03, max_be_ratio=0.70, max_target_sigma=1.0, trend_target_sigma=1.5,
                 worst_case_usd=550.0, option_iv_pct=None, option_iv_convention="pod", option_cal_days=None):
    """Returns {'ok': bool, 'reasons': [...], 'metrics': {...}}. regime='trend' allows targets up to 1.5 sigma.
    Rules (gamma_regime_rulebook_v1, section 6):
      E1 no entries after 14:45 CT.
      E2 breakeven move over the hold horizon (theta + cost) <= 0.70 x the 1-sigma move over that horizon.
      E3 target <= 1.0 sigma of the hold-horizon move (1.5 sigma in a trend regime).
      E4 the -60% catastrophe premium stop must sit at >= 60% of the structure-stop distance.
      E5 one contract's worst case (60% of premium x 100) must be <= 550 USD."""
    reasons = []; m = {}
    if option_iv_pct is not None and option_iv_convention == "alpaca":
        # Alpaca snapshot IV is calendar-time (days/365); convert to this module's trading-time clock first.
        option_iv_pct = alpaca_iv_to_pod(option_iv_pct, ct_minute, dte, option_cal_days)
    exit_ct = min(ct_minute + hold_min, FLAT_CT); h = max(exit_ct - ct_minute, 1)
    m["hold_min_effective"] = h
    # The option's own IV (backed out of the premium) prices theta and the premium-stop distance. Midday 0DTE IV is often far
    # below VIX, so pricing a 0DTE premium with VIX overstates its value and makes every breakeven look free.
    ivo = option_iv_pct or implied_vol(premium, spot, strike, T_years(ct_minute, dte), call) or iv_pct
    m["option_iv_pct"] = ivo; m["index_iv_pct"] = iv_pct
    s_idx = window_em(spot, iv_pct, ct_minute, exit_ct, sym); s_opt = em_minutes(spot, ivo, h)
    m["sigma_hold_index"] = s_idx; m["sigma_hold_option"] = s_opt
    m["sigma_hold"] = min(s_idx, s_opt)            # conservative: the smaller of the two expected moves
    m["sigma_to_close"] = min(remaining_em(spot, iv_pct, ct_minute, sym), em_minutes(spot, ivo, max(CLOSE_CT - ct_minute, 0)))
    iv_pct = ivo
    m["be_hold"] = breakeven_after_hold(spot, strike, premium, call, iv_pct, ct_minute, dte, h, cost)
    m["be_hold_ratio"] = m["be_hold"] / m["sigma_hold"] if m["sigma_hold"] > 0 else float("inf")
    if dte == 0:
        m["be_expiry"] = breakeven_at_expiry(spot, strike, premium, call)
        m["be_expiry_ratio"] = m["be_expiry"] / m["sigma_to_close"] if m["sigma_to_close"] > 0 else float("inf")
    if ct_minute > LAST_ENTRY_CT: reasons.append("E1 entry after 14:45 CT")
    if m["be_hold_ratio"] > max_be_ratio:
        reasons.append("E2 breakeven needs %.2fx the hold-horizon 1-sigma move (max %.2f)" % (m["be_hold_ratio"], max_be_ratio))
    if target_px is not None:
        m["target_sigma"] = abs(target_px - spot) / m["sigma_hold"] if m["sigma_hold"] > 0 else float("inf")
        lim = trend_target_sigma if regime == "trend" else max_target_sigma
        if m["target_sigma"] > lim: reasons.append("E3 target is %.2f sigma of the hold-horizon move (max %.1f)" % (m["target_sigma"], lim))
        m["p_touch_target"] = prob_touch(spot, target_px, m["sigma_hold"])
    if und_stop_px is not None:
        sd = abs(spot - und_stop_px); cat = underlying_move_for_premium_stop(spot, strike, premium, call, iv_pct, ct_minute, dte)
        m["structure_stop_dist"] = sd; m["cat_stop_und_dist"] = cat; m["cat_vs_structure"] = cat / sd if sd > 0 else float("inf")
        m["p_touch_stop"] = prob_touch(spot, und_stop_px, m["sigma_hold"])
        if sd > 0 and cat < 0.60 * sd: reasons.append("E4 -60%% premium stop sits at %.0f%% of the structure-stop distance (min 60%%)" % (100 * cat / sd))
    n, worst = contracts_for(premium, worst_case_usd)
    m["contracts"] = n; m["worst_case_usd"] = worst
    if worst > worst_case_usd: reasons.append("E5 one contract's worst case %.0f USD > %.0f USD" % (worst, worst_case_usd))
    return {"ok": not reasons, "reasons": reasons, "metrics": m}

def choose_expiry(ct_minute, expected_minutes, momentum_grade=False):
    """0DTE only for momentum-grade entries before 12:00 CT expected to work within 30 minutes; otherwise 1DTE
    (the next listed expiry if 1DTE is not listed)."""
    if momentum_grade and ct_minute < 720 and expected_minutes <= 30: return 0
    return 1

# ---------------- option-chain helpers (Alpaca snapshot JSON shape) ----------------
def parse_occ(sym):
    i = len(sym) - 15; und = sym[:i]; exp = date(2000 + int(sym[i:i + 2]), int(sym[i + 2:i + 4]), int(sym[i + 4:i + 6]))
    return und, exp, sym[i + 6], int(sym[i + 7:]) / 1000

def atm_straddle(snapshots, spot, expiry, ct_minute=None, today=None):
    """snapshots: {occ_symbol: {'latestQuote': {'bp','ap'}, 'impliedVolatility': ...}} as returned by the Alpaca DATA
    endpoint /v1beta1/options/snapshots/{underlying}. expiry: datetime.date. Returns strike, mid straddle,
    1-sigma (straddle/0.798), street 0.85x range, ATM IVs and leg spreads, or None."""
    legs = {}
    for s, v in snapshots.items():
        try: und, exp, cp, k = parse_occ(s)
        except Exception: continue
        if exp != expiry: continue
        q = v.get("latestQuote") or {}; bp, ap = q.get("bp") or 0, q.get("ap") or 0
        if ap <= 0 or bp <= 0 or ap < bp: continue
        legs.setdefault(k, {})[cp] = dict(mid=(bp + ap) / 2, spread=ap - bp, iv=v.get("impliedVolatility"))
    ks = [k for k, d in legs.items() if "C" in d and "P" in d]
    if not ks: return None
    k = min(ks, key=lambda x: abs(x - spot)); c, p = legs[k]["C"], legs[k]["P"]
    strad = c["mid"] + p["mid"]
    out = {"strike": k, "expiry": str(expiry), "straddle_mid": strad, "sigma_1": straddle_to_sigma(strad), "street_085": street_expected_move(strad),
           "call_iv": c["iv"], "put_iv": p["iv"], "leg_spreads": c["spread"] + p["spread"], "iv_convention": "alpaca_calendar_365"}
    if ct_minute is not None and today is not None:
        # call_iv / put_iv are Alpaca's (calendar-time fraction); also give them on this module's trading-time clock (percent)
        cal = (expiry - today).days
        td = sum(1 for i in range(1, cal + 1) if (today.toordinal() + i) % 7 not in (6, 0))   # weekdays to expiry
        out["call_iv_pod_pct"] = alpaca_iv_to_pod(c["iv"], ct_minute, td, cal)
        out["put_iv_pod_pct"] = alpaca_iv_to_pod(p["iv"], ct_minute, td, cal)
    return out

def _cli():
    ap = argparse.ArgumentParser(description="Expected-move table and ticket check (no orders).")
    ap.add_argument("--sym", default="SPY"); ap.add_argument("--spot", type=float, required=True)
    ap.add_argument("--iv", type=float, required=True, help="VIX/RVX or option IV, percent")
    ap.add_argument("--ct", default="09:00", help="current time CT HH:MM")
    ap.add_argument("--straddle", type=float, help="0DTE ATM straddle mid, if known")
    ap.add_argument("--ticket", help="strike,premium,call|put,dte[,target[,stop[,regime]]]")
    a = ap.parse_args(); t = ct(a.ct)
    d = daily_em(a.spot, a.iv); r = remaining_em(a.spot, a.iv, t, a.sym)
    out = {"daily_1s": round(d, 3), "remaining_1s_to_close": round(r, 3), "bands_to_close": {k: round(v, 2) for k, v in bands(a.spot, r).items()},
           "next_75min_1s": round(window_em(a.spot, a.iv, t, min(t + 75, FLAT_CT), a.sym), 3)}
    if a.straddle:
        out["straddle_1s"] = round(straddle_to_sigma(a.straddle), 3); out["straddle_street_085"] = round(street_expected_move(a.straddle), 3)
        out["straddle_sigma_vs_index_sigma"] = round(straddle_to_sigma(a.straddle) / r, 3) if r else None
    if a.ticket:
        p = a.ticket.split(","); k, prem, call, dte = float(p[0]), float(p[1]), p[2].lower().startswith("c"), int(p[3])
        tgt = float(p[4]) if len(p) > 4 and p[4] else None; stp = float(p[5]) if len(p) > 5 and p[5] else None; reg = p[6] if len(p) > 6 else "neutral"
        out["ticket"] = ticket_check(a.sym, a.spot, k, prem, call, a.iv, t, dte, tgt, stp, reg)
    print(json.dumps(out, indent=2, default=lambda x: round(x, 4) if isinstance(x, float) else str(x)))

if __name__ == "__main__":
    _cli()
