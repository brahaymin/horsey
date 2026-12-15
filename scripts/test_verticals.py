#!/usr/bin/env python3
"""Tests for scripts/_verticals.py (paper debit verticals). Run: python3 scripts/test_verticals.py (or pytest)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tempfile
from pathlib import Path
import _verticals as v

TODAY = "2026-12-15"   # Tuesday


def chain_spy():
    # 1DTE (Wed Dec 16) and 3DTE (Fri Dec 18) SPY puts and calls around 709
    q = {}
    for exp in ("261216", "261218"):
        for k, (cb, ca, pb, pa) in {700: (9.6, 9.8, 0.40, 0.42), 703: (6.9, 7.1, 0.62, 0.65), 704: (6.0, 6.2, 0.70, 0.75),
                                    705: (5.2, 5.4, 0.80, 0.85), 706: (4.4, 4.6, 1.00, 1.04), 709: (2.2, 2.3, 2.00, 2.10),
                                    710: (1.7, 1.8, 2.40, 2.50), 712: (0.9, 0.95, 3.6, 3.7), 713: (0.7, 0.75, 4.3, 4.4),
                                    714: (0.5, 0.55, 5.1, 5.2)}.items():
            q[f"SPY{exp}C{k * 1000:08d}"] = {"bid": cb, "ask": ca}
            q[f"SPY{exp}P{k * 1000:08d}"] = {"latestQuote": {"bp": pb, "ap": pa}}
    return q


def chain_iwm():
    q = {}
    for k, (cb, ca, pb, pa) in {262: (2.6, 2.7, 0.30, 0.33), 263: (1.9, 2.0, 0.55, 0.58), 264: (1.3, 1.36, 0.95, 1.0),
                                265: (0.8, 0.85, 1.45, 1.5), 266: (0.45, 0.5, 2.1, 2.2)}.items():
        q[f"IWM261216C{k * 1000:08d}"] = {"bid": cb, "ask": ca}
        q[f"IWM261216P{k * 1000:08d}"] = {"bid": pb, "ask": pa}
    return q


def test_worst_case_and_size_cap_550():
    assert v.worst_case(1.33, 1) == 133.0 and v.worst_case(2.75, 2) == 550.0
    assert v.size_vertical(2.75) == 2                  # exactly $550
    assert v.size_vertical(2.76) == 1                  # 2 would be $552
    assert v.size_vertical(5.50) == 1 and v.size_vertical(5.51) == 0   # 0 = skip
    assert v.size_vertical(None) == 0 and v.size_vertical(-1) == 0 and v.size_vertical(0) == 0
    assert v.size_vertical(0.40, max_qty=3) == 3
    for d in (0.01, 0.37, 1.11, 1.83, 2.2, 3.3, 4.99):
        n = v.size_vertical(d)
        assert v.worst_case(d, n) <= 550.0 and v.worst_case(d, n + 1) > 550.0


def test_build_vertical_refuses_over_cap():
    q = {"SPY261216C00709000": {"bid": 3.0, "ask": 3.1}, "SPY261216C00714000": {"bid": 0.2, "ask": 0.25}}
    s = v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 714, 2, q)
    assert s["net_debit"] == 2.83 and s["worst_case"] == 566.0 and not s["ok"]
    assert any("550" in r for r in s["reasons"])
    assert v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 714, 1, q)["ok"]


def test_build_vertical_shape_and_validation():
    q = chain_spy()
    s = v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 713, 1, q, ticket_id="T-1")
    assert s["ok"], s["reasons"]
    assert s["structure"] == "vertical" and s["right"] == "C" and s["width"] == 4.0
    assert [l["side"] for l in s["legs"]] == ["long", "short"]
    assert s["legs"][0]["occ"] == "SPY261216C00709000" and s["legs"][1]["occ"] == "SPY261216C00713000"
    assert s["net_debit"] == round(2.25 - 0.725 + 1e-9, 2) and s["breakeven"] == 709 + s["net_debit"]
    assert s["natural_debit"] == round(2.3 - 0.7, 2)
    # wrong side of the strike, out-of-range width, bad qty, missing quote, non-universe
    assert not v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 705, 1, q)["ok"]
    assert not v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 700, 1, q)["ok"]          # $9 wide
    assert not v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 0, q)["ok"]
    assert not v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 1.5, q)["ok"]
    assert not v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 1, {})["ok"]
    assert not v.build_vertical("QQQ", "bear_put", "2026-12-16", 509, 504, 1, q)["ok"]
    assert not v.build_vertical("IWM", "bear_put", "2026-12-16", 264, 261, 1, chain_iwm())["ok"]  # $3 > IWM max $2


def test_net_mid():
    assert v.net_mid({"bid": 2.0, "ask": 2.1}, {"bid": 0.7, "ask": 0.75}) == 1.33
    assert v.net_mid({"bp": 1.0, "ap": 1.2}, {"latestQuote": {"bp": 0.4, "ap": 0.6}}) == 0.6
    assert v.net_mid({"bid": 0, "ask": 1.0}, {"bid": 0.4, "ask": 0.6}) is None       # one-sided -> unknown
    assert v.net_mid({"bid": 1.2, "ask": 1.0}, {"bid": 0.4, "ask": 0.6}) is None     # crossed -> unknown
    s = v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 1, chain_spy())
    assert v.net_mid(s) == s["net_debit"]


def test_default_strikes_spy_and_iwm():
    d = v.default_strikes("SPY", "bear_put", 709.2, chain_spy(), today=TODAY)
    assert d and d["expiry"] == "2026-12-16" and d["dte"] == 1 and d["long_strike"] == 709 and d["short_strike"] == 704 and d["width"] == 5
    d = v.default_strikes("SPY", "bull_call", 709.4, chain_spy(), today=TODAY)
    assert d["long_strike"] == 709 and d["short_strike"] == 714
    d = v.default_strikes("SPY", "bull_call", 709.5, chain_spy(), today=TODAY)      # tie -> ITM side (lower for calls)
    assert d["long_strike"] == 709
    d = v.default_strikes("SPY", "bear_put", 709.5, chain_spy(), today=TODAY)       # tie -> ITM side (higher for puts)
    assert d["long_strike"] == 710 and d["short_strike"] == 705
    # $5 missing -> falls back to $4, then $3
    c = {k: x for k, x in chain_spy().items() if "P00704000" not in k}
    d = v.default_strikes("SPY", "bear_put", 709.1, c, today=TODAY)
    assert d["short_strike"] == 705 and d["width"] == 4
    d = v.default_strikes("IWM", "bull_call", 263.9, chain_iwm(), today=TODAY)
    assert d["long_strike"] == 264 and d["short_strike"] == 266 and d["width"] == 2
    d = v.default_strikes("IWM", "bear_put", 264.2, chain_iwm(), today=TODAY)
    assert d["long_strike"] == 264 and d["short_strike"] == 262
    # 1-2 trading days only: Fri Dec 18 is 3 trading days out from Tue; on Wed it is 2
    assert v.default_strikes("SPY", "bear_put", 709, {k: x for k, x in chain_spy().items() if "261218" in k}, today=TODAY)["ok"] is False
    assert v.default_strikes("SPY", "bear_put", 709, {k: x for k, x in chain_spy().items() if "261218" in k}, today="2026-12-16")["dte"] == 2
    assert not v.default_strikes("SPY", "bear_put", 709, chain_spy(), today="2026-12-16")["expiry"] == "2026-12-16"   # 0DTE never default
    assert not v.default_strikes("QQQ", "bear_put", 500, chain_spy(), today=TODAY)
    assert not v.default_strikes("SPY", "bear_put", None, chain_spy(), today=TODAY)
    assert v.trading_dte("2026-12-18", "2026-12-21") == 1 and v.trading_dte("2026-12-24", "2026-12-28") == 1   # Christmas


def test_gr_h1_spy_1dte_atm_minus5_put_spread():
    s = v.gr_h1(709.2, chain_spy(), today=TODAY)
    assert s["ok"], s["reasons"]
    assert s["underlying"] == "SPY" and s["direction"] == "bear_put" and s["expiry"] == "2026-12-16"
    assert s["long"]["strike"] == 709 and s["short"]["strike"] == 704 and s["width"] == 5.0
    assert s["net_debit"] == 1.33 and s["worst_case"] == 133.0 and s["worst_case"] <= 550
    p = v.mleg_order_payload(s, s["net_debit"])
    assert p["legs"][0] == {"symbol": "SPY261216P00709000", "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_open"}
    assert p["legs"][1] == {"symbol": "SPY261216P00704000", "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_open"}
    q = v.size_vertical(s["net_debit"])
    assert q == 4 and v.worst_case(s["net_debit"], q) <= 550


def test_mleg_payload_shape():
    s = v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 714, 2, chain_spy(), ticket_id="ITGT-1215-1")
    p = v.mleg_order_payload(s, v.net_mid(s))
    assert p["order_class"] == "mleg" and p["type"] == "limit" and p["time_in_force"] == "day"
    assert p["qty"] == "2" and p["limit_price"] == f"{s['net_debit']:.2f}" and float(p["limit_price"]) > 0   # positive = debit
    assert "symbol" not in p and "side" not in p
    assert [l["position_intent"] for l in p["legs"]] == ["buy_to_open", "sell_to_open"]
    assert [l["side"] for l in p["legs"]] == ["buy", "sell"] and all(l["ratio_qty"] == "1" for l in p["legs"])
    assert p["client_order_id"] == "ITGT-1215-1-open" and len(p["client_order_id"]) <= 48
    for bad in (0, -1.0, None, 5.0):
        try:
            v.mleg_order_payload(s, bad); raise AssertionError("accepted bad limit %r" % bad)
        except ValueError:
            pass
    big = dict(s, qty=10)
    try:
        v.mleg_order_payload(big, 1.6); raise AssertionError("accepted > $550")
    except ValueError:
        pass
    try:
        v.mleg_order_payload({**s, "ok": False, "reasons": ["x"]}, 1.0); raise AssertionError("accepted failed spec")
    except ValueError:
        pass
    assert v.paper_endpoint().startswith("https://paper-api.alpaca.markets/")


def test_reduce_only_two_leg_close():
    legs = [{"occ": "SPY261216P00709000", "side": "long"}, {"occ": "SPY261216P00704000", "side": "short"}]
    base = {"legs": legs, "qty": 2, "ticket_id": "T9"}
    p = v.close_payload({**base, "live": {legs[0]["occ"]: 2, legs[1]["occ"]: -2}}, 1.10)
    assert p["order_class"] == "mleg" and p["qty"] == "2" and p["type"] == "limit" and p["limit_price"] == "-1.10"   # credit
    assert p["legs"][0] == {"symbol": legs[0]["occ"], "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_close"}
    assert p["legs"][1] == {"symbol": legs[1]["occ"], "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_close"}
    # never more than held: live 1 -> close 1
    pl = v.plan_close({**base, "live": {legs[0]["occ"]: 1, legs[1]["occ"]: -1}})
    assert pl and pl["qty"] == 1 and pl["code"] == "CLOSE_REDUCED" and pl["payload"]["type"] == "market"
    # working exits already cover it -> nothing
    assert v.close_payload({**base, "live": {legs[0]["occ"]: 2, legs[1]["occ"]: -2}, "pending": {legs[0]["occ"]: 2, legs[1]["occ"]: 2}}) is None
    # flat (someone closed by hand) -> nothing, never opens the reverse spread
    r = v.plan_close({**base, "live": {}})
    assert not r and r["code"] == "NOT_OPEN"
    # one leg gone -> held for review, nothing sent
    r = v.plan_close({**base, "live": {legs[0]["occ"]: 2}})
    assert not r and r["code"] == "LEGS_UNMATCHED"
    # wrong sign on a leg (long where short expected) is not closable
    assert v.close_payload({**base, "live": {legs[0]["occ"]: 2, legs[1]["occ"]: 2}}) is None
    # no broker read -> fail closed
    assert v.close_payload(base) is None


def test_guarded_close_vertical_uses_broker_and_kill_flag():
    import _reduce_only as ro
    legs = [{"occ": "SPY261216P00709000", "side": "long"}, {"occ": "SPY261216P00704000", "side": "short"}]
    calls = []

    def req(method, path, params=None, body=None):
        calls.append((method, path, body))
        if method == "GET" and path == "/v2/positions":
            return [{"symbol": legs[0]["occ"], "qty": "1", "side": "long"}, {"symbol": legs[1]["occ"], "qty": "-1", "side": "short"}]
        if method == "GET" and path == "/v2/orders":
            return []
        return {"id": "x"}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        r = v.guarded_close_vertical(req, {"legs": legs, "qty": 3}, limit_price=0.9, root=root)
        assert r and r["action"] == "sent" and r["qty"] == 1 and calls[-1][0] == "POST" and calls[-1][2]["qty"] == "1"
        # a working mleg close covering the spread blocks a second one
        calls.clear()

        def req2(method, path, params=None, body=None):
            calls.append((method, path, body))
            if path == "/v2/positions":
                return req(method, path)
            if method == "GET":
                return [{"order_class": "mleg", "qty": "1", "filled_qty": "0", "legs": [
                    {"symbol": legs[0]["occ"], "side": "sell", "ratio_qty": "1"}, {"symbol": legs[1]["occ"], "side": "buy", "ratio_qty": "1"}]}]
            raise AssertionError("must not post")
        r = v.guarded_close_vertical(req2, {"legs": legs, "qty": 1}, root=root)
        assert not r and r["action"] == "not_sent" and not any(c[0] == "POST" for c in calls)
        # broker read failure -> nothing sent

        def bad(method, path, params=None, body=None):
            if method == "POST":
                raise AssertionError("must not post")
            raise RuntimeError("down")
        assert v.guarded_close_vertical(bad, {"legs": legs, "qty": 1}, root=root)["action"] == "broker_read_failed"
        # kill flag -> nothing at all
        ro.set_kill("test", root=root)
        calls.clear()
        assert v.guarded_close_vertical(req, {"legs": legs, "qty": 1}, root=root)["action"] == "killed" and not calls


def test_pair_cap_825():
    spy = {"underlying": "SPY", "direction": "bear_put", "worst_case": 500.0, "ticket_id": "A"}
    iwm = {"underlying": "IWM", "direction": "bear_put", "worst_case": 325.0, "ticket_id": "B"}
    assert v.pair_cap_ok([spy, iwm])                                            # 825 exactly
    assert not v.pair_cap_ok([spy, dict(iwm, worst_case=326.0)])                # 826
    assert v.pair_cap_ok([spy, dict(iwm, direction="bull_call", worst_case=550.0)])   # opposite views: each <= 550
    assert not v.pair_cap_ok([dict(spy, worst_case=551.0)])                     # single ticket over 550
    assert not v.pair_cap_ok([spy, dict(spy, ticket_id="C", worst_case=10.0)])  # same view twice
    assert not v.pair_cap_ok([{"underlying": "SPY", "direction": "bear_put"}])  # unknown worst case
    assert v.pair_cap_ok([{"underlying": "SPY", "direction": "bull_call", "net_debit": 2.75, "qty": 2}])
    r = v.pair_cap_ok([spy, dict(iwm, worst_case=400.0)])
    assert r["code"] == "PAIR_CAP" and "825" in r["reason"]


def test_vertical_never_swapped_by_integrity_rules():
    import _ticket_integrity as ti
    s = v.build_vertical("SPY", "bear_put", "2026-12-16", 709, 704, 1, chain_spy())
    assert ti.check_same_contract(s, dict(s)).ok
    other = v.build_vertical("SPY", "bear_put", "2026-12-16", 710, 705, 1, chain_spy())
    assert not ti.check_same_contract(s, other).ok                       # different strikes
    assert not ti.check_same_contract(s, "SPY261216P00709000").ok        # vertical -> single leg
    assert not ti.check_same_contract(s, {"occ_symbol": "SPY261216P00709000"}).ok
    flip = v.build_vertical("SPY", "bull_call", "2026-12-16", 709, 714, 1, chain_spy())
    assert not ti.check_same_contract(s, flip).ok                        # direction


if __name__ == "__main__":
    fns = [f for k, f in sorted(globals().items()) if k.startswith("test_")]
    for f in fns:
        f(); print("ok", f.__name__)
    print(len(fns), "tests passed")
