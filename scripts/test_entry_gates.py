#!/usr/bin/env python3
"""Tests for scripts/_entry_gates.py. Run: python3 scripts/test_entry_gates.py (or pytest)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime, time, date
from zoneinfo import ZoneInfo
import _entry_gates as g
import _verticals as v

CT = ZoneInfo("America/Chicago")


def at(hm, d=date(2026, 12, 15)):
    h, m = map(int, hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=CT)


VERT = {"structure": "vertical", "underlying": "SPY", "direction": "bear_put", "expiry": "2026-12-16",
        "legs": [{"occ": "SPY261216P00709000", "side": "long"}, {"occ": "SPY261216P00704000", "side": "short"}]}
CALL_1DTE = {"ticket_id": "S1", "symbol": "SPY", "instrument": "option_call", "option_type": "call", "strike": 709,
             "option_expiration": "2026-12-16", "direction": "long"}
CALL_0DTE = dict(CALL_1DTE, option_expiration="2026-12-15", ticket_id="S0")
PUT_1DTE = {"ticket_id": "P1", "occ_symbol": "SPY261216P00709000", "direction": "long"}


def test_structure_gate_verticals_default():
    r = g.structure_gate(VERT)
    assert r and r["code"] == "STRUCTURE_VERTICAL"
    assert g.structure_gate({"structure": "vertical", "legs": [{"occ": "X"}]})["code"] == "STRUCTURE_BAD_VERTICAL"


def test_structure_gate_singles():
    now = at("10:00")
    assert g.structure_gate(CALL_1DTE, None, True, now_ct=now)["code"] == "SINGLE_NO_COMPOSITE"
    assert g.structure_gate(CALL_1DTE, 0.88, True, now_ct=now)["code"] == "SINGLE_NOT_TREND_GRADE"
    assert g.structure_gate(CALL_1DTE, 0.95, False, now_ct=now)["code"] == "SINGLE_TREND_UNCONFIRMED"
    assert g.structure_gate(CALL_1DTE, 0.89, True, now_ct=now)                 # boundary 0.89 passes
    assert g.structure_gate(CALL_1DTE, -0.95, True, now_ct=now)["code"] == "SINGLE_COMPOSITE_DISAGREES"
    assert g.structure_gate(PUT_1DTE, -0.92, True, now_ct=now)                  # put with a bearish composite
    assert not g.structure_gate(PUT_1DTE, 0.92, True, now_ct=now)
    assert g.structure_gate(CALL_1DTE, 0.95, True)["code"] == "SINGLE_NO_CLOCK"   # no clock -> refused
    # 0DTE singles only before 12:00 CT
    assert g.structure_gate(CALL_0DTE, 0.95, True, now_ct=at("11:59"))
    assert g.structure_gate(CALL_0DTE, 0.95, True, now_ct=at("12:00"))["code"] == "SINGLE_0DTE_AFTER_NOON"
    assert g.structure_gate(CALL_1DTE, 0.95, True, now_ct=at("13:00"))          # 1DTE single after noon OK
    r = g.structure_gate(CALL_1DTE, 0.5, True, now_ct=now)
    assert "Debit verticals are the default" in r["reason"] and "_" not in r["reason"]


def test_time_gate_every_boundary():
    exp = {  # hh:mm -> (code 1DTE, allow_entry, must_flatten 1DTE, must_flatten 0DTE, resting stops ok, hard_flat)
        "08:29": ("PRE_OPEN", False, False, False, True, False),
        "08:30": ("OPEN", True, False, False, True, False),
        "14:29": ("OPEN", True, False, False, True, False),
        "14:30": ("NO_NEW_RISK", False, False, False, True, False),
        "14:44": ("NO_NEW_RISK", False, False, False, True, False),
        "14:45": ("NO_NEW_RISK", False, False, True, True, False),
        "14:48": ("NO_NEW_RISK", False, False, True, True, False),
        "14:49": ("EXITS_DUE", False, True, True, True, False),
        "14:50": ("NO_RESTING_STOPS", False, True, True, False, False),
        "14:54": ("NO_RESTING_STOPS", False, True, True, False, False),
        "14:55": ("HARD_FLAT", False, True, True, False, True),
        "15:10": ("HARD_FLAT", False, True, True, False, True),
    }
    for hm, (code, entry, mf1, mf0, stops, hard) in exp.items():
        r1, r0 = g.time_gate(at(hm), False), g.time_gate(at(hm), True)
        assert r1["code"] == code, (hm, r1)
        assert bool(r1) == entry and r1["allow_new_entry"] == entry and bool(r0) == entry, hm
        assert r1["must_flatten"] == mf1 and r0["must_flatten"] == mf0, hm
        assert r1["allow_resting_stops"] == stops and r1["hard_flat"] == hard, hm
    assert g.time_gate(at("14:45"), True)["code"] == "FLAT_0DTE"
    assert g.time_gate(at("14:29:59".rsplit(":", 1)[0]), False)
    assert not g.time_gate(at("10:00", date(2026, 12, 19)), False)            # Saturday
    assert not g.time_gate(at("10:00", date(2026, 12, 25)), False)            # Christmas


def test_fomc_blackout():
    for d in (date(2026, 12, 9), date(2027, 1, 27), date(2027, 6, 9), date(2027, 11, 17)):
        assert g.fomc_blackout(at("12:29", d))["code"] == "FOMC_DAY_OUTSIDE_WINDOW"
        assert not g.fomc_blackout(at("12:30", d))
        assert not g.fomc_blackout(at("13:04", d))
        assert g.fomc_blackout(at("13:05", d))
    assert g.fomc_blackout(at("12:45"))["code"] == "NO_FOMC"                  # Dec 15 2026 is not an FOMC day
    assert g.fomc_blackout(at("12:45"))["next_fomc"] == "2027-01-27"
    assert len(g.FOMC_DECISION_DAYS) == 16 and all(x.weekday() == 2 for x in g.FOMC_DECISION_DAYS)   # all Wednesdays
    assert not g.fomc_blackout(at("12:45", date(2028, 3, 1)))                  # beyond the list -> fail closed


def test_month_end_half():
    r = g.month_end_half(at("13:00", date(2026, 12, 31)))
    assert r["factor"] == 0.5 and r["month_end"] and "Quarter-end" in r["reason"]
    assert g.month_end_half(at("10:00", date(2026, 12, 31)))["factor"] == 0.5            # held into the afternoon
    assert g.month_end_half(at("10:00", date(2026, 12, 31)), exit_by_ct=time(12, 30))["factor"] == 1.0
    assert g.month_end_half(at("13:30", date(2026, 12, 31)), exit_by_ct=time(12, 30))["factor"] == 0.5
    assert g.month_end_half(at("13:30", date(2026, 12, 30)))["factor"] == 1.0
    assert g.month_end_half(at("13:30", date(2027, 1, 29)))["factor"] == 0.5             # Fri; Jan 31 2027 is Sunday
    assert g.month_end_half(at("13:30", date(2027, 7, 30)))["factor"] == 0.5
    assert g.last_trading_day_of_month(date(2027, 4, 15)) == date(2027, 4, 30)
    assert g.last_trading_day_of_month(date(2026, 5, 2)) == date(2026, 5, 29)


def test_expected_move_gate():
    em = g.em_from_straddle(4.0)
    assert abs(em - 5.013) < 0.01                                            # 1.25 x straddle
    assert g.expected_move_gate(0.70 * em, em, False)                           # boundary passes
    r = g.expected_move_gate(0.71 * em, em, False)
    assert not r and r["code"] == "EM_TOO_FAR"
    assert g.expected_move_gate(0.71 * em, em, True)["code"] == "EM_TREND_EXCEPTION"
    assert g.expected_move_gate(1.0, None, True)["code"] == "EM_UNKNOWN"
    assert not g.expected_move_gate(None, 3.0, True)
    # vertical breakeven feeds the gate
    s = v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 1,
                         {"SPY261216P00709000": {"bid": 2.0, "ask": 2.1}, "SPY261216P00704000": {"bid": 0.7, "ask": 0.75}})
    bm = v.breakeven_move(s, 709.2)
    assert abs(bm - (709.2 - (709 - 1.33))) < 1e-9 and g.expected_move_gate(bm, em)


def test_premium_stop_gate():
    assert g.premium_stop_gate(0.60, 1.0)
    assert not g.premium_stop_gate(0.59, 1.0)
    assert g.premium_stop_gate(None, 1.0)["code"] == "STOP_UNKNOWN"
    assert not g.premium_stop_gate(1.0, 0)
    s = v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 714, 1,
                         {"SPY261216C00709000": {"bid": 2.2, "ask": 2.3}, "SPY261216C00714000": {"bid": 0.5, "ask": 0.55}})
    mv = g.vertical_stop_underlying_move(s, 709.0, 0.5 * s["net_debit"], 15.0, 1.5 / 365)
    assert mv is not None and mv > 0
    assert g.premium_stop_gate(mv, mv / 0.6 - 1e-9) and not g.premium_stop_gate(mv, mv / 0.59)


def test_one_expression_per_view():
    open_t = [dict(VERT, ticket_id="V1", status="filled_paper")]
    new_same = dict(PUT_1DTE, ticket_id="N1")                                  # bearish SPY single = same view
    assert g.one_expression_per_view(open_t, new_same)["code"] == "SAME_VIEW_OPEN"
    assert g.one_expression_per_view(open_t, dict(CALL_1DTE, ticket_id="N2"))  # opposite view
    iwm = {"ticket_id": "N3", "structure": "vertical", "underlying": "IWM", "direction": "bear_put"}
    assert g.one_expression_per_view(open_t, iwm)                              # pair, capped elsewhere
    assert g.one_expression_per_view([dict(VERT, ticket_id="V1", status="closed_paper")], new_same)
    assert g.one_expression_per_view(open_t, dict(VERT, ticket_id="V1"))       # itself
    assert not g.one_expression_per_view([], {"ticket_id": "Z"})


def test_run_entry_gates_combined():
    r = g.run_entry_gates(VERT, at("10:00"))
    assert r and r["size_factor"] == 1.0
    r = g.run_entry_gates(VERT, at("14:31"))
    assert not r and r["code"] == "NO_NEW_RISK"
    r = g.run_entry_gates(CALL_1DTE, at("10:00"), composite=0.5)
    assert not r and r["code"] == "SINGLE_NOT_TREND_GRADE"
    r = g.run_entry_gates(VERT, at("12:40", date(2027, 1, 27)))
    assert not r and "FOMC" in r["reason"]
    r = g.run_entry_gates(dict(VERT, expiry="2027-01-04"), at("13:30", date(2026, 12, 31)))
    assert r and r["size_factor"] == 0.5
    r = g.run_entry_gates(VERT, at("10:00"), breakeven_move=4.0, remaining_em=5.0)
    assert not r and r["gates"]["expected_move"]["code"] == "EM_TOO_FAR"


def test_missing_price_inputs_fail_closed():
    """Data fails CLOSED (CIO, Dec 15): unknown expected move / premium stop / composite refuse, never pass."""
    assert g.expected_move_gate(None, None, True)["code"] == "EM_UNKNOWN"
    assert g.expected_move_gate(1.0, 0, True)["code"] == "EM_UNKNOWN"
    assert g.premium_stop_gate(None, None)["code"] == "STOP_UNKNOWN"
    assert g.structure_gate(CALL_1DTE, None, True, now_ct=at("10:00"))["code"] == "SINGLE_NO_COMPOSITE"
    r = g.run_entry_gates(VERT, at("10:00"), require_price_gates=True)          # inputs omitted -> refused, not skipped
    assert not r and r["gates"]["expected_move"]["code"] == "EM_UNKNOWN" and r["gates"]["premium_stop"]["code"] == "STOP_UNKNOWN"
    assert g.run_entry_gates(VERT, at("10:00"))                                   # legacy call without the flag is unchanged


if __name__ == "__main__":
    fns = [f for k, f in sorted(globals().items()) if k.startswith("test_")]
    for f in fns:
        f(); print("ok", f.__name__)
    print(len(fns), "tests passed")
