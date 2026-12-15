#!/usr/bin/env python3
"""Tests for scripts/expected_move.py (run: python3 scripts/test_expected_move.py, or pytest)."""
import math, os, sys
from datetime import date
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import expected_move as xm

def close(a, b, tol): return abs(a - b) <= tol

def test_daily_em_and_straddle_math():
    assert close(xm.daily_em(700, 20), 700 * 0.20 / math.sqrt(252), 1e-9)
    s = xm.sigma_to_straddle(10.0); assert close(s, 7.979, 0.01)
    assert close(xm.straddle_to_sigma(s), 10.0, 1e-9)
    assert close(xm.street_expected_move(4.0), 3.4, 1e-9)
    # BS ATM straddle ~= 0.8 x sigma move for short T
    T = xm.T_years(510, 0); S = 700; iv = 20
    strad = xm.bs(S, S, T, iv, True) + xm.bs(S, S, T, iv, False)
    assert close(strad / xm.em_minutes(S, iv, 390), xm.SQRT_2_OVER_PI, 0.01)

def test_remaining_profile_monotonic():
    vals = [xm.remaining_frac(t, "SPY") for t in range(510, 901, 5)]
    assert all(a >= b - 1e-12 for a, b in zip(vals, vals[1:]))
    assert xm.remaining_frac(900) == 0.0 and 0.5 < xm.remaining_frac(510) < 0.7
    # U-shape: the first 30 minutes carry more variance than 12:00-12:30 CT
    assert (xm.remaining_frac(510) - xm.remaining_frac(540)) > (xm.remaining_frac(720) - xm.remaining_frac(750))
    assert xm.remaining_em(700, 20, 800) < xm.remaining_em(700, 20, 600) < xm.daily_em(700, 20)
    assert close(xm.window_em(700, 20, 600, 900), xm.remaining_em(700, 20, 600), 1e-9)

def test_probabilities():
    assert close(xm.prob_touch(100, 100, 1.0), 1.0, 1e-9)
    assert close(xm.prob_finish_beyond(100, 101, 1.0), 0.1587, 1e-3)
    assert close(xm.prob_touch(100, 101, 1.0), 0.3173, 1e-3)
    assert xm.prob_touch(100, 103, 1.0) < 0.01 and xm.prob_touch(100, 99, 0) == 0.0

def test_breakevens_and_iv():
    assert close(xm.breakeven_at_expiry(700, 700, 2.0, True), 2.0, 1e-9)
    assert close(xm.breakeven_at_expiry(700, 702, 1.0, False), -1.0, 1e-9)    # ITM put: extrinsic only
    T = xm.T_years(600, 1); p = xm.bs(700, 700, T, 18, True)
    assert close(xm.implied_vol(p, 700, 700, T, True), 18, 0.01)
    be = xm.breakeven_after_hold(700, 700, p, True, 18, 600, 1, 75)
    assert be > 0 and be < xm.em_minutes(700, 18, 75)               # theta over 75 min < 1 sigma of 75 min
    d = xm.underlying_move_for_premium_stop(700, 700, p, True, 18, 600, 1)
    assert close(xm.bs(700 - d, 700, T, 18, True), 0.4 * p, 0.01)

def test_ticket_check_rules():
    # 12-11 ITGT-0611-5 replay: SPY 709P 0DTE at 1.09, 12:20 CT; stop 710.60, target 706.50
    r = xm.ticket_check("SPY", 709.34, 709, 1.09, False, 23.2, xm.ct("12:20"), 0, 706.5, 710.6)
    assert 8 < r["metrics"]["option_iv_pct"] < 14                      # 0DTE IV far below VIX midday
    assert r["metrics"]["cat_vs_structure"] > 0.6                      # -60% stop is wider than the structure stop
    assert any(x.startswith("E3") for x in r["reasons"])               # 2.84 target > 1 sigma of the 75-minute move
    # far OTM lottery ticket fails the breakeven rule
    r2 = xm.ticket_check("SPY", 709.34, 703, 0.20, False, 23.2, xm.ct("13:30"), 0)
    assert not r2["ok"] and any(x.startswith("E2") for x in r2["reasons"])
    # ATM 1DTE with a modest target passes
    T = xm.T_years(xm.ct("10:00"), 1); p = xm.bs(709, 709, T, 22, True)
    r3 = xm.ticket_check("SPY", 709, 709, p, True, 22, xm.ct("10:00"), 1, 711.0, 707.8)
    assert r3["ok"], r3["reasons"]
    # late entry and oversize premium are rejected
    assert any(x.startswith("E1") for x in xm.ticket_check("SPY", 709, 709, 1.0, True, 22, xm.ct("14:50"), 0)["reasons"])
    assert any(x.startswith("E5") for x in xm.ticket_check("SPY", 709, 690, 20.0, True, 22, xm.ct("10:00"), 1)["reasons"])
    assert xm.choose_expiry(xm.ct("09:30"), 20, True) == 0 and xm.choose_expiry(xm.ct("13:00"), 20, True) == 1

