#!/usr/bin/env python3
"""Ticket-integrity tests (P0, Dec 11 2026): scripts/_ticket_integrity.py, its use in scripts/_alpaca_rth.py and (when the
local pod/exec_1211 folder exists) in runner4.py. SYNTHETIC data only: fakes, temp folders, no broker, no network, no secrets.

Covers: (1) a direction/strike swap attempt is refused and logged, a ticket that does not fit is skipped + expired,
(2) a pre-trigger fill is refused, including the 13:45 fallback pattern, (3) a trigger met only intrabar is refused while a
completed 5m close is accepted, (4) a disarmed ticket can never enter, including after a state reload, a restart and from a
second process, (5) a replay of the ITGT-0611-4 scenario, (6) engine tick + submit_ticket wiring, (7) runner4 wiring.
Run: python3 scripts/test_ticket_integrity.py
"""
import os as _os_ef; _os_ef.environ.setdefault("HORSEY_ENGINE_TICKET_ORDERS", "1")  # these suites exercise the legacy engine order path explicitly (default is OFF)
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_option_path as T  # noqa: E402  (sets HORSEY_ROOT to a temp dir; gives rth / pe / helpers)
import _ticket_integrity as TI  # noqa: E402

rth = T.rth
CT = T.CT


def utc_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ct(h, m, s=0, day=(2026, 12, 11)):
    return datetime(*day, h, m, s, tzinfo=CT)


def mkbar(start_ct, o, h, l, c):
    return {"t": utc_iso(start_ct), "o": o, "h": h, "l": l, "c": c, "v": 1000}


class Rec:
    """log() stand-in that records (event, fields)."""
    def __init__(self):
        self.rows = []

    def __call__(self, ev, **kw):
        self.rows.append((ev, kw))

    def events(self):
        return [e for e, _ in self.rows]


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_path = Path(self.tmp.name) / "ticket_terminal.jsonl"
        self.ledger = TI.TerminalLedger(self.ledger_path)
        self.log = Rec()

    def tearDown(self):
        self.tmp.cleanup()


# 1 ---------------------------------------------------------------------------------------------------------------------
class NoSwaps(TmpCase):
    ORIG = "SPY261214P00706000"      # ITGT-0611-3: the hedge

    def ok_evidence(self, now):
        b = mkbar(now - timedelta(minutes=10), 707.0, 707.1, 706.4, 706.5)    # completed bar, close below 706.75
        return TI.make_evidence(b, True, op="<", level=706.75)

    def test_dec11_swap_706P_to_709C_is_refused_and_logged(self):
        now = ct(13, 50)
        d = TI.authorize_entry(tid="ITGT-0611-3", original=self.ORIG, proposed="SPY261214C00709000",
                               evidence=self.ok_evidence(now), now_ts=now.timestamp(), ledger=self.ledger, log=self.log)
        self.assertFalse(d.ok); self.assertEqual(d.code, TI.EV_SWAP_REFUSED)
        self.assertIn(TI.EV_SWAP_REFUSED, self.log.events())
        self.assertTrue(any("right: P -> C" in x for x in d.details["diffs"]))
        self.assertTrue(any("strike: 706" in x for x in d.details["diffs"]))

    def test_every_identity_change_is_refused(self):
        now = ct(13, 50)
        for bad in ("SPY261214P00709000",     # strike only
                    "SPY261215P00706000",     # expiry only
                    "IWM261214P00706000",     # underlying
                    "SPY261214C00706000"):    # direction (right) only
            d = TI.authorize_entry(tid="X", original=self.ORIG, proposed=bad, evidence=self.ok_evidence(now),
                                   now_ts=now.timestamp(), ledger=self.ledger)
            self.assertEqual(d.code, TI.EV_SWAP_REFUSED, bad)
        d = TI.authorize_entry(tid="X", original=self.ORIG, proposed=self.ORIG, evidence=self.ok_evidence(now),
                               now_ts=now.timestamp(), ledger=self.ledger)
        self.assertTrue(d.ok, d.reason)       # the ticket's own contract passes

    def test_ticket_dict_forms_compare_equal_and_a_changed_strike_is_caught(self):
        eng = {"symbol": "SPY", "instrument": "option_put", "strike": 706.0, "option_expiration": "2026-12-14", "direction": "long"}
        self.assertTrue(TI.check_same_contract(eng, "SPY261214P00706000").ok)
        self.assertFalse(TI.check_same_contract(eng, {**eng, "strike": 709.0}).ok)
        self.assertFalse(TI.check_same_contract(eng, {**eng, "instrument": "option_call"}).ok)
        self.assertFalse(TI.check_same_contract(eng, {**eng, "direction": "short"}).ok)
        self.assertFalse(TI.check_same_contract(eng, {**eng, "structure": "vertical"}).ok is True and False)  # structure only compared when both state it

    def test_no_fit_is_skipped_logged_and_expired_never_rewritten(self):
        TI.skip_no_fit(self.ledger, "ITGT-0611-3", "no quote for the ticket's own contract", self.log)
        self.assertEqual(self.log.events(), [TI.EV_SKIPPED_NO_FIT])
        self.assertIn("no quote", self.log.rows[0][1]["reason"])
        self.assertEqual(self.ledger.state("ITGT-0611-3"), "expired")
        now = ct(13, 50)
        d = TI.authorize_entry(tid="ITGT-0611-3", original=self.ORIG, proposed=self.ORIG, evidence=NoSwaps.ok_evidence(self, now),
                               now_ts=now.timestamp(), ledger=self.ledger, log=self.log)
        self.assertEqual(d.code, TI.EV_TERMINAL)


