#!/usr/bin/env python3
"""Tests for scripts/daily_paper_runner.py (+ _composite, _regime_inputs, _strategies, daily_paper_replay).

Everything runs against in-memory fakes in a temp folder: no network, no broker, no real pod/ files, and the real
pod/runner_control/KILL is never read (each runner gets its own sandbox root). Covers: checkpoints and event triggers,
gates, no wake when nothing changed, the kill flag halting all orders, restart safety, per-symbol routing, the time
window, two-leg reduce-only exits, caps, ticket integrity (no swaps / no pre-trigger entries) and the replay harness.
"""
import json
import math
import os
import sys
import time
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _composite as C            # noqa: E402
import _regime_inputs as RI       # noqa: E402
import _runner_fallbacks as FB    # noqa: E402
import _strategies as S           # noqa: E402
import _ticket_integrity as TI    # noqa: E402
import daily_paper_replay as DR   # noqa: E402
import daily_paper_runner as D    # noqa: E402

CT = C.CT
DAY = date(2026, 12, 16)          # a Wednesday: not a Fed day, not month-end


def ct(h, m, s=5, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=CT)


class FakeData:
    """Synthetic session. price(sym, minute_index) drives 1-minute bars; option mids are a simple smooth function of
    the underlying so spreads have positive value. Records which symbols were asked for (routing test)."""

    def __init__(self, path=None, iwm_path=None, walls=None, gex=-1e8, vol=(20.0, 21.0), tickets=None, quotes_ok=True,
                 iwm_ok=True, rvol_ok=True, gex_date="2026-12-15"):
        self.path = path or (lambda i: 700.0 + 0.04 * i)
        self.iwm_path = iwm_path or (lambda i: 265.0 + 0.01 * i)
        self._walls = walls if walls is not None else {"SPY": {"call_wall": 780.0, "put_wall": 620.0},
                                                       "IWM": {"call_wall": 300.0, "put_wall": 230.0}}
        self.rvol_ok = rvol_ok; self.gex_date = gex_date
        self.gex = gex; self.vol = vol; self._tickets = tickets or []; self.quotes_ok = quotes_ok; self.iwm_ok = iwm_ok
        self.asked = []
        self.quote_override = {}
        self.quote_age = 0.0                     # seconds old every fake quote claims to be

    def px(self, sym, now):
        i = int((now - ct(8, 30, 0)).total_seconds() // 60) - 1
        i = max(i, 0)
        return (self.path if sym == "SPY" else self.iwm_path)(i)

    def bars(self, sym, tf, now):
        self.asked.append(sym)
        if sym == "IWM" and not self.iwm_ok:
            return []
        f = self.path if sym == "SPY" else self.iwm_path
        out = []
        n = int((now - ct(8, 30, 0)).total_seconds() // 60)
        for i in range(max(0, min(n, 390))):
            t0 = ct(8, 30, 0) + timedelta(minutes=i)
            c = f(i); o = f(i - 1) if i else c
            out.append({"t": t0.astimezone(timezone.utc).isoformat(), "o": o, "h": max(o, c) + 0.02, "l": min(o, c) - 0.02,
                        "c": c, "v": 1000 + 10 * i, "tf": 1})
        if tf == "5Min":
            return [b for b in C.aggregate_5m(out) if C.bar_start(b).timestamp() + 300 <= now.timestamp()]
        return out

    def quotes(self, occs, now):
        if not self.quotes_ok:
            return {}
        out = {}
        for o in occs:
            if o in self.quote_override:
                v = self.quote_override[o](now) if callable(self.quote_override[o]) else self.quote_override[o]
                out[o] = {"bid": v, "ask": v, "mid": v, "source": "fake", "ts": now.timestamp() - self.quote_age}
                continue
            p = TI.parse_occ(o)
            s = self.px(p["underlying"], now)
            intr = max(s - p["strike"], 0) if p["right"] == "C" else max(p["strike"] - s, 0)
            m = round(intr + 1.2 * math.exp(-abs(s - p["strike"]) / 4.0) + 0.05, 2)
            out[o] = {"bid": m - 0.01, "ask": m + 0.01, "mid": m, "iv": 0.2, "delta": 0.5, "source": "fake", "ts": now.timestamp() - self.quote_age}
        return out

    def walls(self, sym, now):
        return self._walls.get(sym)

    def slot_curves(self, sym):
        if not self.rvol_ok:
            return None
        cum, out = 0.0, []                                  # curve equal to the synthetic volume: relative volume = 1.0
        for j in range(78):
            for i in range(5 * j, 5 * j + 5):
                cum += 1000 + 10 * i
            t = ct(8, 30, 0) + timedelta(minutes=5 * j)
            out.append({"slot_ct": t.strftime("%H:%M"), "avg_volume": 1.0, "avg_cum_volume": cum})
        return out

    def squeeze(self):
        return None if self.gex is None else {"sign": "positive" if self.gex >= 0 else "negative", "gex": self.gex, "date": self.gex_date}

    def vol_term(self, now):
        return RI.vol_term(*self.vol) if self.vol else None

    def prior_close(self, sym):
        return 700.0 if sym == "SPY" else 265.0

    def iv_prior(self, sym):
        return 20.0

    def tickets(self, now):
        return [dict(t) for t in self._tickets]


class FakeBroker(DR.FakeBroker):
    pass


def make_runner(tmp, data=None, wake=None, day=DAY):
    data = data or FakeData()
    clock = {"now": ct(8, 30)}
    br = FakeBroker(data, lambda: clock["now"])
    wakes = []
    r = D.DailyPaperRunner(day, data, br, run_dir=Path(tmp) / "run", track_path=Path(tmp) / "trades.jsonl",
                           root=Path(tmp) / "sandbox", echo=False, wait_fill_sec=0, sleep=lambda s: None, mode="test",
                           wake=wake or (lambda p: wakes.append(p) or {"status": "recorded"}))
    r._clock = clock; r._wakes = wakes
    return r, br, data


def step(r, now):
    r._clock["now"] = now
    return r.tick(now)


def armed_cand(r, sym="SPY", direction="long", level=None, cid="TEST-SPY-LONG", source="strategy", structure="vertical",
               dte=1, now=None, plan=None, invalidate=None, target=None):
    now = now or r.now
    px = r.data.px(sym, now)
    right = "C" if direction == "long" else "P"
    exp = S.next_trading_day(DAY, dte) if dte else DAY
    if plan is None:
        lk, sk = FB.default_strikes(sym, px, right)
        plan = FB.build_vertical(sym, exp, right, lk, sk)
    c = {"cid": cid, "source": source, "strategy": "opening_range_break", "label": "test", "symbol": sym,
         "direction": direction, "right": right, "dte": dte, "structure": structure,
         "trigger": {"op": ">" if direction == "long" else "<", "level": level if level is not None else px - 1.0, "kind": "close"},
         "invalidate": invalidate or {"op": "<" if direction == "long" else ">", "level": px - 50 if direction == "long" else px + 50},
         "target": target, "plan": plan, "armed_ts": now.timestamp(), "armed_ct": now.isoformat(), "armed_by": "test",
         "qty_cap": None, "size_factor": 1.0, "flags": []}
    r.st["armed"][cid] = c
    return c


def bar_at(h, m, c, hi=None, lo=None):
    t0 = ct(h, m, 0)
    return {"t": t0.astimezone(timezone.utc).isoformat(), "o": c, "h": hi if hi is not None else c + 0.1,
            "l": lo if lo is not None else c - 0.1, "c": c, "v": 1000, "tf": 5}


# ======================================================================================================================
class TestComposite(unittest.TestCase):
    def test_trend_up_scores_positive_and_lists_unavailable(self):
        d = FakeData()
        b1 = d.bars("SPY", "1Min", ct(11, 0))
        res = C.compute("SPY", b1, C.em_from_iv(700, 20))
        self.assertGreater(res["composite"], 0.89)
        self.assertIn(res["grade"], ("LEAN", "TRADE"))
        self.assertTrue(res["trend_confirmed"])
        for k in ("breadth_proxy", "nyse_tick", "cum_delta", "rvol"):
            self.assertTrue(any(u.startswith(k) for u in res["unavailable"]), k)
        self.assertAlmostEqual(sum(res["contributions"].values()), res["composite"], places=3)

    def test_no_bars_or_em_is_unavailable_not_zero(self):
        self.assertIsNone(C.compute("SPY", [], 8.0)["composite"])
        d = FakeData()
        self.assertIsNone(C.compute("SPY", d.bars("SPY", "1Min", ct(10, 0)), None)["composite"])

    def test_or_ib_states_only_after_their_windows(self):
        d = FakeData()
        res = C.compute("SPY", d.bars("SPY", "1Min", ct(8, 59, 0)), 8.8)
        self.assertEqual(res["factors"]["opening_range_state"], 0.0)
        res = C.compute("SPY", d.bars("SPY", "1Min", ct(10, 0, 0)), 8.8)
        self.assertEqual(res["factors"]["opening_range_state"], 1.0)
        self.assertEqual(res["factors"]["initial_balance_state"], 1.0)


class TestRegimeInputs(unittest.TestCase):
    def test_squeeze_prior_day_only(self):
        rows = RI.parse_dix_csv("date,price,dix,gex\n2026-12-10,7046,0.45,-334528727.6\n2026-12-11,7066,0.43,1065944835.8\n")
        g = RI.prior_day_gex(rows, date(2026, 12, 11))
        self.assertEqual(g["date"], "2026-12-10"); self.assertEqual(g["sign"], "negative")
        self.assertEqual(RI.prior_day_gex(rows, date(2026, 12, 14))["sign"], "positive")

    def test_cboe_history_and_term(self):
        h = RI.parse_cboe_history("DATE,OPEN,HIGH,LOW,CLOSE\n12/10/2026,1,1,1,26.23\n12/11/2026,1,1,1,23.25\n")
        self.assertEqual(RI.prior_close(h, date(2026, 12, 11)), 26.23)
        self.assertEqual(RI.vol_term(26.0, 25.0)["state"], "backwardation")
        self.assertEqual(RI.straddle_em(2.0, 2.0), 5.0)
        self.assertIsNone(RI.straddle_em(None, 2.0))

    def test_regime_source_failure_is_none_not_pass(self):
        src = RI.RegimeSource(fetch=lambda u, h: (_ for _ in ()).throw(OSError("down")))
        self.assertIsNone(src.squeeze(DAY)); self.assertTrue(src.errors)


class TestTicketParsing(unittest.TestCase):
    def test_plain_zone_and_nofit(self):
        base = {"contract": "SPY 706P exp 2026-12-14 (put)", "contracts": 1, "underlying_stop": 708.25, "target_underlying": 700,
                "quote_timestamp": "Underlying quotes 2026-12-11 11:35:25 CT"}
        c = S.parse_ticket({**base, "ticket_id": "A", "underlying_trigger": "SPY 5-min bar CLOSES below 706.75 in negative gamma"}, date(2026, 12, 11))
        self.assertEqual(c["trigger"], {"op": "<", "level": 706.75, "kind": "close"}); self.assertEqual(c["structure"], "single")
        z = S.parse_ticket({**base, "ticket_id": "B", "contract": "IWM 265C exp 2026-12-14 (call)", "underlying_stop": 264.4,
                            "underlying_trigger": "IWM trades down into 264.70-264.90, then a 5-min bar CLOSES back above 264.90. Long only; not armed if IWM already closed a 5-min bar below 264.40."},
                           date(2026, 12, 11))
        self.assertEqual(z["trigger"]["kind"], "zone_close"); self.assertEqual(z["trigger"]["zone"]["disarm_below"], 264.4)
        n = S.parse_ticket({**base, "ticket_id": "C", "underlying_trigger": "SPY CLOSES above 711.45 with RVOL not fading"}, date(2026, 12, 11))
        self.assertIn("no_fit", n)


# ======================================================================================================================
class TestCheckpointsAndEvents(unittest.TestCase):
    def test_checkpoint_schedule_and_late_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            self.assertIsNone(r.due_checkpoint(ct(8, 59)))
            self.assertEqual(r.due_checkpoint(ct(9, 0)), "09:00")
            self.assertEqual(r.due_checkpoint(ct(11, 15)), "10:30")      # late start: only the latest one runs
            r.start(ct(8, 30))
            labels = []
            t = ct(8, 30)
            while t <= ct(14, 35):
                out = step(r, t)
                if out["scored"] is not None:
                    labels.append(r.st["scorings"][-1]["label"])
                t += timedelta(minutes=1)
            cps = [l for l in labels if l.startswith("checkpoint")]
            self.assertEqual(cps, ["checkpoint " + c for c in D.CHECKPOINTS])
            for c in D.CHECKPOINTS:
                hh = c.replace(":", "")
                self.assertTrue((r.run_dir / f"snapshot_{hh}.json").exists())
                self.assertTrue((r.run_dir / f"candidates_{hh}.json").exists())

    def _regime(self, gex=-1.0, vix=(20, 21)):
        return {"gamma": {"sign": "positive" if gex >= 0 else "negative"}, "vol_term": RI.vol_term(*vix)}

    def test_events_gamma_vol_composite_and_levels(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.ctx = {"SPY": {"comp": {"composite": 0.5}, "walls": {"call_wall": 710.0}, "em_bounds": {"upper": 712.0, "lower": 690.0}},
                     "IWM": {"comp": {"composite": 0.1}}}
            self.assertEqual(r.detect_events(self._regime(), {}), [])                 # first look: baseline only
            self.assertEqual(r.detect_events(self._regime(), {}), [])                 # nothing changed: no event
            ev = r.detect_events(self._regime(gex=1.0), {})
            self.assertTrue(any("gamma regime flipped" in e for e in ev))
            ev = r.detect_events(self._regime(gex=1.0, vix=(22, 21)), {})
            self.assertTrue(any("VIX crossed above VIX3M" in e for e in ev))
            r.ctx["SPY"]["comp"]["composite"] = 0.95
            ev = r.detect_events(self._regime(gex=1.0, vix=(22, 21)), {})
            self.assertTrue(any("SPY composite crossed +0.89" in e for e in ev))
            ev = r.detect_events(self._regime(gex=1.0, vix=(22, 21)), {"SPY": [bar_at(10, 0, 709.9, hi=710.2, lo=709.5)]})
            self.assertFalse(any("wall" in e for e in ev), "walls are log-only: touching one is not an event")
            ev = r.detect_events(self._regime(gex=1.0, vix=(22, 21)), {"SPY": [bar_at(10, 10, 711.9, hi=712.1, lo=711.5)]})
            self.assertTrue(any("upper expected-move edge" in e for e in ev))

    def test_event_rescore_between_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            for t in (ct(9, 0), ct(9, 1)):
                step(r, t)
            n = len(r.st["scorings"])
            r.st["signals"]["gamma"] = "positive"                                   # data now says negative -> flip
            step(r, ct(9, 5))
            self.assertGreater(len(r.st["scorings"]), n)
            self.assertIn("gamma regime flipped", r.st["scorings"][-1]["label"])


class TestGates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r, self.br, self.d = make_runner(self.tmp.name)
        self.r.start(ct(8, 30))
        self.reg = {"gamma": {"sign": "negative"}, "vol_term": RI.vol_term(20, 21)}

    def tearDown(self):
        self.tmp.cleanup()

    def cand(self, **kw):
        base = {"cid": "G-1", "source": "strategy", "strategy": "opening_range_break", "label": "t", "symbol": "SPY",
                "direction": "long", "right": "C", "dte": 1, "structure": "vertical", "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 690.0}, "target": 720.0}
        base.update(kw)
        return base

    def ctx_at(self, now):
        self.r.now = now
        for s in D.SYMBOLS:
            self.r.ctx[s] = self.r._context(s, now, full=True)

    def test_passes_inside_window(self):
        self.ctx_at(ct(10, 0))
        res = self.r.evaluate(self.cand(), self.reg, ct(10, 0))
        self.assertTrue(res["ok"], res["reasons"]); self.assertEqual(res["plan"]["structure"], "vertical")
        self.assertLessEqual(FB.worst_case(res["plan"]["net_at_arm"], 1), 550)

    def test_time_gate_after_1430(self):
        self.ctx_at(ct(14, 31))
        res = self.r.evaluate(self.cand(), self.reg, ct(14, 31))
        self.assertFalse(res["ok"]); self.assertTrue(any("no new risk" in x for x in res["reasons"]), res["reasons"])

    def test_fomc_blackout(self):
        fed = date(2026, 12, 9)
        r, br, d = make_runner(self.tmp.name + "/fed", day=fed)
        r.now = ct(13, 0, day=fed)
        res = r.evaluate(self.cand(), self.reg, ct(13, 0, day=fed))
        self.assertTrue(any("FOMC decision day" in x for x in res["reasons"]), res["reasons"])
        res = r.evaluate(self.cand(), self.reg, ct(13, 10, day=fed))              # window is 12:30-13:05 CT
        self.assertFalse(any("FOMC" in x for x in res["reasons"]))

    def test_month_end_half_flag(self):
        self.assertEqual(FB.month_end_half(ct(10, 0, day=date(2026, 12, 31)))["factor"], 0.5)
        self.assertEqual(FB.month_end_half(ct(10, 0))["factor"], 1.0)

    def test_single_leg_ticket_refused_without_trend_grade_and_never_converted(self):
        self.ctx_at(ct(10, 0))
        self.r.ctx["SPY"]["comp"]["composite"] = 0.3
        t = self.cand(cid="ITGT-X", source="ticket", structure="single",
                      contract={"underlying": "SPY", "strike": 705.0, "right": "C", "expiry": S.next_trading_day(DAY).isoformat()})
        res = self.r.evaluate(t, self.reg, ct(10, 0))
        self.assertFalse(res["ok"])
        self.assertTrue(any("never converted" in x for x in res["reasons"]))
        self.assertIsNone(res["plan"])

    def test_expected_move_gate(self):
        self.ctx_at(ct(10, 0))
        self.r.ctx["SPY"]["comp"]["trend_confirmed"] = False
        real = self.d.quotes

        def cheap_puts(occs, now):                     # straddle EM collapses -> breakeven too far for it
            out = real(occs, now)
            for o, v in out.items():
                if TI.parse_occ(o)["right"] == "P":
                    out[o] = {**v, "bid": 0.01, "ask": 0.03, "mid": 0.02}
            return out
        self.d.quotes = cheap_puts
        res = self.r.evaluate(self.cand(), self.reg, ct(10, 0))
        self.assertTrue(any(x.startswith("expected move") for x in res["reasons"]), res["reasons"])
        self.d.quotes = real
        res = self.r.evaluate(self.cand(), self.reg, ct(10, 0))
        self.assertFalse(any(x.startswith("expected move") for x in res["reasons"]), res["reasons"])

    def test_positive_gamma_no_longer_looks_at_walls(self):
        self.d._walls = {"SPY": {"call_wall": 760.0, "put_wall": 650.0}}
        self.ctx_at(ct(10, 0))
        self.r.ctx["SPY"]["comp"]["grade"] = "LEAN"
        res = self.r.evaluate(self.cand(), {"gamma": {"sign": "positive", "date": "2026-12-15"}, "vol_term": RI.vol_term(20, 21)}, ct(10, 0))
        self.assertFalse(any("wall" in x.lower() for x in res["reasons"]), res["reasons"])

    def test_one_expression_per_view_and_entry_cap(self):
        self.ctx_at(ct(10, 0))
        armed_cand(self.r, cid="OTHER", now=ct(10, 0))
        res = self.r.evaluate(self.cand(), self.reg, ct(10, 0))
        self.assertTrue(any("one expression per view" in x for x in res["reasons"]), res["reasons"])
        self.r.st["armed"].clear(); self.r.st["entries"] = D.MAX_ENTRIES
        res = self.r.evaluate(self.cand(), self.reg, ct(10, 0))
        self.assertTrue(any("entry cap" in x for x in res["reasons"]))

    def test_one_contract_over_cap_is_refused(self):
        self.ctx_at(ct(10, 0))
        plan = FB.build_vertical("SPY", S.next_trading_day(DAY), "C", 700, 705)
        for l in plan["legs"]:
            self.d.quote_override[l["occ"]] = 9.0 if l["side"] == "buy" else 2.0     # net 7.00 -> $700 > $550
        c = self.cand()
        self.r.ctx["SPY"]["price"] = 700.2
        res = self.r.evaluate(c, self.reg, ct(10, 0))
        self.assertFalse(res["ok"]); self.assertTrue(any("above the 550 dollar cap" in x for x in res["reasons"]))

    def test_opposing_strong_composite_caps_one_contract(self):
        self.ctx_at(ct(10, 0))
        self.r.ctx["SPY"]["comp"]["composite"] = 1.2
        res = self.r.evaluate(self.cand(direction="short", right="P", trigger={"op": "<", "level": 701.0, "kind": "close"},
                                        invalidate={"op": ">", "level": 720.0}), self.reg, ct(10, 0))
        self.assertEqual(res["qty_cap"], 1); self.assertTrue(any("opposes a strong composite" in f for f in res["flags"]))


class TestCaps(unittest.TestCase):
    def test_size_vertical_floor_never_beats_cap(self):
        self.assertEqual(FB.size_vertical(2.32), 2)
        self.assertEqual(FB.size_vertical(5.50), 1)
        self.assertEqual(FB.size_vertical(5.51), 0)
        for net in (0.05, 0.4, 1.0, 2.7, 5.5):
            self.assertLessEqual(FB.worst_case(net, FB.size_vertical(net)), 550)

    def test_pair_cap_reduces_qty(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            r.st["positions"].append({"cid": "IWM-1", "symbol": "IWM", "direction": "long", "worst_case": 500.0,
                                      "plan": FB.build_vertical("IWM", S.next_trading_day(DAY), "C", 265, 267), "qty": 1})
            c = armed_cand(r, now=ct(10, 0, 0))
            for l in c["plan"]["legs"]:
                d.quote_override[l["occ"]] = 3.0 if l["side"] == "buy" else 1.5      # net 1.50 -> 3 lots alone, pair cap allows 2
            r.now = ct(10, 5)
            bar = bar_at(10, 0, c["trigger"]["level"] + 1)
            pos = r.try_entry(c, TI.make_evidence(bar, True, op=">", level=c["trigger"]["level"]), ct(10, 5), None)
            self.assertIsNotNone(pos)
            self.assertEqual(pos["qty"], 2)
            self.assertLessEqual(pos["worst_case"] + 500.0, 825.0)


class TestEntryIntegrity(unittest.TestCase):
    def test_no_pre_trigger_and_no_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            c = armed_cand(r, now=ct(10, 0, 0))
            lvl = c["trigger"]["level"]
            r.now = ct(10, 5)
            # trigger not met on the close (only touched intrabar)
            bad = bar_at(10, 0, lvl - 0.5, hi=lvl + 1)
            self.assertIsNone(r.try_entry(c, TI.make_evidence(bad, True, op=">", level=lvl), ct(10, 5), None))
            # bar still forming
            forming = bar_at(10, 3, lvl + 1)
            self.assertIsNone(r.try_entry(c, TI.make_evidence(forming, True, op=">", level=lvl), ct(10, 5), None))
            # a different contract is never traded
            other = FB.build_vertical("SPY", S.next_trading_day(DAY), "P", 700, 695)
            ok_bar = bar_at(10, 0, lvl + 1)
            self.assertIsNone(r.try_entry(c, TI.make_evidence(ok_bar, True, op=">", level=lvl), ct(10, 5), None, proposed_plan=other))
            self.assertEqual(r.ledger.state(c["cid"]), "expired")                     # skipped and logged, not swapped
            self.assertEqual(len(br.orders), 0)

    def test_trigger_bar_before_arming_cannot_fire(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            c = armed_cand(r, now=ct(10, 7, 0))
            r.now = ct(10, 8)
            old = bar_at(10, 0, c["trigger"]["level"] + 1)                            # closed 10:05, armed 10:07
            self.assertIsNone(r.try_entry(c, TI.make_evidence(old, True, op=">", level=c["trigger"]["level"]), ct(10, 8), None))
            self.assertEqual(len(br.orders), 0)


class TestKillFlag(unittest.TestCase):
    def test_kill_flag_halts_entries_and_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            step(r, ct(9, 50))
            c = armed_cand(r, now=ct(9, 50))
            import _reduce_only as RO
            RO.set_kill("test", "test", root=r.root)
            for t in range(10):
                step(r, ct(9, 51) + timedelta(minutes=t))
            self.assertEqual(len(br.orders), 0, "no entry while killed")
            # an open position whose exit is due is NOT closed while killed
            r.st["armed"].clear()
            plan = c["plan"]
            br.pos[plan["legs"][0]["occ"]] = 1; br.pos[plan["legs"][1]["occ"]] = -1
            r.st["positions"].append({"cid": "P1", "strategy": "x", "label": "x", "symbol": "SPY", "direction": "long", "plan": plan,
                                      "qty": 1, "entry_net": 2.0, "worst_case": 200.0, "filled_ct": ct(9, 0).isoformat(),
                                      "filled_ts": ct(9, 0).timestamp(), "invalidate": None, "target": None, "dte0": False,
                                      "be_armed": False, "mae_mfe": {"entry": 2.0, "low": 2.0, "high": 2.0}, "exit_attempts": 0})
            step(r, ct(14, 56))
            self.assertEqual(len(br.orders), 0, "no exit while killed")
            self.assertTrue(any(json.loads(l)["ev"] == "EXIT_HELD_KILL_FLAG" for l in Path(r.log_path).read_text().splitlines()))
            RO.clear_kill(root=r.root)
            step(r, ct(14, 57))
            self.assertEqual(len(br.orders), 1)
            self.assertEqual(br.orders[0]["body"]["order_class"], "mleg")
            self.assertEqual(br.pos.get(plan["legs"][0]["occ"], 0), 0); self.assertEqual(br.pos.get(plan["legs"][1]["occ"], 0), 0)


class TestRestartSafety(unittest.TestCase):
    def test_disarm_rebuilt_after_restart_and_entered_never_reenters(self):
        with tempfile.TemporaryDirectory() as tmp:
            # IWM drops below the disarm level after the ticket is armed, while no process is running
            path = lambda i: 265.0 if i < 100 else 264.0
            d = FakeData(iwm_path=path)
            r, br, _ = make_runner(tmp, data=d)
            r.start(ct(9, 0))
            plan = {"structure": "single", "underlying": "IWM", "expiry": "2026-12-17", "right": "C",
                    "legs": [{"occ": FB.occ("IWM", date(2026, 12, 17), "C", 265), "strike": 265, "side": "buy"}]}
            z = {"zl": 264.7, "zh": 264.9, "dir": "up", "level": 264.9, "disarm_below": 264.4}
            r.st["armed"]["ITGT-Z"] = {"cid": "ITGT-Z", "source": "ticket", "strategy": "tactician_ticket", "label": "t", "symbol": "IWM",
                                       "direction": "long", "right": "C", "trigger": {"op": ">", "level": 264.9, "kind": "zone_close", "zone": z},
                                       "invalidate": {"op": "<", "level": 264.0}, "plan": plan, "armed_ts": ct(9, 0).timestamp(),
                                       "armed_ct": ct(9, 0).isoformat()}
            r.save()
            # new process two hours later
            r2, br2, _ = make_runner(tmp, data=d)
            r2.start(ct(11, 30))
            self.assertEqual(r2.ledger.state("ITGT-Z"), "disarmed")
            self.assertNotIn("ITGT-Z", r2.st["armed"])
            # an entered ticket is terminal for every later process
            r2.ledger.mark("ENTERED-1", "entered", "x")
            r3, _, _ = make_runner(tmp, data=d)
            r3.start(ct(12, 0))
            self.assertTrue(r3.ledger.is_terminal("ENTERED-1"))

    def test_bar_closed_before_restart_does_not_fire(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(9, 0))
            armed_cand(r, now=ct(9, 0), level=0.0)                                    # any close meets the trigger
            r.save()
            r2, br2, _ = make_runner(tmp, data=d)
            r2.start(ct(10, 2))
            r2.st["last_bar"]["SPY"] = None
            r2._clock["now"] = ct(10, 2)
            r2.manage_entries(ct(10, 2), {"SPY": [bar_at(9, 55, 705.0)]}, None)      # closed 10:00, before the restart
            self.assertEqual(len(br2.orders), 0)


class TestRouting(unittest.TestCase):
    def test_each_symbol_uses_its_own_data_and_iwm_without_data_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = FakeData(iwm_ok=False)
            r, br, _ = make_runner(tmp, data=d)
            r.start(ct(8, 30))
            r.now = ct(10, 0)
            for s in D.SYMBOLS:
                r.ctx[s] = r._context(s, ct(10, 0), full=True)
            self.assertIsNone(r.ctx["IWM"]["comp"]["composite"])
            self.assertIsNotNone(r.ctx["SPY"]["comp"]["composite"])
            res = r.evaluate({"cid": "I-1", "source": "strategy", "strategy": "x", "label": "x", "symbol": "IWM", "direction": "long",
                              "right": "C", "dte": 1, "structure": "vertical", "trigger": {"op": ">", "level": 265.5, "kind": "close"}},
                             {"gamma": {"sign": "negative"}, "vol_term": None}, ct(10, 0))
            self.assertFalse(res["ok"]); self.assertTrue(any("IWM price bars are unavailable" in x for x in res["reasons"]))
            self.assertIn("IWM", d.asked); self.assertIn("SPY", d.asked)

    def test_strategy_candidates_use_only_their_symbol(self):
        d = FakeData(iwm_path=lambda i: 265.0 + 0.03 * i)
        comp = C.compute("IWM", d.bars("IWM", "1Min", ct(11, 0)), C.em_from_iv(265, 20))
        cands = S.strategy_candidates("IWM", comp, None, DAY, ct(11, 0), d.bars("IWM", "5Min", ct(11, 0)))
        self.assertTrue(cands)
        self.assertTrue(all(c["symbol"] == "IWM" for c in cands))
        want_struct = S.select_structure(comp["composite"], comp["trend_confirmed"])
        self.assertTrue(all(c["structure"] == want_struct for c in cands))


class TestTimeWindowAndExits(unittest.TestCase):
    def _pos(self, r, br, dte0=False, entry=2.0):
        exp = DAY if dte0 else S.next_trading_day(DAY)
        plan = FB.build_vertical("SPY", exp, "C", 705, 710)
        br.pos[plan["legs"][0]["occ"]] = 2; br.pos[plan["legs"][1]["occ"]] = -2
        p = {"cid": "W-0" if dte0 else "W-1", "strategy": "x", "label": "x", "symbol": "SPY", "direction": "long", "plan": plan,
             "qty": 2, "entry_net": entry, "worst_case": entry * 200, "filled_ct": ct(13, 0).isoformat(),
             "filled_ts": ct(13, 0).timestamp(), "invalidate": None, "target": None, "dte0": dte0,
             "be_armed": False, "mae_mfe": {"entry": entry, "low": entry, "high": entry}, "exit_attempts": 0}
        r.st["positions"].append(p)
        return p

    def test_exit_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            p0 = {"dte0": True, "entry_net": 2.0, "filled_ts": ct(13, 0).timestamp(), "mae_mfe": {"low": 2, "high": 2}, "direction": "long"}
            p1 = dict(p0, dte0=False)
            self.assertIsNone(r.exit_reason(dict(p0), 2.1, [], ct(14, 44)))
            self.assertIn("2:45", r.exit_reason(dict(p0), 2.1, [], ct(14, 45)))
            self.assertIsNone(r.exit_reason(dict(p1), 2.1, [], ct(14, 45)))
            self.assertIn("2:49", r.exit_reason(dict(p1), 2.1, [], ct(14, 49)))
            self.assertIn("2:55", r.exit_reason(dict(p1), None, [], ct(14, 55)))

    def test_stop_policy_v2_on_net_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            base = {"dte0": False, "entry_net": 2.0, "filled_ts": ct(10, 0).timestamp(), "direction": "long"}
            p = dict(base, mae_mfe={"low": 2, "high": 2})
            self.assertIn("catastrophe", r.exit_reason(p, 0.79, [], ct(10, 10)))
            p = dict(base, mae_mfe={"low": 2, "high": 2})
            self.assertIsNone(r.exit_reason(p, 3.05, [], ct(10, 10))); self.assertTrue(p["be_armed"])
            self.assertIn("breakeven", r.exit_reason(p, 1.99, [], ct(10, 20)))
            p = dict(base, mae_mfe={"low": 2, "high": 2})
            self.assertIn("afternoon target", r.exit_reason(p, 3.0, [], ct(13, 5)))
            p = dict(base, mae_mfe={"low": 2, "high": 2})
            self.assertIn("no progress", r.exit_reason(p, 1.9, [], ct(11, 16)))
            p = dict(base, mae_mfe={"low": 2, "high": 2}, invalidate={"op": "<", "level": 700.0})
            self.assertIn("structure stop", r.exit_reason(p, 2.1, [bar_at(10, 30, 699.5)], ct(10, 36)))

    def test_no_entry_after_1430_and_flat_by_1455(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            step(r, ct(14, 20))
            c = armed_cand(r, now=ct(14, 20), level=0.0)
            for m in range(21, 36):
                step(r, ct(14, m))
            entries = [o for o in br.orders if o["body"].get("legs", [{}])[0].get("position_intent") == "buy_to_open"]
            self.assertTrue(all(D.hm(datetime.fromisoformat(o["ct"])) < (14, 30) for o in entries))
            self.assertNotIn(c["cid"], r.st["armed"])
            self._pos(r, br, dte0=True); self._pos(r, br, dte0=False)
            for m in range(36, 60):
                step(r, ct(14, m))
            self.assertEqual(r.st["positions"], [])
            closes = {x["cid"]: x["exit_ct"] for x in r.st["closed"]}
            self.assertLessEqual(closes["W-0"][11:16], "14:45"); self.assertLessEqual(closes["W-1"][11:16], "14:49")


class TestTwoLegExit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r, self.br, self.d = make_runner(self.tmp.name)
        self.r.start(ct(8, 30)); self.r.now = ct(11, 0)
        self.plan = FB.build_vertical("SPY", S.next_trading_day(DAY), "C", 705, 710)
        self.pos = {"cid": "X-1", "strategy": "x", "label": "x", "symbol": "SPY", "direction": "long", "plan": self.plan, "qty": 2,
                    "entry_net": 2.0, "worst_case": 400.0, "filled_ct": ct(10, 0).isoformat(), "filled_ts": ct(10, 0).timestamp(),
                    "invalidate": None, "target": None, "dte0": False, "be_armed": False,
                    "mae_mfe": {"entry": 2.0, "low": 2.0, "high": 2.0}, "exit_attempts": 0}
        self.r.st["positions"].append(self.pos)

    def tearDown(self):
        self.tmp.cleanup()

    def test_both_legs_one_mleg_order(self):
        L, Sh = self.plan["legs"][0]["occ"], self.plan["legs"][1]["occ"]
        self.br.pos = {L: 2, Sh: -2}
        out = self.r.close_position(self.pos, "test", 2.5, {}, ct(11, 0))
        self.assertEqual(out["action"], "sent")
        body = self.br.orders[-1]["body"]
        self.assertEqual(body["order_class"], "mleg"); self.assertEqual(body["qty"], "2")
        intents = {l["symbol"]: l["position_intent"] for l in body["legs"]}
        self.assertEqual(intents, {L: "sell_to_close", Sh: "buy_to_close"})
        self.assertEqual(self.br.pos.get(L), 0); self.assertEqual(self.br.pos.get(Sh), 0)
        self.assertEqual(self.r.st["positions"], [])
        trade = json.loads(Path(self.r.track_path).read_text().splitlines()[-1])
        self.assertEqual(trade["strategy"], "x"); self.assertIn("setup_type", trade); self.assertIn("regime_tags", trade)

    def test_qty_capped_by_broker_on_both_legs(self):
        L, Sh = self.plan["legs"][0]["occ"], self.plan["legs"][1]["occ"]
        self.br.pos = {L: 1, Sh: -2}
        self.r.close_position(self.pos, "test", 2.5, {}, ct(11, 0))
        self.assertEqual(self.br.orders[-1]["body"]["qty"], "1")
        self.assertGreaterEqual(self.br.pos.get(L, 0), 0)                            # never sold below zero

    def test_close_with_a_lone_leg_routes_to_the_lone_leg_policy(self):
        L, Sh = self.plan["legs"][0]["occ"], self.plan["legs"][1]["occ"]
        self.br.pos = {Sh: -2}                                                        # long leg already gone
        out = self.r.close_position(self.pos, "test", 2.5, {}, ct(11, 0))
        self.assertEqual(out["action"], "covered")                                    # no mleg close is ever sent for a lone leg
        self.assertTrue(all(o["body"].get("order_class") != "mleg" for o in self.br.orders))

    def test_neither_leg_held_sends_nothing(self):
        self.br.pos = {}
        out = self.r.close_position(self.pos, "test", 2.5, {}, ct(11, 0))
        self.assertEqual(out["action"], "not_held"); self.assertEqual(self.br.orders, [])


def read_log(r):
    p = Path(r.run_dir) / "log.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


class TestWake(unittest.TestCase):
    def test_wake_only_on_new_arm_or_flip_and_never_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            reg = {"gamma": {"sign": "negative"}, "vol_term": RI.vol_term(20, 21)}
            r.score(ct(9, 0), "checkpoint 09:00", "0900", reg)
            n0 = len(r._wakes)
            r.score(ct(9, 1), "again", "0901", reg)                                 # nothing changed
            self.assertEqual(len(r._wakes), n0)
            r.score(ct(9, 2), "flip", "0902", {"gamma": {"sign": "positive"}, "vol_term": RI.vol_term(20, 21)})
            self.assertEqual(len(r._wakes), n0 + 1)
            self.assertIn("gamma regime negative to positive", r._wakes[-1]["regime_flip"])
            r.score(ct(9, 3), "same", "0903", {"gamma": {"sign": "positive"}, "vol_term": RI.vol_term(20, 21)})
            self.assertEqual(len(r._wakes), n0 + 1)

    def test_no_webhook_files_a_wake_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = FakeData()
            r = D.DailyPaperRunner(DAY, data, FakeBroker(data, lambda: ct(9, 0)), run_dir=Path(tmp) / "run",
                                   track_path=Path(tmp) / "t.jsonl", root=Path(tmp) / "sb", echo=False, mode="test")
            os.environ.pop("HORSEY_CIO_WEBHOOK_URL", None)
            res = r._wake_default({"event": "paper_runner_wake"})
            self.assertIn("filed", res["status"])
            self.assertTrue((Path(tmp) / "run" / "wake_requests.jsonl").exists())


class TestReplayHarness(unittest.TestCase):
    def test_replay_runs_offline_with_fake_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = FakeData(path=lambda i: 700.0 + (0.0 if i < 30 else 0.05 * (i - 30)))
            rep = DR.run_replay(DAY, Path(tmp) / "replay", Path(tmp), data=d)
            for k in ("no_swaps", "no_pre_trigger_entries", "window_holds", "all_flat_by_1455"):
                self.assertTrue(rep["checks"][k], k)
            self.assertEqual([c["label"] for c in rep["checkpoints"] if c["label"].startswith("checkpoint")],
                             ["checkpoint " + c for c in D.CHECKPOINTS])
            self.assertGreaterEqual(rep["trades_n"], 1)
            for t in rep["trades"]:
                self.assertLessEqual(t["worst_case"], 550)
                self.assertLess(t["entry_ct"], "14:30")
            self.assertTrue((Path(tmp) / "replay" / "replay_report.json").exists())
            self.assertFalse((Path(tmp) / "pod").exists(), "replay never writes into a real pod folder")

    def test_fake_broker_has_no_network(self):
        src = (HERE / "daily_paper_replay.py").read_text()
        cls = src.split("class FakeBroker")[1].split("class ReplayData")[0]
        self.assertNotIn("urllib", cls); self.assertNotIn("alpaca_request", cls)


class TestHygiene(unittest.TestCase):
    def test_paper_host_only_and_no_live_host(self):
        src = (HERE / "daily_paper_runner.py").read_text()
        self.assertNotIn("api.alpaca.markets\"", src.replace("paper-api.alpaca.markets", ""))
        self.assertIn("refusing to run: broker host is not the Alpaca paper host", src)



class TestSharedModules(unittest.TestCase):
    """The runner routes through the shared scripts/_verticals.py, _entry_gates.py and _fill_log.py."""

    def test_real_modules_loaded(self):
        self.assertIsNotNone(D._V); self.assertIsNotNone(D._G); self.assertIsNotNone(D._F)

    def test_expiry_skips_nyse_holiday(self):
        self.assertEqual(D.next_td(date(2026, 12, 24), 1), date(2026, 12, 28))
        self.assertEqual(D.next_td(date(2026, 12, 15), 2), date(2026, 12, 17))

    def test_pair_cap_825_same_direction(self):
        spy = [{"ticket_id": "A", "symbol": "SPY", "direction": "long", "worst_case": 464.0}]
        self.assertFalse(D.V.pair_cap_ok(spy, {"ticket_id": "B", "symbol": "IWM", "direction": "long", "worst_case": 400.0})["ok"])
        self.assertTrue(D.V.pair_cap_ok(spy, {"ticket_id": "B", "symbol": "IWM", "direction": "long", "worst_case": 300.0})["ok"])
        self.assertFalse(D.V.pair_cap_ok([], {"ticket_id": "B", "symbol": "IWM", "direction": "long", "worst_case": 600.0})["ok"])

    def test_close_is_one_mleg_reduce_only_with_credit_limit(self):
        plan = D.V.build_vertical("SPY", date(2026, 12, 17), "C", 700.0, 705.0)
        L, Sh = plan["legs"][0]["occ"], plan["legs"][1]["occ"]
        cp = D.V.close_plan(plan, 3, {L: 2, Sh: -2}, 1.5, "x-out")
        self.assertTrue(cp["ok"]); self.assertEqual(cp["qty"], 2)
        b = cp["payload"]
        self.assertEqual(b["order_class"], "mleg"); self.assertTrue(b["limit_price"].startswith("-"))
        self.assertEqual({l["position_intent"] for l in b["legs"]}, {"sell_to_close", "buy_to_close"})
        self.assertEqual(D.V.close_plan(plan, 1, {}, None, "x")["code"], "NOT_OPEN")

    def test_open_payload_refuses_over_cap(self):
        plan = D.V.build_vertical("SPY", date(2026, 12, 17), "C", 700.0, 705.0)
        L, Sh = plan["legs"][0]["occ"], plan["legs"][1]["occ"]
        q = {L: {"bid": 4.0, "ask": 4.1}, Sh: {"bid": 1.0, "ask": 1.1}}
        with self.assertRaises(ValueError):
            D.V.open_payload(plan, 2, 3.0, q, "C1", "C1-in")
        b = D.V.open_payload(plan, 1, 3.0, q, "C1", "C1-in")
        self.assertEqual(b["qty"], "1"); self.assertEqual(b["limit_price"], "3.00")



class LimitRefusingBroker(FakeBroker):
    """Fake broker that leaves the first N single-leg limit orders unfilled (marketable-limit retry tests)."""
    refuse = 0

    def request(self, method, path, params=None, body=None):
        if method == "POST" and path == "/v2/orders" and (body or {}).get("type") == "limit" and (body or {}).get("order_class") != "mleg":
            self.n += 1
            o = {"id": f"fake-{self.n}", "status": "canceled" if self.refuse > 0 else None, "filled_qty": "0", "body": dict(body)}
            if self.refuse > 0:
                self.refuse -= 1
                self.orders.append(o)
                return o
            self.n -= 1
        return super().request(method, path, params=params, body=body)


class TestLoneLegs(unittest.TestCase):
    """CIO policy (Dec 15): lone SHORT -> buy back now, reduce-only, mid +10%, up to 3 tries, wake once; lone LONG -> no order,
    single-leg position under the ticket's exits, wake once; a missing leg is never re-opened."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r, self.br, self.d = make_runner(self.tmp.name)
        self.br = LimitRefusingBroker(self.d, lambda: self.r._clock["now"])
        self.r.req = self.br.request
        self.r.start(ct(8, 30)); self.r.now = ct(11, 0); self.r._clock["now"] = ct(11, 0)
        self.plan = FB.build_vertical("SPY", S.next_trading_day(DAY), "C", 705, 710)
        self.L, self.Sh = self.plan["legs"][0]["occ"], self.plan["legs"][1]["occ"]
        self.pos = {"cid": "X-1", "strategy": "x", "label": "Test setup", "symbol": "SPY", "direction": "long", "plan": self.plan, "qty": 2,
                    "entry_net": 2.0, "worst_case": 400.0, "filled_ct": ct(10, 55).isoformat(), "filled_ts": ct(10, 55).timestamp(),
                    "invalidate": None, "target": None, "dte0": False, "be_armed": False,
                    "mae_mfe": {"entry": 2.0, "low": 2.0, "high": 2.0}, "exit_attempts": 0, "entry_leg_mids": {self.L: 3.0, self.Sh: 1.0}}
        self.r.st["positions"].append(self.pos)

    def tearDown(self):
        self.tmp.cleanup()

    def _reset(self):
        self.tearDown(); self.setUp()

    def opens_of(self, occ):
        return [o for o in self.br.orders if o["body"].get("symbol") == occ and o["body"].get("side") == "buy"]

    def test_lone_short_bought_back_reduce_only_at_mid_plus_10pct_then_woken_once(self):
        self.br.pos = {self.Sh: -2}
        mid = self.d.quotes([self.Sh], ct(11, 0))[self.Sh]["mid"]
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(len(self.br.orders), 1)
        b = self.br.orders[0]["body"]
        self.assertEqual((b["symbol"], b["side"], b["type"], b["qty"], b["position_intent"]), (self.Sh, "buy", "limit", "2", "buy_to_close"))
        self.assertAlmostEqual(float(b["limit_price"]), round(mid * 1.10, 2), places=2)
        self.assertFalse(self.br.pos.get(self.Sh)); self.assertFalse(self.br.pos.get(self.L))
        self.assertEqual(self.r.st["positions"], [])
        self.assertEqual(len(self.r._wakes), 1)
        self.r.lone_leg_check(ct(11, 1), None)
        self.assertEqual(len(self.r._wakes), 1); self.assertEqual(len(self.br.orders), 1)

    def test_lone_short_quantity_never_exceeds_what_is_held(self):
        self.br.pos = {self.Sh: -1}                                                   # position says 2, broker holds 1
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(self.br.orders[0]["body"]["qty"], "1")
        self.assertFalse(self.br.pos.get(self.Sh))

    def test_lone_short_retries_up_to_three_times(self):
        self.br.pos = {self.Sh: -2}; self.br.refuse = 2
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(len(self.br.orders), 3)                                      # two unfilled, third fills
        self.assertFalse(self.br.pos.get(self.Sh)); self.assertEqual(self.r.st["positions"], [])
        self.assertEqual(len(self.r._wakes), 1)

    def test_lone_short_all_three_tries_fail_keeps_trying_next_loop_and_wakes_once(self):
        self.br.pos = {self.Sh: -2}; self.br.refuse = 3
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(len(self.br.orders), 3)
        self.assertEqual(self.br.pos.get(self.Sh), -2); self.assertEqual(len(self.r.st["positions"]), 1)
        self.assertEqual(len(self.r._wakes), 1)
        self.r.lone_leg_check(ct(11, 1), None)                                        # next loop: never left uncovered
        self.assertEqual(len(self.br.orders), 4)
        self.assertFalse(self.br.pos.get(self.Sh)); self.assertEqual(len(self.r._wakes), 1)

    # ---- KILL exception (CIO, Dec 15): ONLY the lone-short buy-back may go while the kill flag is set
    def _events(self):
        return [json.loads(l)["ev"] for l in Path(self.r.log_path).read_text().splitlines()]

    def test_kill_exception_short_cover_goes_through_logged_and_wakes_cio(self):
        import _reduce_only as RO
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.Sh: -2}
        mid = self.d.quotes([self.Sh], ct(11, 0))[self.Sh]["mid"]
        for m in range(3):
            step(self.r, ct(11, m))
        self.assertEqual(len(self.br.orders), 1, "exactly one order: the short cover")
        b = self.br.orders[0]["body"]
        self.assertEqual((b["symbol"], b["side"], b["type"], b["qty"], b["position_intent"]), (self.Sh, "buy", "limit", "2", "buy_to_close"))
        self.assertAlmostEqual(float(b["limit_price"]), round(mid * 1.10, 2), places=2)      # same mid +10% logic
        self.assertFalse(self.br.pos.get(self.Sh))
        ev = self._events()
        self.assertIn("KILL_EXCEPTION_SHORT_COVER", ev)
        self.assertTrue(any("kill-flag exception" in json.dumps(w, default=str) for w in self.r._wakes), "CIO is woken")

    def test_kill_exception_retries_three_times_under_kill(self):
        import _reduce_only as RO
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.Sh: -2}; self.br.refuse = 2
        step(self.r, ct(11, 0))
        self.assertEqual(len(self.br.orders), 3)
        self.assertFalse(self.br.pos.get(self.Sh))

    def test_kill_exception_quantity_never_exceeds_what_is_held(self):
        import _reduce_only as RO
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.Sh: -1}                                                   # position says 2, broker holds 1 short
        step(self.r, ct(11, 0))
        self.assertEqual([o["body"]["qty"] for o in self.br.orders], ["1"])
        self.assertFalse(self.br.pos.get(self.Sh))
        self._reset()
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.L: 2}                                                     # no short held: nothing to cover, nothing sent
        step(self.r, ct(11, 0))
        self.assertEqual(self.br.orders, [])

    def test_kill_still_blocks_lone_long_exit_spread_exit_and_entry(self):
        import _reduce_only as RO
        RO.set_kill("test", "test", root=self.r.root)
        # lone long: converted to a single-leg position (no order), its exit is held
        self.br.pos = {self.L: 2}
        step(self.r, ct(11, 0))
        self.assertEqual(self.r.st["positions"][0]["plan"]["structure"], "single")
        step(self.r, ct(14, 56))                                                      # hard-flat time: still no order under kill
        self.assertEqual(self.br.orders, [])
        self.assertIn("EXIT_HELD_KILL_FLAG", self._events())
        # a normal spread exit is held too
        self._reset()
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.L: 2, self.Sh: -2}
        step(self.r, ct(14, 56))
        self.assertEqual(self.br.orders, [], "spread exit blocked under kill")
        self.assertEqual(len(self.r.st["positions"]), 1)

    def test_kill_blocks_a_fresh_entry_while_the_short_cover_still_goes(self):
        import _reduce_only as RO

        def armed_iwm():
            self.r.st["armed"].clear()
            c = armed_cand(self.r, sym="IWM", cid="TEST-IWM-LONG", now=ct(11, 0))
            self.r.st["armed"][c["cid"]] = c
            return c
        self.br.pos = {self.Sh: -2}
        armed_iwm()
        for m in range(1, 12):
            step(self.r, ct(11, m))
        entries_free = [o for o in self.br.orders if o["body"].get("order_class") == "mleg"]
        self._reset()
        RO.set_kill("test", "test", root=self.r.root)
        self.br.pos = {self.Sh: -2}
        armed_iwm()
        for m in range(1, 12):
            step(self.r, ct(11, m))
        mlegs = [o for o in self.br.orders if o["body"].get("order_class") == "mleg"]
        self.assertEqual(mlegs, [], "no entry under kill")
        self.assertEqual([o["body"]["position_intent"] for o in self.br.orders], ["buy_to_close"])
        self.assertTrue(entries_free, "control: the same armed entry DOES go when the kill flag is not set")

    def test_kill_exception_cannot_be_used_by_a_sell_or_without_the_flag_path(self):
        import _reduce_only as RO
        RO.set_kill("test", "test", root=self.r.root)
        with self.assertRaises(ValueError):
            RO.guarded_exit(self.br.request, self.L, 1, exit_side="sell", allow_under_kill=True,
                            build_order=lambda q: {"symbol": self.L, "qty": str(int(q)), "side": "sell", "type": "market", "time_in_force": "day"},
                            root=self.r.root)
        self.br.pos = {self.L: 2}
        r = RO.guarded_exit(self.br.request, self.L, 1, exit_side="sell",
                            build_order=lambda q: {"symbol": self.L, "qty": str(int(q)), "side": "sell", "type": "market", "time_in_force": "day"},
                            root=self.r.root)
        self.assertEqual(r["action"], "killed"); self.assertEqual(self.br.orders, [])

    def test_lone_long_sends_no_order_and_becomes_a_single_leg_position(self):
        self.br.pos = {self.L: 2}
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(self.br.orders, [])
        p = self.r.st["positions"][0]
        self.assertEqual(p["plan"]["structure"], "single"); self.assertEqual([l["occ"] for l in p["plan"]["legs"]], [self.L])
        self.assertEqual(p["qty"], 2); self.assertEqual(p["entry_net"], 3.0)          # stop basis = the leg's own entry price
        self.assertEqual(len(self.r._wakes), 1)
        self.r.lone_leg_check(ct(11, 1), None); step(self.r, ct(11, 2))
        self.assertEqual(len(self.r._wakes), 1)

    def test_lone_long_keeps_the_catastrophe_stop(self):
        self.br.pos = {self.L: 2}
        self.r.lone_leg_check(ct(11, 0), None)
        self.d.quote_override[self.L] = 1.0                                           # 1.00 <= 40% of the 3.00 basis
        self.r.manage_exits(ct(11, 5), {}, None)
        self.assertEqual(len(self.br.orders), 1)
        b = self.br.orders[0]["body"]; self.assertEqual((b["symbol"], b["side"]), (self.L, "sell"))
        self.assertEqual(self.r.st["positions"], [])

    def test_lone_long_exits_in_by_1449_and_hard_flat_1455(self):
        for hh, mm, why in ((14, 49, "2:49"), (14, 55, "2:55")):
            self._reset()
            self.br.pos = {self.L: 2}
            self.r.lone_leg_check(ct(11, 0), None)
            self.r.manage_exits(ct(hh, mm), {}, None)
            self.assertEqual(len(self.br.orders), 1, why)
            self.assertEqual(self.br.orders[0]["body"]["side"], "sell")
            self.assertFalse(self.br.pos.get(self.L)); self.assertEqual(self.r.st["positions"], [])
            self.assertIn(why, self.r.st["closed"][-1]["exit_reason"])

    def test_lone_long_before_1449_is_not_flattened_early(self):
        self.br.pos = {self.L: 2}
        self.r.lone_leg_check(ct(11, 0), None)
        self.d.quote_override[self.L] = 3.5                                           # above the basis, below +50%: no exit rule fires
        self.r.manage_exits(ct(14, 40), {}, None)
        self.assertEqual(self.br.orders, [])

    def test_never_reopens_a_missing_leg(self):
        for held, lone in (({self.Sh: -2}, "short"), ({self.L: 2}, "long")):
            self._reset()
            self.br.pos = dict(held)
            for m in range(6):
                self.r.lone_leg_check(ct(11, m), None); self.r.manage_exits(ct(11, m), {}, None)
            missing = self.L if lone == "short" else self.Sh
            self.assertFalse(self.br.pos.get(missing), lone)
            self.assertEqual([o for o in self.br.orders if o["body"].get("symbol") == missing], [], lone)
            if lone == "short":                                                        # the only order is the buy-to-close of the short
                self.assertTrue(all(o["body"]["position_intent"] == "buy_to_close" for o in self.br.orders))

    def test_both_legs_held_is_not_a_lone_leg(self):
        self.br.pos = {self.L: 2, self.Sh: -2}
        self.r.lone_leg_check(ct(11, 0), None)
        self.assertEqual(self.br.orders, []); self.assertEqual(self.r._wakes, [])
        self.assertEqual(self.r.st["positions"][0]["plan"]["structure"], "vertical")


class TestEngineOrderGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self._env = os.environ.pop("HORSEY_ENGINE_TICKET_ORDERS", None)

    def tearDown(self):
        os.environ.pop("HORSEY_ENGINE_TICKET_ORDERS", None)
        if self._env is not None:
            os.environ["HORSEY_ENGINE_TICKET_ORDERS"] = self._env
        self.tmp.cleanup()

    def test_starts_when_engine_orders_are_off_by_default(self):
        self.assertIsNone(D.engine_order_guard(self.root))

    def test_refuses_when_env_flag_is_on(self):
        os.environ["HORSEY_ENGINE_TICKET_ORDERS"] = "1"
        msg = D.engine_order_guard(self.root)
        self.assertIn("Not starting", msg); self.assertIn("only order path", msg)

    def test_refuses_when_switch_file_is_present(self):
        f = self.root / "pod" / "runner_control" / "ENGINE_TICKET_ORDERS_ON"
        f.parent.mkdir(parents=True); f.write_text("on")
        self.assertIn("Not starting", D.engine_order_guard(self.root))

    def test_wrapper_and_run_refuse_before_starting_anything(self):
        import run_daily_paper as W
        os.environ["HORSEY_ENGINE_TICKET_ORDERS"] = "1"
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = W.main(["--background"])
        self.assertEqual(rc, 3); self.assertIn("Not starting", buf.getvalue())


class TestFailClosed(unittest.TestCase):
    """Data fails CLOSED (CIO, Dec 15): a missing, stale or look-ahead-refused required input blocks arming with a plain
    reason; it is never scored neutral. By design NOT required: breadth, NYSE TICK, cumulative delta (not composite inputs)."""

    def _eval(self, data=None, reg=None, at=ct(10, 0), sym="SPY", mutate=None):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        r, br, d = make_runner(tmp.name, data=data)
        r.start(ct(8, 30))
        r.now = at
        for s in D.SYMBOLS:
            r.ctx[s] = r._context(s, at, full=True)
        if mutate:
            mutate(r)
        base = {"cid": "FC-1", "source": "strategy", "strategy": "opening_range_break", "label": "t", "symbol": sym,
                "direction": "long", "right": "C", "dte": 1, "structure": "vertical",
                "trigger": {"op": ">", "level": 702.0 if sym == "SPY" else 262.0, "kind": "close"},
                "invalidate": {"op": "<", "level": 690.0 if sym == "SPY" else 250.0}, "target": None}
        reg = reg if reg is not None else {"gamma": {"sign": "negative", "date": "2026-12-15"}, "vol_term": RI.vol_term(20, 21)}
        return r.evaluate(base, reg, at), r

    def test_control_everything_present_arms_and_breadth_does_not_block(self):
        res, r = self._eval()
        self.assertTrue(res["ok"], res["reasons"])
        comp = r.ctx["SPY"]["comp"]
        self.assertEqual(comp["required_unavailable"], [])
        for k in ("breadth_proxy", "nyse_tick", "cum_delta"):                        # unavailable by design, listed, non-blocking
            self.assertTrue(any(u.startswith(k) for u in comp["unavailable"]), k)

    def test_rvol_unavailable_is_a_refusal_not_neutral(self):
        res, r = self._eval(data=FakeData(rvol_ok=False))
        self.assertFalse(res["ok"])
        self.assertTrue(any("relative volume is unavailable" in x for x in res["reasons"]), res["reasons"])
        self.assertEqual(r.ctx["SPY"]["comp"]["required_unavailable"], ["rvol_x_trend"])
        res, _ = self._eval(data=FakeData(rvol_ok=False), sym="IWM")
        self.assertFalse(res["ok"])

    def test_composite_missing_is_a_refusal(self):
        res, _ = self._eval(data=FakeData(iwm_ok=False), sym="IWM")
        self.assertFalse(res["ok"])
        self.assertTrue(any("IWM price bars are unavailable" in x for x in res["reasons"]))
        self.assertTrue(any("IWM composite unavailable" in x for x in res["reasons"]))

    def test_under_thirty_minutes_of_bars_is_a_refusal(self):
        res, _ = self._eval(at=ct(8, 58))
        self.assertFalse(res["ok"])
        self.assertTrue(any("composite" in x or "30 minutes" in x for x in res["reasons"]), res["reasons"])

    def test_stale_bars_are_a_refusal(self):
        def stale(r):
            r.now = ct(10, 40)
        res, _ = self._eval(at=ct(10, 0), mutate=None)
        self.assertTrue(res["ok"])
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        r, br, d = make_runner(tmp.name)
        r.start(ct(8, 30)); r.now = ct(10, 0)
        r.ctx["SPY"] = r._context("SPY", ct(10, 0), full=True)
        out = r._input_refusals("SPY", r.ctx["SPY"], r.ctx["SPY"]["comp"], {"gamma": {"date": "2026-12-15"}, "vol_term": {"x": 1}}, ct(10, 40))
        self.assertTrue(any("price data is stale" in x for x in out), out)

    def test_gex_missing_or_stale_is_a_refusal(self):
        res, _ = self._eval(reg={"gamma": None, "vol_term": RI.vol_term(20, 21)})
        self.assertTrue(any("SqueezeMetrics prior-day gamma is unavailable" in x for x in res["reasons"]), res["reasons"])
        res, _ = self._eval(reg={"gamma": {"sign": "negative", "date": "2026-12-11"}, "vol_term": RI.vol_term(20, 21)})
        self.assertTrue(any("SqueezeMetrics gamma is stale" in x for x in res["reasons"]), res["reasons"])
        self.assertFalse(res["ok"])

    def test_vix_term_structure_missing_is_a_refusal(self):
        res, _ = self._eval(reg={"gamma": {"sign": "negative", "date": "2026-12-15"}, "vol_term": None})
        self.assertFalse(res["ok"]); self.assertTrue(any("VIX / VIX3M is unavailable" in x for x in res["reasons"]))

    def test_expected_move_missing_is_a_refusal(self):
        def no_em(r):
            r.ctx["SPY"]["em"] = None
        res, _ = self._eval(mutate=no_em)
        self.assertFalse(res["ok"]); self.assertTrue(any("expected move is unavailable" in x for x in res["reasons"]), res["reasons"])

    def test_option_quotes_missing_is_a_refusal(self):
        res, _ = self._eval(data=FakeData(quotes_ok=False))
        self.assertFalse(res["ok"])
        self.assertTrue(res["reasons"])

    def test_look_ahead_curve_is_refused_by_the_curve_builder(self):
        bars = []
        for k in range(25):                                            # 25 full sessions before DAY + the session itself
            day = DAY - timedelta(days=30 - k)
            if day.weekday() >= 5:
                continue
            for j in range(78):
                t0 = datetime(day.year, day.month, day.day, 8, 30, tzinfo=CT) + timedelta(minutes=5 * j)
                bars.append({"t": t0.astimezone(timezone.utc).isoformat(), "o": 1, "h": 1, "l": 1, "c": 1, "v": 100, "tf": 5})
        for j in range(78):                                            # the session itself (must never be used)
            t0 = datetime(DAY.year, DAY.month, DAY.day, 8, 30, tzinfo=CT) + timedelta(minutes=5 * j)
            bars.append({"t": t0.astimezone(timezone.utc).isoformat(), "o": 1, "h": 1, "l": 1, "c": 1, "v": 99999, "tf": 5})
        cur = C.slot_curves_from_bars(bars, DAY)
        self.assertEqual(cur[0]["avg_volume"], 100.0)                  # the 99999 bars were excluded
        self.assertEqual(cur[-1]["avg_cum_volume"], 7800.0)
        self.assertLessEqual(cur[0]["sessions"], 20)
        self.assertIsNone(C.slot_curves_from_bars([b for b in bars if C.bar_start(b).astimezone(CT).date() > DAY - timedelta(days=7)], DAY),
                          "too few prior sessions: unavailable, never guessed")
        self.assertIsNone(C.slot_curves_from_bars([], DAY))

    def test_replay_and_live_never_read_a_curve_file_that_includes_the_session(self):
        for f in ("daily_paper_replay.py", "daily_paper_runner.py"):
            src = (HERE / f).read_text()
            self.assertNotIn("engine_feed.json", src.split("def slot_curves")[1].split("def ")[0] if "def slot_curves" in src else "")

    def test_replay_iwm_without_walls_is_refused_and_spy_uses_dated_snapshot_walls(self):
        rd = DR.ReplayData.__new__(DR.ReplayData)
        rd._walls = {"SPY": [(ct(8, 5, day=date(2026, 12, 11)), {"call_wall": 710.0, "put_wall": 700.0})], "IWM": []}
        self.assertIsNone(rd.walls("SPY", ct(8, 0, day=date(2026, 12, 11))), "no walls before the first snapshot existed")
        self.assertEqual(rd.walls("SPY", ct(9, 40, day=date(2026, 12, 11)))["call_wall"], 710.0)
        self.assertIsNone(rd.walls("IWM", ct(9, 40, day=date(2026, 12, 11))))



class TestWallsLogOnlyAndTakeProfit(unittest.TestCase):
    """CIO firewall policy (Dec 15): walls are LOG-ONLY. Never a required input, an entry reason / filter, or an exit target.
    Spread exits: 70% of max value or 0.5 x expected move in our favor (whichever first; a tighter ticket target wins), then
    the structure stop, the 75-minute no-progress exit, the time stops. Wall distance is logged at entry and exit."""

    def _pos(self, r, entry_px=700.0, em=8.0, target=None, direction="long", filled=ct(10, 0), entry_net=2.0, width_legs=(705, 710)):
        plan = FB.build_vertical("SPY", S.next_trading_day(DAY), "C" if direction == "long" else "P", *width_legs)
        tp, src = r.take_profit_level(direction, entry_px, em, target)
        return {"cid": "W-1", "strategy": "x", "label": "x", "symbol": "SPY", "direction": direction, "plan": plan, "qty": 1,
                "entry_net": entry_net, "worst_case": entry_net * 100, "filled_ct": filled.isoformat(), "filled_ts": filled.timestamp(),
                "invalidate": {"op": "<", "level": 690.0} if direction == "long" else {"op": ">", "level": 710.0}, "target": target,
                "tp_underlying": tp, "tp_source": src, "dte0": False, "be_armed": False,
                "mae_mfe": {"entry": entry_net, "low": entry_net, "high": entry_net}, "exit_attempts": 0}

    def _runner(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        r, br, d = make_runner(tmp.name)
        r.start(ct(8, 30))
        return r

    # ---- walls are not an input, a filter or a target
    def test_missing_or_partial_walls_never_block(self):
        for walls in ({}, {"SPY": {"call_wall": 780.0, "put_wall": None}}, {"SPY": None, "IWM": None}):
            tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
            r, br, d = make_runner(tmp.name, data=FakeData(walls=walls))
            r.start(ct(8, 30)); r.now = ct(10, 0)
            for s in D.SYMBOLS:
                r.ctx[s] = r._context(s, ct(10, 0), full=True)
            cand = {"cid": "WL-1", "source": "strategy", "strategy": "opening_range_break", "label": "t", "symbol": "SPY", "direction": "long",
                    "right": "C", "dte": 1, "structure": "vertical", "trigger": {"op": ">", "level": 702.0, "kind": "close"},
                    "invalidate": {"op": "<", "level": 690.0}, "target": None}
            res = r.evaluate(cand, {"gamma": {"sign": "positive", "date": "2026-12-15"}, "vol_term": RI.vol_term(20, 21)}, ct(10, 0))
            self.assertTrue(res["ok"], res["reasons"])
            self.assertFalse(any("wall" in x.lower() for x in res["reasons"] + res["flags"]))

    def test_wall_levels_are_not_in_the_required_input_text_or_the_overlay(self):
        src = (HERE / "daily_paper_runner.py").read_text()
        body = src.split("def _input_refusals")[1].split("def _plan")[0]
        self.assertNotIn('"walls"', body); self.assertNotIn("call_wall", body)
        self.assertNotIn("between the walls", src)

    def test_strategy_targets_ignore_walls(self):
        self.assertEqual(S._target(700.0, "long", 4.0, {"call_wall": 702.0, "zero_gamma": 701.0}), 704.0)
        self.assertEqual(S._target(700.0, "short", 4.0, {"put_wall": 698.0}), 696.0)

    def _replay(self, walls):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        d = FakeData(path=lambda i: 700.0 + (0.0 if i < 30 else 0.05 * (i - 30)), walls=walls)
        rep = DR.run_replay(DAY, Path(tmp.name) / "replay", Path(tmp.name), data=d)
        rows = [json.loads(l) for l in (Path(tmp.name) / "replay" / "trades.jsonl").read_text().splitlines()] if (Path(tmp.name) / "replay" / "trades.jsonl").exists() else []
        trades = [{k: t.get(k) for k in ("cid", "entry_ct", "entry_net", "exit_ct", "exit_net", "exit_reason", "pnl")} for t in rep["trades"]]
        return trades, rows

    def test_wall_changes_do_not_change_entries_or_exits(self):
        base, _ = self._replay({})                                                             # no walls at all
        self.assertGreaterEqual(len(base), 1)
        for walls in ({"SPY": {"call_wall": 701.0, "put_wall": 699.0}, "IWM": {"call_wall": 266.0, "put_wall": 264.0}},   # walls right at price
                      {"SPY": {"call_wall": 900.0, "put_wall": 500.0}, "IWM": {"call_wall": 400.0, "put_wall": 100.0}},   # far away
                      {"SPY": {"call_wall": 703.0, "put_wall": 640.0, "zero_gamma": 702.0}}):                             # a target-sized wall
            t, _ = self._replay(walls)
            self.assertEqual(t, base, walls)

    def test_wall_distance_tags_logged_at_entry_and_exit(self):
        trades, rows = self._replay({"SPY": {"call_wall": 710.0, "put_wall": 690.0}, "IWM": {"call_wall": 300.0, "put_wall": 230.0}})
        self.assertGreaterEqual(len(rows), 1)
        for row in rows:
            for k in ("wall_tags_entry", "wall_tags_exit"):
                tag = row[k]
                for f in ("call_wall", "put_wall", "call_dist_pts", "put_dist_pts", "call_dist_em", "put_dist_em"):
                    self.assertIn(f, tag)
            e = row["wall_tags_entry"]
            if row["symbol"] == "SPY":
                self.assertAlmostEqual(e["call_dist_pts"], round(710.0 - e["price"], 2), places=2)
                self.assertAlmostEqual(e["put_dist_pts"], round(e["price"] - 690.0, 2), places=2)
                self.assertAlmostEqual(e["call_dist_em"], round(e["call_dist_pts"] / e["em"], 3), places=3)

    def test_missing_walls_are_logged_as_none_and_the_trade_still_happens(self):
        trades, rows = self._replay({})
        self.assertGreaterEqual(len(rows), 1)
        self.assertIsNone(rows[0]["wall_tags_entry"]["call_dist_pts"]); self.assertIsNone(rows[0]["wall_tags_exit"]["put_dist_em"])

    # ---- take profit
    def test_take_profit_level_is_half_an_expected_move_and_a_tighter_ticket_target_wins(self):
        r = self._runner()
        self.assertEqual(r.take_profit_level("long", 700.0, 8.0, None), (704.0, "0.5 expected move in our favor"))
        self.assertEqual(r.take_profit_level("short", 700.0, 8.0, None)[0], 696.0)
        self.assertEqual(r.take_profit_level("long", 700.0, 8.0, 702.0)[0], 702.0)            # tighter ticket target wins
        self.assertEqual(r.take_profit_level("long", 700.0, 8.0, 710.0)[0], 704.0)            # looser ticket target does not
        self.assertEqual(r.take_profit_level("long", 700.0, 8.0, 695.0)[0], 704.0)            # a target behind entry is ignored
        self.assertEqual(r.take_profit_level("short", 700.0, 8.0, 698.0)[0], 698.0)
        self.assertEqual(r.take_profit_level("short", 700.0, 8.0, 690.0)[0], 696.0)

    def test_seventy_percent_of_max_value_target(self):
        r = self._runner()
        p = self._pos(r)                                   # width 5 -> 3.50
        self.assertIsNone(r.exit_reason(p, 3.49, [], ct(10, 20)))
        why = r.exit_reason(p, 3.50, [], ct(10, 20))
        self.assertIn("70% of its 5 maximum", why)
        self.assertIn("take profit", why)

    def test_half_expected_move_target_on_a_five_minute_close(self):
        r = self._runner()
        p = self._pos(r)                                   # entry 700, EM 8 -> 704
        self.assertIsNone(r.exit_reason(p, 3.0, [bar_at(10, 5, 703.9)], ct(10, 15)))
        why = r.exit_reason(p, 3.0, [bar_at(10, 10, 704.0)], ct(10, 15))
        self.assertIn("take profit", why); self.assertIn("0.5 expected move", why)
        pt = self._pos(r, target=702.0)
        self.assertIn("ticket's own target", r.exit_reason(pt, 3.0, [bar_at(10, 10, 702.1)], ct(10, 15)))
        ps = self._pos(r, direction="short", width_legs=(695, 690), entry_net=2.0)
        self.assertIn("take profit", r.exit_reason(ps, 3.0, [bar_at(10, 10, 695.9)], ct(10, 15)))

    def test_whichever_comes_first(self):
        r = self._runner()
        p = self._pos(r)
        self.assertIn("0.5 expected move", r.exit_reason(p, 3.2, [bar_at(10, 10, 704.5)], ct(10, 15)))   # EM first, value only 64%
        self.assertIn("70%", r.exit_reason(self._pos(r), 3.6, [bar_at(10, 10, 702.0)], ct(10, 15)))        # value first, underlying only +2
        # nothing reaches either target: the ticket / strategy level far away does not matter
        far = self._pos(r, target=730.0)
        self.assertIsNone(r.exit_reason(far, 3.0, [bar_at(10, 10, 703.0)], ct(10, 15)))

    def test_exit_order_take_profit_structure_no_progress_time(self):
        r = self._runner()
        late = ct(11, 30)                                  # 90 minutes after the fill
        p = self._pos(r)
        self.assertIn("take profit", r.exit_reason(p, 3.6, [bar_at(11, 20, 689.0)], late))      # TP before everything else
        p = self._pos(r)
        self.assertIn("structure stop", r.exit_reason(p, 1.9, [bar_at(11, 20, 689.0)], late))   # structure stop before no-progress
        p = self._pos(r)
        self.assertIn("no progress in 75 minutes", r.exit_reason(p, 1.9, [], late))
        p = self._pos(r, filled=ct(13, 55))
        self.assertIn("exits in by 2:49", r.exit_reason(p, 2.3, [], ct(14, 49)))
        self.assertIn("hard flat", r.exit_reason(p, 2.3, [], ct(14, 55)))
        p0 = self._pos(r, filled=ct(13, 55)); p0["dte0"] = True
        self.assertIn("flat by 2:45", r.exit_reason(p0, 2.3, [], ct(14, 45)))

    # ---- RVOL is a ratio, never absolute IEX volume
    def test_rvol_is_a_ratio_only(self):
        d = FakeData()
        cur = d.slot_curves("SPY")
        b1 = d.bars("SPY", "1Min", ct(11, 0))
        base = C.rvol_from_curve(b1, cur)
        self.assertAlmostEqual(base, 1.0, places=3)
        k = 1000.0                                                   # IEX is a slice of total volume: scale both sides together
        b1k = [dict(b, v=b["v"] * k) for b in b1]
        curk = [dict(c, avg_cum_volume=c["avg_cum_volume"] * k, avg_volume=c["avg_volume"] * k) for c in cur]
        self.assertAlmostEqual(C.rvol_from_curve(b1k, curk), base, places=6)
        self.assertAlmostEqual(C.rvol_from_curve(b1k, cur), base * k, places=3)          # only the ratio matters, not the level
        em = C.em_from_iv(700, 20)
        a = C.compute("SPY", b1, em, rvol_cum=base); b = C.compute("SPY", b1k, em, rvol_cum=C.rvol_from_curve(b1k, curk))
        self.assertEqual(a["composite"], b["composite"])             # no absolute-volume input anywhere in the composite
        self.assertEqual(a["grade"], b["grade"])

    def test_no_absolute_volume_threshold_in_the_runner_or_strategies(self):
        for f in ("daily_paper_runner.py", "_strategies.py"):
            src = (HERE / f).read_text()
            self.assertNotRegex(src, r'\["v"\]|get\("v"\)|avg_volume|avg_cum_volume|min_volume|MIN_VOLUME', f)
        cur = C.slot_curves_from_bars([], DAY)
        self.assertIsNone(cur)



class TestTimeZonePinned(unittest.TestCase):
    """The box clock may read UTC. Every time gate must use America/Chicago EXPLICITLY (DST-aware), never the box zone."""

    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"; time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_every_module_uses_america_chicago(self):
        import _entry_gates as EG, _verticals as VV, _reduce_only as ROm, _order_gate as OGm
        for mod in (C, D, DR, EG, VV, ROm, OGm):
            tz = getattr(mod, "CT")
            self.assertEqual(getattr(tz, "key", None), "America/Chicago", mod.__name__)
            self.assertEqual(datetime(2026, 7, 15, 12, tzinfo=tz).utcoffset(), timedelta(hours=-5), mod.__name__)    # DST-aware
            self.assertEqual(datetime(2026, 12, 15, 12, tzinfo=tz).utcoffset(), timedelta(hours=-6), mod.__name__)

    def test_time_gates_read_utc_instants_as_chicago_winter_and_summer(self):
        G = D._G
        utc = timezone.utc
        for y, m, d, off in ((2026, 12, 15, 6), (2026, 7, 15, 5)):
            ok = G.time_gate(datetime(y, m, d, 14 + off, 29, tzinfo=utc), False)       # 14:29 CT
            late = G.time_gate(datetime(y, m, d, 14 + off, 31, tzinfo=utc), False)     # 14:31 CT: no new risk
            self.assertTrue(ok["ok"], (m, ok)); self.assertFalse(late["ok"], (m, late))
            self.assertEqual(D.hm(datetime(y, m, d, 14 + off, 49, tzinfo=utc).astimezone(D.CT)), (14, 49))

    def test_no_naive_local_clock_in_the_runner_modules(self):
        for f in ("daily_paper_runner.py", "daily_paper_replay.py", "_composite.py", "_order_gate.py", "run_daily_paper.py", "_strategies.py"):
            src = (HERE / f).read_text()
            self.assertNotRegex(src, r"datetime\.now\(\)|date\.today\(\)|time\.localtime|datetime\.utcnow", f)


class TestWrapper(unittest.TestCase):
    def test_wrapper_command_and_status(self):
        import run_daily_paper as W
        self.assertEqual(W.command()[-2:], [str(Path(D.__file__).resolve().parent / "daily_paper_runner.py"), "run"])
        self.assertEqual(W.command(no_tickets=True)[-1], "--no-tickets")
        with tempfile.TemporaryDirectory() as td:
            st = W.status(root=Path(td), now=ct(9, 0))
            self.assertEqual(set(st), {"session", "runner_running", "kill_flag_set", "run_folder_exists"})
            self.assertFalse(st["run_folder_exists"])
        lk = tempfile.NamedTemporaryFile(delete=False); lk.close()
        self.assertFalse(W.lock_held(lk.name))
        import fcntl
        with open(lk.name, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(W.lock_held(lk.name))
        os.unlink(lk.name)

class TestSitOutRecord(unittest.TestCase):
    """Sit-out score: the tag is recorded on the fill and the trade row, from the composite the runner already holds.
    It never changes whether an entry happens."""

    def _enter(self, tmp, data=None, level=0.0):
        r, br, d = make_runner(tmp, data=data)
        r.start(ct(8, 30)); step(r, ct(10, 0))
        armed_cand(r, now=ct(10, 0), level=level)
        for m in range(1, 12):
            step(r, ct(10, m))
        return r, br

    def test_a_grade_fill_records_composite_margin_and_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self._enter(tmp)
            p = r.st["positions"][0]
            self.assertEqual(p["entry_tag"], "a_grade")
            self.assertGreaterEqual(p["entry_composite"], C.LEAN_CUT)
            self.assertTrue(p["entry_trend_confirmed"]); self.assertGreaterEqual(p["entry_gate_margin"], 0)
            self.assertAlmostEqual(p["entry_gate_margin"], round(p["entry_composite"] - C.LEAN_CUT, 4), places=4)
            self.assertEqual(p["entry_number"], 1)
            fills = [json.loads(x) for x in (Path(r.run_dir) / "fills.jsonl").read_text().splitlines()]
            e = [f for f in fills if f.get("event") == "entry"][0]
            self.assertEqual((e["entry_tag"], e["entry_composite"]), ("a_grade", p["entry_composite"]))
            log = [x for x in read_log(r) if x.get("ev") == "ENTRY_FILLED"][0]
            self.assertEqual(log["entry_tag"], "a_grade")

    def test_flat_market_fill_is_a_quota_trade_and_still_enters(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self._enter(tmp, data=FakeData(path=lambda i: 700.0))
            p = r.st["positions"][0]
            self.assertEqual(p["entry_tag"], "quota")
            self.assertLess(abs(p["entry_composite"]), C.LEAN_CUT); self.assertLess(p["entry_gate_margin"], 0)

    def test_trade_row_and_daily_card_carry_the_tag_and_sit_out_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br = self._enter(tmp, data=FakeData(path=lambda i: 700.0))
            pos = r.st["positions"][0]
            r._book_exit(pos, round(pos["entry_net"] - 0.2, 4), "test", ct(11, 0))
            row = json.loads(Path(r.track_path).read_text().splitlines()[-1])
            self.assertEqual((row["entry_tag"], row["entry_number"]), ("quota", 1))
            self.assertEqual(row["entry_composite"], pos["entry_composite"]); self.assertEqual(row["entry_gate_margin"], pos["entry_gate_margin"])
            card = r.finish(ct(15, 0))
            so = card["sitout_today"]
            self.assertEqual((so["trades"], so["flat"], so["vs_flat"], so["pnl"]), (1, 0.0, card["pnl"], card["pnl"]))
            self.assertLess(card["pnl"], 0); self.assertEqual(so["result"], "behind"); self.assertEqual(so["target"], "under")
            self.assertEqual((so["quota"]["trades"], so["a_grade"]["trades"]), (1, 0))
            self.assertEqual(card["week"]["sitout"]["totals"]["trades"], 1)            # the weekly card carries the same score

    def test_no_gate_reads_the_tag(self):
        src = Path(D.__file__).read_text()
        self.assertNotIn("entry_tag", src[src.index("def _price_gates"):src.index("def _input_refusals")])

class TestQuoteAgeFailsClosed(unittest.TestCase):
    """CIO tightening (Dec 15): an option quote older than 60 s at arming blocks arming (logged); fresh quotes arm as before."""

    def _score(self, tmp, age, symbol="SPY"):
        d = FakeData(); d.quote_age = age
        r, br, _ = make_runner(tmp, data=d)
        r.start(ct(8, 30)); step(r, ct(10, 0))
        cand = {"cid": "Q-1", "source": "strategy", "strategy": "opening_range_break", "label": "t", "symbol": symbol,
                "direction": "long", "right": "C", "dte": 1, "structure": "vertical", "fade": False,
                "trigger": {"op": ">", "level": 1.0, "kind": "close"}, "invalidate": {"op": "<", "level": 600.0}, "target": None,
                "composite": 1.0, "trend_confirmed": True}
        regime = r._regime(ct(10, 0))
        return r, r.evaluate(cand, regime, ct(10, 0))

    def test_quote_epoch_parses_alpaca_timestamps(self):
        self.assertEqual(D.quote_epoch("2026-12-16T15:30:00.123456789Z"), datetime(2026, 12, 16, 15, 30, 0, 123456, tzinfo=timezone.utc).timestamp())
        self.assertEqual(D.quote_epoch(1234.5), 1234.5)
        for bad in (None, "", "garbage", True):
            self.assertIsNone(D.quote_epoch(bad))

    def test_age_rule_boundaries(self):
        now = ct(10, 0)
        for age, blocked in ((0, False), (59, False), (60, False), (61, True), (300, True), (-30, False), (-90, True)):
            why = D.quote_age_refusal("X", {"ts": now.timestamp() - age}, now)
            self.assertEqual(why is not None, blocked, age)
        self.assertIn("no timestamp", D.quote_age_refusal("X", {"mid": 1.0}, now))      # no timestamp fails closed too
        self.assertIn("no timestamp", D.quote_age_refusal("X", None, now))

    def test_stale_quote_blocks_arming_and_is_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, res = self._score(tmp, 61)
            self.assertFalse(res["ok"])
            self.assertTrue(any("seconds old" in x and "not armed" in x for x in res["reasons"]), res["reasons"])
            ev = [x for x in read_log(r) if x.get("ev") == "ARMING_BLOCKED_STALE_QUOTE" and x.get("cid") == "Q-1"]
            self.assertEqual(len(ev), 1); self.assertEqual(ev[0]["limit_sec"], 60)

    def test_fresh_quote_still_arms(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, res = self._score(tmp, 5)
            self.assertFalse([x for x in read_log(r) if x.get("ev") == "ARMING_BLOCKED_STALE_QUOTE"])
            self.assertFalse(any("option quote is" in x for x in res["reasons"]), res["reasons"])
            self.assertTrue(r.st["armed"] or r.st["positions"], "fresh quotes: the 10:00 scoring still arms the rule-based setup")

    def test_stale_quote_never_arms_through_a_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = FakeData(); d.quote_age = 120
            r, br, _ = make_runner(tmp, data=d)
            r.start(ct(8, 30))
            for m in range(0, 70, 5):
                step(r, ct(9, 0) + timedelta(minutes=m))
            self.assertEqual(r.st["armed"], {}); self.assertEqual(br.orders, [])


class TestNoProgressExitLogged(unittest.TestCase):
    def test_75_minute_exit_logs_minutes_since_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, br, d = make_runner(tmp)
            r.start(ct(8, 30))
            p = {"dte0": False, "entry_net": 2.0, "filled_ts": ct(10, 0).timestamp(), "direction": "long", "cid": "NP-1",
                 "mae_mfe": {"low": 2, "high": 2}}
            self.assertIsNone(r.exit_reason(dict(p), 1.9, [], ct(11, 14)))
            self.assertIn("no progress", r.exit_reason(dict(p), 1.9, [], ct(11, 16)))
            ev = [x for x in read_log(r) if x.get("ev") == "NO_PROGRESS_EXIT"]
            self.assertEqual(len(ev), 1); self.assertEqual((ev[0]["cid"], ev[0]["minutes_since_entry"], ev[0]["limit_min"]), ("NP-1", 76.0, 75))


class TestHeaderAndControlWording(unittest.TestCase):
    def test_walls_are_not_listed_as_an_event_and_kill_does_not_say_exit(self):
        hdr = D.__doc__
        self.assertNotIn("a wall / expected-move boundary touched", hdr)
        self.assertIn("walls are log-only", hdr)
        rc = (HERE / "runner_control.py").read_text()
        self.assertNotIn("and exits.", rc); self.assertNotIn("log RUNNER_KILLED and exit.", rc)
        self.assertIn("keep running", rc)


class TestExitPnlCreditSignedFill(unittest.TestCase):
    """Regression (Dec 16 2026): Alpaca books a debit-vertical close (net credit received) as a NEGATIVE
    filled_avg_price. P&L must be (credit received - entry debit) x qty x 100, not (negative credit - debit)."""

    def _pos(self, sym, cid, entry, qty, structure="vertical"):
        legs = ([{"occ": f"{sym}261217C00258000", "strike": 258.0, "side": "buy"},
                 {"occ": f"{sym}261217C00260000", "strike": 260.0, "side": "sell"}] if structure == "vertical"
                else [{"occ": f"{sym}261217C00258000", "strike": 258.0, "side": "buy"}])
        return {"cid": cid, "strategy": "opening_range_break", "label": "Opening-range break with trend", "symbol": sym,
                "direction": "long", "plan": {"structure": structure, "underlying": sym, "expiry": "2026-12-17",
                                               "right": "C", "width": 2.0, "legs": legs},
                "qty": qty, "entry_net": entry, "worst_case": entry * qty * 100, "filled_ct": ct(11, 10).isoformat(),
                "filled_ts": ct(11, 10).timestamp(), "mae_mfe": {"entry": entry, "low": entry, "high": entry}, "flags": []}

    def _book(self, r, pos, exit_net, reason="take profit"):
        r.st["positions"].append(pos)
        r.now = ct(13, 7)
        r._book_exit(pos, exit_net, reason, ct(13, 7))
        closed = [c for c in r.st["closed"] if c["cid"] == pos["cid"]][-1]
        log = [json.loads(l) for l in Path(r.log_path).read_text().splitlines() if l.strip()] if Path(r.log_path).exists() else []
        ev = [e for e in log if e.get("ev") == "EXIT_FILLED" and e.get("cid") == pos["cid"]][-1]
        rows = [json.loads(l) for l in Path(r.track_path).read_text().splitlines() if l.strip()]
        tr = [t for t in rows if t.get("ticket_id") == pos["cid"]][-1]
        return closed, ev, tr

    def test_iwm_credit_signed_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            closed, ev, tr = self._book(r, self._pos("IWM", "IWM-1216", 0.76, 4), -0.95)
            self.assertEqual(closed["pnl"], 76.0)          # (0.95 - 0.76) x 4 x 100
            self.assertEqual(ev["pnl"], 76.0)
            self.assertEqual(tr["realized_pnl_dollars"], 76.0)
            self.assertEqual(tr["outcome"], "win")
            self.assertEqual(closed["exit_net"], -0.95)    # the broker's signed fill is kept as recorded

    def test_spy_credit_signed_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            closed, ev, tr = self._book(r, self._pos("SPY", "SPY-1216", 2.18, 2), -3.01)
            self.assertEqual(closed["pnl"], 166.0)         # (3.01 - 2.18) x 2 x 100
            self.assertEqual(ev["pnl"], 166.0)
            self.assertEqual(tr["realized_pnl_dollars"], 166.0)
            self.assertEqual(tr["outcome"], "win")

    def test_credit_signed_losing_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            closed, ev, tr = self._book(r, self._pos("SPY", "SPY-LOSS", 2.00, 1), -0.80, "catastrophe stop")
            self.assertEqual(closed["pnl"], -120.0)        # (0.80 - 2.00) x 1 x 100
            self.assertEqual(tr["outcome"], "loss")

    def test_debit_signed_control_unchanged(self):
        """Positive exit value (replay fake broker / spread mark convention) keeps the old arithmetic."""
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            closed, ev, tr = self._book(r, self._pos("SPY", "SPY-CTRL", 2.32, 2), 2.97)
            self.assertEqual(closed["pnl"], 130.0)
            closed, ev, tr = self._book(r, self._pos("IWM", "IWM-CTRL", 0.91, 3), 0.88)
            self.assertEqual(closed["pnl"], -9.0)
            self.assertEqual(tr["outcome"], "loss")

    def test_single_leg_and_lone_short_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            closed, _, _ = self._book(r, self._pos("SPY", "SPY-SINGLE", 2.23, 1, structure="single"), 1.71)
            self.assertEqual(closed["pnl"], -52.0)
            # lone-short buy-back books an approximate spread value that may be negative: a loss, not a credit
            closed, _, _ = self._book(r, self._pos("IWM", "IWM-LONE", 0.76, 4), -0.10,
                                      "lone short leg bought back (the long leg had already closed outside the runner; P&L approximate)")
            self.assertEqual(closed["pnl"], -344.0)

    def test_day_total_dec16(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, _, _ = make_runner(tmp)
            self._book(r, self._pos("IWM", "IWM-1216", 0.76, 4), -0.95)
            self._book(r, self._pos("SPY", "SPY-1216", 2.18, 2), -3.01)
            card = r.finish(ct(15, 0))
            self.assertEqual(card["pnl"], 242.0)
            self.assertEqual(card["wins"], 2)
            self.assertEqual(card["sitout_today"]["result"], "ahead")


if __name__ == "__main__":
    unittest.main()