def test_atm_straddle_parser():
    snaps = {"SPY261214C00709000": {"latestQuote": {"bp": 2.0, "ap": 2.1}, "impliedVolatility": 0.2},
             "SPY261214P00709000": {"latestQuote": {"bp": 1.9, "ap": 2.0}, "impliedVolatility": 0.21},
             "SPY261214C00715000": {"latestQuote": {"bp": 0.3, "ap": 0.32}},
             "SPY261215C00709000": {"latestQuote": {"bp": 3.0, "ap": 3.1}}}
    r = xm.atm_straddle(snaps, 709.2, date(2026, 12, 14))
    assert r["strike"] == 709 and close(r["straddle_mid"], 4.0, 1e-9) and close(r["sigma_1"], 4.0 / xm.SQRT_2_OVER_PI, 1e-9)
    assert xm.atm_straddle(snaps, 709.2, date(2026, 12, 20)) is None

def test_alpaca_iv_convention():
    # Alpaca IV is calendar time (days/365); the pod's clock is trading time. Same option price -> same total variance.
    t = xm.ct("10:00")
    pod = xm.alpaca_iv_to_pod(0.20, t, 1, 1)                     # fraction in, percent out
    assert close(pod, 20.0 * math.sqrt((1 / 365) / xm.T_years(t, 1)), 1e-9)
    assert close(xm.alpaca_iv_to_pod(20.0, t, 1, 1), pod, 1e-12)  # percent in works too
    assert close(xm.pod_iv_to_alpaca(pod, t, 1, 1), 20.0, 1e-9)
    assert xm.alpaca_iv_to_pod(0.2, t, 0, 0) is None              # Alpaca has no 0DTE IV
    # price invariance: BS on Alpaca's clock == BS on the pod's clock with the converted IV
    pa = xm.bs(709, 709, 1 / 365, 20.0, True); pp = xm.bs(709, 709, xm.T_years(t, 1), pod, True)
    assert close(pa, pp, 1e-9)
    # ticket_check converts an Alpaca IV when told to
    T = xm.T_years(t, 1); prem = xm.bs(709, 709, T, 22, True)
    a = xm.ticket_check("SPY", 709, 709, prem, True, 22, t, 1, option_iv_pct=xm.pod_iv_to_alpaca(22, t, 1, 1),
                        option_iv_convention="alpaca", option_cal_days=1)
    assert close(a["metrics"]["option_iv_pct"], 22, 1e-6)
    # atm_straddle reports Alpaca IVs and their pod-clock equivalents
    snaps = {"SPY261216C00709000": {"latestQuote": {"bp": 2.0, "ap": 2.1}, "impliedVolatility": 0.2},
             "SPY261216P00709000": {"latestQuote": {"bp": 1.9, "ap": 2.0}, "impliedVolatility": 0.21}}
    r = xm.atm_straddle(snaps, 709.2, date(2026, 12, 16), t, date(2026, 12, 15))
    assert r["iv_convention"] == "alpaca_calendar_365" and close(r["call_iv_pod_pct"], xm.alpaca_iv_to_pod(0.2, t, 1, 1), 1e-12)

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for f in fns: f(); print("ok", f.__name__)
    print(len(fns), "tests passed")