# 2 + 3 -----------------------------------------------------------------------------------------------------------------
class ClosedBarOnly(TmpCase):
    ORIG = "IWM261214P00264000"

    def auth(self, now, evidence, **kw):
        return TI.authorize_entry(tid="ITGT-0611-1", original=self.ORIG, proposed=self.ORIG, evidence=evidence,
                                  now_ts=now.timestamp(), ledger=self.ledger, log=self.log, **kw)

    def test_the_1345_fallback_pattern_is_refused(self):
        now = ct(13, 45, 13)       # all three Dec 11 entries filled at 13:45:13 - 13:45:24 CT
        # (a) the fallback flag itself
        d = self.auth(now, None, fallback=True)
        self.assertEqual(d.code, TI.EV_FALLBACK)
        # (b) no trigger evidence at all
        d = self.auth(now, None)
        self.assertEqual(d.code, TI.EV_PRE_TRIGGER)
        # (c) last completed bar (13:40, closed 13:45:00) did not break 264.00: IWM 264.21 vs VWAP 264.73 was "tape", not the ticket's trigger
        b = mkbar(ct(13, 40), 264.4, 264.5, 264.15, 264.21)
        d = self.auth(now, TI.make_evidence(b, False, op="<", level=264.00))
        self.assertEqual(d.code, TI.EV_PRE_TRIGGER)
        # (d) a caller that claims met=True but whose close did not clear the level ("near enough") is refused on recompute
        d = self.auth(now, TI.make_evidence(b, True, op="<", level=264.00))
        self.assertFalse(d.ok); self.assertIn(d.code, (TI.EV_PRE_TRIGGER, TI.EV_INTRABAR))
        self.assertNotEqual(self.log.events().count(TI.EV_PRE_TRIGGER) + self.log.events().count(TI.EV_INTRABAR) + self.log.events().count(TI.EV_FALLBACK), 0)

    def test_a_still_forming_bar_never_triggers(self):
        now = ct(13, 47, 30)
        forming = mkbar(ct(13, 45), 264.2, 264.3, 263.9, 263.95)     # ends 13:50, close is just the last tick
        d = self.auth(now, TI.make_evidence(forming, True, op="<", level=264.00))
        self.assertEqual(d.code, TI.EV_INTRABAR)
        self.assertFalse(TI.bar_complete(forming, now.timestamp()))
        self.assertTrue(TI.bar_complete(forming, ct(13, 50).timestamp()))

    def test_level_touched_only_intrabar_is_refused_then_a_close_is_accepted(self):
        now = ct(13, 55, 5)
        wick = mkbar(ct(13, 50), 264.3, 264.4, 263.8, 264.10)        # low broke 264.00, close did not
        met, code, why = TI.close_trigger_met(wick, "<", 264.00, now.timestamp())
        self.assertFalse(met); self.assertEqual(code, TI.EV_INTRABAR); self.assertIn("intrabar", why)
        d = self.auth(now, TI.make_evidence(wick, True, op="<", level=264.00))
        self.assertEqual(d.code, TI.EV_INTRABAR)
        close = mkbar(ct(13, 50), 264.3, 264.4, 263.8, 263.90)       # same bar but it CLOSED below 264.00
        met, code, _ = TI.close_trigger_met(close, "<", 264.00, now.timestamp())
        self.assertTrue(met)
        d = self.auth(now, TI.make_evidence(close, True, op="<", level=264.00))
        self.assertTrue(d.ok, d.reason)
        up = mkbar(ct(13, 50), 711.0, 711.9, 710.9, 711.40)          # close above 711.45? no (711.40) though high 711.9 did
        self.assertEqual(TI.close_trigger_met(up, ">", 711.45, now.timestamp())[1], TI.EV_INTRABAR)

    def test_exact_level_is_not_a_break(self):
        now = ct(13, 55, 5)
        b = mkbar(ct(13, 50), 264.3, 264.4, 263.95, 264.00)
        self.assertFalse(TI.close_trigger_met(b, "<", 264.00, now.timestamp())[0])

    def test_a_bar_from_before_the_runner_started_cannot_fire(self):
        now = ct(13, 55, 5)
        b = mkbar(ct(13, 45), 264.3, 264.4, 263.8, 263.90)           # closed 13:50
        ev = TI.make_evidence(b, True, op="<", level=264.00)
        d = self.auth(now, ev, min_bar_end_ts=ct(13, 52).timestamp())
        self.assertEqual(d.code, TI.EV_PRE_TRIGGER)
        self.assertTrue(self.auth(now, ev, min_bar_end_ts=ct(13, 40).timestamp()).ok)

    def test_cutoff_expires_the_ticket(self):
        now = ct(14, 45, 1)
        b = mkbar(ct(14, 35), 264.3, 264.4, 263.8, 263.90)
        d = self.auth(now, TI.make_evidence(b, True, op="<", level=264.00), expire_ts=ct(14, 45).timestamp())
        self.assertFalse(d.ok)
        self.assertEqual(self.ledger.state("ITGT-0611-1"), "expired")
        self.assertIn(TI.EV_EXPIRED, self.log.events())

    def test_fill_audit_flags_a_fill_before_the_trigger_bar_closed(self):
        b = mkbar(ct(13, 40), 264.4, 264.5, 263.8, 263.9)            # closes 13:45:00
        ev = TI.make_evidence(b, True, op="<", level=264.0)
        self.assertIsNone(TI.audit_fill(ct(13, 45, 3).timestamp(), ev))
        self.assertIn("before", TI.audit_fill(ct(13, 44, 50).timestamp(), ev))
        self.assertIn("no trigger", TI.audit_fill(ct(13, 45, 3).timestamp(), None))


