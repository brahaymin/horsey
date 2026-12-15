#!/usr/bin/env python3
"""Tests for scripts/_fill_log.py. Run: python3 scripts/test_fill_log.py (or pytest)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json, math, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import _fill_log as f

CT = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=CT)
LEGS = [{"occ": "SPY261216P00709000", "side": "long", "bid": 2.0, "ask": 2.1},
        {"occ": "SPY261216P00704000", "side": "short", "bid": 0.7, "ask": 0.75}]


def test_bs_roundtrip_and_greeks():
    T = f.years_to_expiry(NOW, "2026-12-16")
    assert abs(T - 29 / 24 / 365) < 1e-9                                    # 29 hours to Wed 15:00 CT
    p = f.bs_price(709, 709, T, 0.15, False)
    assert abs(f.implied_vol(p, 709, 709, T, False) - 0.15) < 1e-6
    gc, gp = f.bs_greeks(709, 709, T, 0.15, True), f.bs_greeks(709, 709, T, 0.15, False)
    assert abs((gc["delta"] - gp["delta"]) - 1.0) < 1e-9 and gc["gamma"] > 0 and gc["theta"] < 0 and gc["vega"] > 0
    assert abs(gc["gamma"] - gp["gamma"]) < 1e-12
    # vega per vol point ~ price change for +1 vol point
    assert abs((f.bs_price(709, 709, T, 0.16, True) - f.bs_price(709, 709, T, 0.15, True)) - gc["vega"]) < 2e-3
    assert f.implied_vol(0.0, 709, 709, T, True) is None and f.implied_vol(1.0, 709, 700, T, True) is None   # below intrinsic
    assert f.years_to_expiry(datetime(2026, 12, 16, 15, 30, tzinfo=CT), "2026-12-16") == 0.0


def test_log_fill_writes_leg_and_net_fields():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fills" / "fills.jsonl"
        rec = f.log_fill(p, "GR-H1", LEGS, spot=709.2, now=NOW, event="entry", fill_price=1.33, qty=2)
        f.log_fill(p, "GR-H1", LEGS, spot=709.0, now=NOW, event="exit")
        rows = [json.loads(x) for x in p.read_text().splitlines()]
        assert len(rows) == 2 and rows[0]["ticket_id"] == "GR-H1" and rows[0]["event"] == "entry" and rows[1]["event"] == "exit"
        for leg in rec["legs"]:
            for k in ("bid", "ask", "mid", "iv", "greeks", "source"):
                assert k in leg, k
            assert leg["source"] == "bs_fallback" and 0.01 < leg["iv"] < 1.0
            assert set(leg["greeks"]) == {"delta", "gamma", "theta", "vega", "rho"}
        n = rec["net"]
        assert n["bid"] == 1.25 and n["ask"] == 1.4 and n["mid"] == 1.325
        assert n["greeks"]["delta"] < 0                                     # put debit spread is short delta
        expect = rec["legs"][0]["greeks"]["delta"] - rec["legs"][1]["greeks"]["delta"]
        assert abs(n["greeks"]["delta"] - expect) < 1e-6
        assert n["iv_long"] == rec["legs"][0]["iv"] and n["iv_diff"] is not None
        assert rows[0]["spot"] == 709.2 and rows[0]["qty"] == 2 and rows[0]["fill_price"] == 1.33


def test_alpaca_snapshot_greeks_preferred():
    snap = {"symbol": "SPY261216C00709000", "side": "long", "latestQuote": {"bp": 2.2, "ap": 2.3},
            "impliedVolatility": 0.1432, "greeks": {"delta": 0.52, "gamma": 0.04, "theta": -0.6, "vega": 0.21, "rho": 0.01}}
    m = f.leg_metrics(snap, spot=709.0, now=NOW)
    assert m["source"] == "alpaca" and m["iv"] == 0.1432 and m["greeks"]["delta"] == 0.52 and m["mid"] == 2.25
    # 0DTE: Alpaca has no greeks -> Black-Scholes fallback
    z = {"symbol": "SPY261215C00709000", "side": "long", "latestQuote": {"bp": 1.0, "ap": 1.1}}
    m0 = f.leg_metrics(z, spot=709.0, now=NOW)
    assert m0["source"] == "bs_fallback" and m0["greeks"]["delta"] > 0
    # no spot and no snapshot greeks -> unavailable, not invented
    assert f.leg_metrics(z, spot=None, now=NOW)["source"] == "unavailable"


def test_mae_mfe_tracker():
    t = f.MaeMfeTracker("GR-H1", entry_value=1.33, qty=2)
    for i, m in enumerate([1.30, 1.10, 1.45, 1.60, 1.20, None, 1.50]):
        t.update(m, ts=f"10:{i:02d}")
    d = t.to_dict()
    assert abs(d["mae"] - (1.10 - 1.33)) < 1e-9 and d["mae_ts"] == "10:01"
    assert abs(d["mfe"] - (1.60 - 1.33)) < 1e-9 and d["mfe_ts"] == "10:03"
    assert d["mae_usd"] == round((1.10 - 1.33) * 200, 2) and d["mfe_usd"] == round((1.60 - 1.33) * 200, 2)
    assert d["marks"] == 6 and d["last"] == 1.50
    t2 = f.MaeMfeTracker.from_dict(d)
    t2.update(1.00, ts="10:10")
    assert t2.to_dict()["mae_ts"] == "10:10" and t2.to_dict()["mfe"] == d["mfe"]
    u = f.MaeMfeTracker("X", 2.0)
    u.update(2.5)
    assert u.to_dict()["mae"] == 0.0 and u.to_dict()["mfe"] == 0.5          # MAE never positive, MFE never negative


if __name__ == "__main__":
    fns = [fn for k, fn in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("ok", fn.__name__)
    print(len(fns), "tests passed")