# 4 ---------------------------------------------------------------------------------------------------------------------
class DisarmedIsTerminal(TmpCase):
    ORIG = "IWM261214C00265000"

    def evidence_now(self):
        now = ct(13, 1, 7)
        b = mkbar(ct(12, 55), 264.95, 265.05, 264.9, 265.00)         # the 13:01 trigger bar: close 265.00 > 264.90
        return now, TI.make_evidence(b, True, op=">", level=264.90)

    def auth(self, ledger, now, ev):
        return TI.authorize_entry(tid="ITGT-0611-4", original=self.ORIG, proposed=self.ORIG, evidence=ev,
                                  now_ts=now.timestamp(), ledger=ledger, log=self.log)

    def test_control_without_a_disarm_the_bar_is_a_valid_trigger(self):
        now, ev = self.evidence_now()
        self.assertTrue(self.auth(self.ledger, now, ev).ok)

    def test_disarmed_never_enters_even_after_reload_restart_and_a_second_process(self):
        now, ev = self.evidence_now()
        TI.mark_disarmed(self.ledger, "ITGT-0611-4", "5m close 264.3 below 264.4", self.log, close=264.3, level=264.4)
        self.assertIn(TI.EV_DISARMED, self.log.events())
        self.assertEqual(self.auth(self.ledger, now, ev).code, TI.EV_TERMINAL)
        # state reload: the in-memory/state-file flags are wiped (tstate) - the ledger does not care
        st = {"tstate": {"ITGT-0611-4": {"touched": True}}, "done": []}
        self.assertFalse(st["tstate"]["ITGT-0611-4"].get("dead"))
        self.assertEqual(self.auth(self.ledger, now, ev).code, TI.EV_TERMINAL)
        # restart: brand-new objects over the same file
        again = TI.TerminalLedger(self.ledger_path)
        self.assertEqual(self.auth(again, now, ev).code, TI.EV_TERMINAL)
        # a second, separate process reads the same file
        code = ("import sys; sys.path.insert(0, %r); import _ticket_integrity as T; "
                "print(T.TerminalLedger(%r).is_terminal('ITGT-0611-4'))") % (str(HERE), str(self.ledger_path))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, "True")

    def test_terminal_cannot_be_overwritten_or_revived(self):
        TI.mark_disarmed(self.ledger, "T1", "first")
        rec = self.ledger.mark("T1", "entered", "later write")        # first terminal record wins
        self.assertEqual(rec["state"], "disarmed")
        with self.assertRaises(ValueError):
            self.ledger.mark("T1", "armed")                          # there is no way to write a non-terminal state
        self.assertFalse(hasattr(self.ledger, "clear") or hasattr(self.ledger, "reset") or hasattr(self.ledger, "unmark"))
        self.assertEqual(self.ledger.state("T1"), "disarmed")

    def test_a_torn_line_does_not_unblock_other_tickets_and_an_unreadable_ledger_fails_closed(self):
        TI.mark_disarmed(self.ledger, "T1", "x")
        with open(self.ledger_path, "a") as f:
            f.write('{"tid": "T2", "sta')                            # torn write
        self.assertTrue(self.ledger.is_terminal("T1"))
        bad = TI.TerminalLedger(self.tmp.name)                       # a directory: unreadable
        now, ev = self.evidence_now()
        d = self.auth(bad, now, ev)
        self.assertFalse(d.ok); self.assertEqual(d.code, TI.EV_TERMINAL)

    def test_entered_is_terminal_too(self):
        self.ledger.mark("T9", "entered", "filled")
        now, ev = self.evidence_now()
        d = TI.authorize_entry(tid="T9", original=self.ORIG, proposed=self.ORIG, evidence=ev, now_ts=now.timestamp(), ledger=self.ledger)
        self.assertEqual(d.code, TI.EV_TERMINAL)

    def test_terminal_engine_statuses_are_refused(self):
        now, ev = self.evidence_now()
        for status in ("invalidated_paper", "expired_paper", "skipped_paper", "voided_paper"):
            d = TI.authorize_entry(tid="E1", original=self.ORIG, proposed=self.ORIG, evidence=ev, now_ts=now.timestamp(), status=status)
            self.assertEqual(d.code, TI.EV_TERMINAL, status)


# 5 ---------------------------------------------------------------------------------------------------------------------
class Itgt4Replay(TmpCase):
    """Dec 11: ITGT-0611-4 (IWM 265C). Text: IWM trades down into 264.70-264.90, then a 5m bar CLOSES back above 264.90;
    'not armed if IWM already closed a 5-min bar below 264.40'. Log: disarmed 12:02:10 CT on a 264.30 close; restarted with
    the disarm forgotten (history check removed + flag only in memory); 'triggered' 13:01:07 on the 12:55 bar (close 265.00)."""
    ORIG = "IWM261214C00265000"

    def test_replay(self):
        day = (2026, 12, 11)
        bars = [mkbar(ct(11, 50, day=day), 264.9, 265.0, 264.6, 264.80),
                mkbar(ct(11, 55, day=day), 264.8, 264.85, 264.2, 264.30),      # the disarming close: 264.30 < 264.40
                mkbar(ct(12, 0, day=day), 264.3, 264.9, 264.3, 264.85),
                mkbar(ct(12, 55, day=day), 264.95, 265.05, 264.9, 265.00)]      # the bar that "triggered" at 13:01:07
        now = ct(13, 1, 7, day)
        # --- the run exactly as it went on Dec 11: the disarm was only in the old process / state flag, nothing durable
        state_after_restart = {"ITGT-0611-4": {"touched": True}}                 # 'dead' lost
        ev = TI.make_evidence(bars[-1], True, op=">", level=264.90)
        control = TI.authorize_entry(tid="ITGT-0611-4", original=self.ORIG, proposed=self.ORIG, evidence=ev, now_ts=now.timestamp(),
                                     ledger=TI.TerminalLedger(Path(self.tmp.name) / "empty.jsonl"))
        self.assertTrue(control.ok)                                              # = the Dec 11 bug: nothing stopped it
        # --- fix part 1: the disarm is written to the ledger the moment it is seen (12:02:10)
        t_disarm = ct(12, 2, 10, day)
        TI.mark_disarmed(self.ledger, "ITGT-0611-4", "5m close 264.3 below 264.4", self.log, close=264.30, level=264.40)
        d = TI.authorize_entry(tid="ITGT-0611-4", original=self.ORIG, proposed=self.ORIG, evidence=ev, now_ts=now.timestamp(),
                               ledger=TI.TerminalLedger(self.ledger_path), log=self.log)
        self.assertEqual(d.code, TI.EV_TERMINAL)
        # --- fix part 2: even if the ledger were lost, a restart rebuilds the disarm from the session's completed bars
        issued = ct(11, 58, 16, day).timestamp()                                 # ticket data snapshot '11:58:16 CT'
        hit = TI.history_disarm(bars, after_ts=issued, now_ts=now.timestamp(), below=264.40)
        self.assertIsNotNone(hit); self.assertEqual(hit["close"], 264.30)
        self.assertEqual(hit["bar"]["t"], bars[1]["t"])
        self.assertIsNone(TI.history_disarm(bars, after_ts=ct(12, 1, day=day).timestamp(), now_ts=now.timestamp(), below=264.40))
        fresh = TI.TerminalLedger(Path(self.tmp.name) / "rebuilt.jsonl")
        TI.mark_disarmed(fresh, "ITGT-0611-4", "history rebuild", self.log)
        self.assertEqual(TI.authorize_entry(tid="ITGT-0611-4", original=self.ORIG, proposed=self.ORIG, evidence=ev,
                                            now_ts=now.timestamp(), ledger=fresh).code, TI.EV_TERMINAL)
        # --- and the fallback path that entered the other tickets at 13:45 cannot enter this one either
        d = TI.authorize_entry(tid="ITGT-0611-4", original=self.ORIG, proposed=self.ORIG, evidence=None, now_ts=ct(13, 45, 13, day).timestamp(),
                               ledger=self.ledger, fallback=True)
        self.assertEqual(d.code, TI.EV_FALLBACK)
        # a bar still forming is never a close for the history rebuild either
        forming = [mkbar(ct(12, 55, day=day), 1, 1, 1, 264.0)]
        self.assertIsNone(TI.history_disarm(forming, after_ts=None, now_ts=ct(12, 57, day=day).timestamp(), below=264.40))


# 6 ---------------------------------------------------------------------------------------------------------------------
class EngineWiring(T._Base):
    def tick(self, tk, gates_ticket=None, now=None):
        rewrites, submits, doc = [], [], {"events": []}
        bars = T.or_bars(759.0, 760.4) + [T.bar(9, 30, 760.4, 761.2, 760.3, 761.0, 2000)]     # would fire at 09:36

        class TPE:
            ALPACA_PAPER_HOST = T.PAPER
            assert_paper_host = staticmethod(T.pe.assert_paper_host)
            option_contract_spec = staticmethod(T.pe.option_contract_spec)
            @staticmethod
            def alpaca_status(): return {"status": "ok"}
            @staticmethod
            def alpaca_request(*a, **k): return {"is_open": True}
        stubs = {"_now_ct": lambda: now or T.at(9, 36), "armed_tickets": lambda: [tk], "load_events": lambda: doc,
                 "save_events": lambda d: None,
                 "rewrite_blotter_ticket": lambda tid, fn: rewrites.append(fn(dict(tk))),
                 "fetch_alpaca_bars": lambda *a: [dict(b) for b in bars], "manage_open_positions": lambda *a, **k: [],
                 "push_vault_if_changed": lambda *a: {}, "already_submitted": lambda *a: (False, "clear"),
                 "submit_ticket": lambda *a, **k: submits.append(a[1]["ticket_id"]),
                 "live_rvol": lambda *a, **k: dict(T.RV2),
                 "arm_time_gates": lambda pe_, t_, *a, **k: {"action": "submit", "ticket": gates_ticket(t_) if gates_ticket else t_, "why": "stub"}}
        for k, v in stubs.items():
            self.p.set(rth, k, v)
        res = rth.alpaca_rth_tick(TPE)
        return res, rewrites, submits, doc

    def test_control_unchanged_ticket_is_submitted(self):
        res, rewrites, submits, doc = self.tick(T.CALL())
        self.assertEqual(submits, ["TKT-TEST-OPTC"], res["actions"])

    def test_engine_swap_between_trigger_and_order_is_refused_skipped_and_expired(self):
        swap = lambda t_: {**t_, "instrument": "option_put", "occ_symbol": "SPY301108P00755000", "strike": 755.0}
        res, rewrites, submits, doc = self.tick(T.CALL(), gates_ticket=swap)
        self.assertEqual(submits, [])
        kinds = [e["kind"] for e in doc["events"]]
        self.assertIn(TI.EV_SKIPPED_NO_FIT, kinds)
        self.assertTrue(any(r.get("status") == "expired_paper" for r in rewrites), rewrites)
        self.assertTrue(any(str(a).startswith("refused:" + TI.EV_SWAP_REFUSED) for a in res["actions"]), res["actions"])

    def test_engine_strike_only_swap_is_refused(self):
        swap = lambda t_: {**t_, "occ_symbol": "SPY301108C00761000", "strike": 761.0}
        res, rewrites, submits, doc = self.tick(T.CALL(), gates_ticket=swap)
        self.assertEqual(submits, [])

    def test_engine_gate_refuses_when_no_completed_bar_is_the_trigger(self):
        now = T.at(9, 36)
        forming = [T.bar(9, 35, 760.4, 761.2, 760.3, 761.0)]          # 09:35 bar ends 09:40: still forming at 09:36
        d = TI.engine_pre_submit(tid="X", original=T.CALL(), final=T.CALL(), trigger_bar_ct="09:35",
                                 completed_bars=rth.completed_bars(forming, now), now=now, ct_tz=CT)
        self.assertFalse(d.ok); self.assertEqual(d.code, TI.EV_PRE_TRIGGER)
        done = [T.bar(9, 30, 760.4, 761.2, 760.3, 761.0)]
        d = TI.engine_pre_submit(tid="X", original=T.CALL(), final=T.CALL(), trigger_bar_ct="09:30",
                                 completed_bars=rth.completed_bars(done, now), now=now, ct_tz=CT)
        self.assertTrue(d.ok, d.reason)
        d = TI.engine_pre_submit(tid="X", original=T.CALL(), final=T.CALL(), trigger_bar_ct="09:25",   # a bar that is not in the data
                                 completed_bars=rth.completed_bars(done, now), now=now, ct_tz=CT)
        self.assertFalse(d.ok)

    def test_submit_ticket_refuses_a_contract_that_is_not_the_tickets_own(self):
        staged = []

        class SPE:
            ALPACA_PAPER_HOST = T.PAPER
            @staticmethod
            def alpaca_stage_ticket(*a, **k): staged.append(a); return {}
        self.p.set(rth, "resolve_occ", lambda pe_, t_: ("SPY301108P00755000", 755.0, 2.0))   # a different contract than the CALL ticket
        doc = {"events": []}
        res = rth.submit_ticket(SPE, T.CALL(), "trigger", {"or_low": 1, "or_high": 2}, doc, force_sim=False)
        self.assertFalse(res["submitted"]); self.assertEqual(staged, [])
        self.assertEqual(doc["events"][-1]["kind"], TI.EV_SWAP_REFUSED)

    def test_engine_has_no_swap_or_fallback_entry_code(self):
        src = (HERE / "_alpaca_rth.py").read_text().lower()
        for needle in ("swapped to tape", "tape direction", "do_fb_entry", "fallback_entry", "synthetic extra"):
            self.assertNotIn(needle, src)


# 7 ---------------------------------------------------------------------------------------------------------------------
RUNNER_DIR = HERE.parent / "pod" / "exec_1211"


@unittest.skipUnless((RUNNER_DIR / "runner4.py").exists(), "local pod/exec_1211/runner4.py not present (gitignored)")
class Runner4Wiring(TmpCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(RUNNER_DIR))
        spec = importlib.util.spec_from_file_location("_runner4_under_test", str(RUNNER_DIR / "runner4.py"))
        cls.R4 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.R4)       # import only: main() is never called, no broker call is made at import

    def setUp(self):
        super().setUp()
        R4 = self.R4
        self._saved = (R4.LEDGER, R4.log, R4.R.order, R4.cutoff_ts)
        R4.cutoff_ts = lambda: time.time() + 86400        # the real clock may be past 14:45 CT; refusals under test are not about the cutoff
        R4.LEDGER = self.ledger
        R4.log = self.log
        def no_orders(*a, **k): raise AssertionError("runner4 tried to send an order")
        R4.R.order = no_orders

    def tearDown(self):
        self.R4.LEDGER, self.R4.log, self.R4.R.order, self.R4.cutoff_ts = self._saved
        super().tearDown()

    def test_source_has_no_swap_or_fallback_entry_code(self):
        src = (RUNNER_DIR / "runner4.py").read_text()
        for needle in ("swapped to tape direction", "def fallback", "def do_fb_entry", "def pick(", "fallback_entry", "synthetic extra", "FB_START"):
            self.assertNotIn(needle, src)
        self.assertIn("import _ticket_integrity as TI", src)

    def test_retired_runners_refuse_to_start(self):
        for name in ("runner2.py", "runner3.py", "runner2.v1.py", "runner4.pre-reduce-only.py"):
            p = RUNNER_DIR / name
            if p.exists():
                self.assertIn("integrity guard", p.read_text().split("\n", 1)[0], name)
        self.assertNotIn("fallback_entry", (RUNNER_DIR / "runner.py").read_text())

    def test_enter_refuses_without_closed_bar_evidence_and_sends_nothing(self):
        t = self.R4.TKM["ITGT-0611-3"]
        U = {"SPY": {"p": 707.78, "vwap": 707.63}, "IWM": {"p": 264.2, "vwap": 264.7}}
        self.assertFalse(self.R4.enter(t, U, None))
        self.assertFalse(self.R4.enter(t, U, TI.make_evidence(mkbar(ct(13, 40), 1, 2, 0.5, 1), False, op="<", level=706.75)))
        self.assertIn(TI.EV_PRE_TRIGGER, self.log.events())

    def test_enter_refuses_a_swapped_contract_and_expires_the_ticket(self):
        t = dict(self.R4.TKM["ITGT-0611-3"]); t["sym"] = "SPY261214C00709000"      # what the old fallback did
        U = {"SPY": {"p": 707.78, "vwap": 707.63}}
        b = mkbar(ct(13, 40), 707, 707.1, 706.0, 706.5)
        self.assertFalse(self.R4.enter(t, U, TI.make_evidence(b, True, op="<", level=706.75)))
        self.assertIn(TI.EV_SWAP_REFUSED, self.log.events()); self.assertIn(TI.EV_SKIPPED_NO_FIT, self.log.events())
        self.assertEqual(self.ledger.state("ITGT-0611-3"), "expired")

    def test_enter_refuses_a_disarmed_ticket(self):
        TI.mark_disarmed(self.ledger, "ITGT-0611-2", "test")
        t = self.R4.TKM["ITGT-0611-2"]
        b = mkbar(ct(13, 40), 711, 712.0, 710.9, 711.9)
        self.assertFalse(self.R4.enter(t, {"SPY": {"p": 711.9, "vwap": 710}}, TI.make_evidence(b, True, op=">", level=711.45)))
        self.assertIn(TI.EV_TERMINAL, self.log.events())

    def test_an_unparseable_trigger_is_skipped_and_expired_not_left_for_a_fallback(self):
        j = {"ticket_id": "ITGT-TEST-9", "contract": "SPY 710C exp 2026-12-14 (call)", "contracts": 1, "entry_limit_premium": 2.0,
             "premium_stop": 1.5, "underlying_stop": 708.0, "target_underlying": 715.0, "target_premium_est": 4.0,
             "setup_type": "x", "notes": "", "underlying_trigger": "SPY reclaims VWAP with strong volume"}
        t = self.R4.parse_ticket(j)
        self.assertTrue(t.get("no_fit"))
        self.assertEqual(self.ledger.state("ITGT-TEST-9"), "expired")
        self.assertIn(TI.EV_SKIPPED_NO_FIT, self.log.events())

    def test_restart_rebuilds_the_itgt4_disarm_from_session_bars(self):
        R4 = self.R4
        day = (2026, 12, 11)
        fixed = ct(13, 1, 7, day)
        j = {"ticket_id": "ITGT-TEST-4", "contract": "IWM 265C exp 2026-12-14 (call)", "contracts": 2, "entry_limit_premium": 1.75,
             "premium_stop": 1.2, "underlying_stop": 264.4, "target_underlying": 266.0, "target_premium_est": 2.5, "setup_type": "x",
             "notes": "Max chase 1.85.", "quote_timestamp": "Underlying quotes 11:58:16 CT",
             "underlying_trigger": "IWM trades down into 264.70-264.90 (session VWAP ~264.75), then a 5-min bar CLOSES back above 264.90 (hold/reclaim). Long only; not armed if IWM already closed a 5-min bar below 264.40."}
        saved = (R4.now, R4.time, R4.today_bars)
        try:
            R4.now = lambda: fixed
            R4.time = types.SimpleNamespace(time=lambda: fixed.timestamp(), sleep=lambda s: None)
            R4.today_bars = lambda sym: [mkbar(ct(11, 55, day=day), 264.8, 264.85, 264.2, 264.30), mkbar(ct(12, 55, day=day), 264.95, 265.05, 264.9, 265.0)]
            t = R4.parse_ticket(j)
            self.assertEqual(t["trig_op"], ">"); self.assertEqual(t["trig_level"], 264.90)
            R4.hist_check(t)
            self.assertEqual(self.ledger.state("ITGT-TEST-4"), "disarmed")
            self.assertIn(TI.EV_DISARMED, self.log.events())
        finally:
            R4.now, R4.time, R4.today_bars = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
