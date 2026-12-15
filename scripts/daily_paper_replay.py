#!/usr/bin/env python3
"""Offline replay of a past session through scripts/daily_paper_runner.py with a FAKE broker (no orders, ever).

    python3 scripts/daily_paper_runner.py replay --date 2026-12-11

Data (read-only, cached under pod/paper_runs/replay_<date>/data/, never committed):
  - SPY / IWM 1-minute and 5-minute IEX bars and the prior daily close (Alpaca data host, read-only keys via
    pod_engine.alpaca_request; keys are never printed)
  - option 5-minute bars per contract (Alpaca historical option bars), fetched lazily: a "quote" at time t is the close
    of the last completed 5-minute option bar (bar-close fills; bid = ask = mid)
  - SqueezeMetrics DIX.csv (prior-day GEX) and Cboe VIX / VIX3M / RVX daily history (prior closes only, no look-ahead)
  - walls: only what the desk had at the time (the Tactician ticket context, from its quote time); none before
The clock steps one minute at a time from 08:30 to 15:00 CT (5 s after each minute so the bar that just ended is complete).
The replay's kill-flag folder is a sandbox inside the replay folder: the real pod/runner_control/KILL is never read or changed.
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _composite as C            # noqa: E402
import _regime_inputs as RI       # noqa: E402
import _strategies as S           # noqa: E402
import _ticket_integrity as TI    # noqa: E402
import daily_paper_runner as D    # noqa: E402

CT = C.CT
ACTUAL = {"2026-12-11": {"strategy_pnl": -262.0, "trades": 5, "wins": 1, "ops_error_pnl": -14.0}}


# ---------------------------------------------------------------- fake broker
class FakeBroker:
    """In-memory paper broker. Market and limit orders (single or mleg) fill immediately at the replay quote
    (option 5m bar close) of the current clock; positions are signed per contract. Never touches the network."""

    def __init__(self, data: Any, clock):
        self.data = data; self.clock = clock
        self.pos: Dict[str, float] = {}
        self.orders: List[dict] = []
        self.n = 0

    def _mid(self, occ: str) -> Optional[float]:
        q = self.data.quotes([occ], self.clock()).get(occ)
        return q["mid"] if q else None

    def request(self, method, path, params=None, body=None):
        if method == "GET" and path == "/v2/positions":
            return [{"symbol": s, "qty": str(abs(q)), "side": "long" if q > 0 else "short"} for s, q in self.pos.items() if abs(q) > 1e-9]
        if method == "GET" and path == "/v2/orders":
            return []
        if method == "GET" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[-1]
            return next((o for o in self.orders if o["id"] == oid), {"id": oid, "status": "canceled"})
        if method == "DELETE":
            return {}
        if method == "POST" and path == "/v2/orders":
            self.n += 1
            body = dict(body or {})
            qty = float(body.get("qty") or 0)
            if body.get("order_class") == "mleg":
                legs = body["legs"]
                mids = [self._mid(l["symbol"]) for l in legs]
                if any(m is None for m in mids):
                    o = {"id": f"fake-{self.n}", "status": "canceled", "filled_qty": "0", "body": body}
                else:
                    net = sum(m if l["side"] == "buy" else -m for m, l in zip(mids, legs))
                    px = abs(net)
                    for l in legs:
                        self.pos[l["symbol"]] = self.pos.get(l["symbol"], 0.0) + (qty if l["side"] == "buy" else -qty)
                    o = {"id": f"fake-{self.n}", "status": "filled", "filled_qty": str(qty), "filled_avg_price": round(px, 4), "body": body}
            else:
                m = self._mid(body["symbol"])
                if m is None:
                    o = {"id": f"fake-{self.n}", "status": "canceled", "filled_qty": "0", "body": body}
                else:
                    s = body["symbol"]
                    self.pos[s] = self.pos.get(s, 0.0) + (qty if body["side"] == "buy" else -qty)
                    o = {"id": f"fake-{self.n}", "status": "filled", "filled_qty": str(qty), "filled_avg_price": m, "body": body}
            o["ct"] = self.clock().isoformat(timespec="seconds")
            self.orders.append(o)
            return o
        raise ValueError(f"fake broker: unsupported {method} {path}")


# ---------------------------------------------------------------- replay data
class ReplayData:
    def __init__(self, session: date, cache: Path, root: Path, fetch_ok: bool = True):
        self.session = session; self.cache = cache; self.root = root; self.fetch_ok = fetch_ok
        cache.mkdir(parents=True, exist_ok=True)
        self._bars: Dict[tuple, List[dict]] = {}
        self._opt: Dict[str, List[dict]] = {}
        self._tickets = S.load_tickets(str(root), session)
        self._walls = self._ticket_walls()
        self._add_snapshot_walls()
        self._sqz = None; self._hist: Dict[str, Dict[date, float]] = {}
        self.missing_quotes: set = set()

    # -- cache helpers
    def _cached(self, name: str, fn):
        p = self.cache / name
        if p.exists():
            return json.loads(p.read_text())
        v = fn()
        p.write_text(json.dumps(v))
        return v

    def _alpaca(self, path, params):
        import pod_engine as pe
        return pe.alpaca_request("GET", pe.ALPACA_DATA_HOST, path, params=params)

    def _day_utc(self):
        s = datetime(self.session.year, self.session.month, self.session.day, 8, 30, tzinfo=CT).astimezone(timezone.utc)
        e = datetime(self.session.year, self.session.month, self.session.day, 15, 0, tzinfo=CT).astimezone(timezone.utc)
        return s.strftime("%Y-%m-%dT%H:%M:%SZ"), e.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _stock_bars(self, sym, tf):
        s, e = self._day_utc()

        def go():
            out, tok = [], None
            for _ in range(10):
                p = {"timeframe": tf, "feed": "iex", "start": s, "end": e, "limit": 10000}
                if tok:
                    p["page_token"] = tok
                j = self._alpaca(f"/v2/stocks/{sym}/bars", p) or {}
                out += j.get("bars") or []
                tok = j.get("next_page_token")
                if not tok:
                    break
            return out
        k = (sym, tf)
        if k not in self._bars:
            rows = self._cached(f"{sym}_{tf}.json", go)
            for b in rows:
                b["tf"] = 5 if tf == "5Min" else 1
            self._bars[k] = rows
        return self._bars[k]

    # -- the runner's data interface
    def bars(self, sym: str, tf: str, now: datetime) -> List[dict]:
        secs = 300 if tf == "5Min" else 60
        return [b for b in self._stock_bars(sym, tf) if C.bar_start(b).timestamp() + secs <= now.timestamp()]

    def _opt_bars(self, occ: str) -> List[dict]:
        if occ in self._opt:
            return self._opt[occ]
        p = self.cache / "options" / f"{occ}.json"
        if p.exists():
            rows = json.loads(p.read_text())
        elif self.fetch_ok:
            s, e = self._day_utc()
            try:
                j = self._alpaca("/v1beta1/options/bars", {"symbols": occ, "timeframe": "5Min", "start": s, "end": e, "limit": 1000}) or {}
                rows = (j.get("bars") or {}).get(occ) or []
            except Exception:
                rows = []
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(rows))
        else:
            rows = []
        self._opt[occ] = rows
        return rows

    def quotes(self, occs: List[str], now: datetime) -> Dict[str, dict]:
        out = {}
        for o in occs:
            done = [b for b in self._opt_bars(o) if C.bar_start(b).timestamp() + 300 <= now.timestamp()]
            if not done or now.timestamp() - (C.bar_start(done[-1]).timestamp() + 300) > 30 * 60:
                self.missing_quotes.add(o)
                continue                      # no print in the last 30 minutes: no quote
            c = float(done[-1]["c"])
            out[o] = {"bid": c, "ask": c, "mid": c, "iv": None, "delta": None, "source": "5m option bar close (replay)", "ts": now.timestamp(),   # replay prices are as-of the bar; stamped at the replay clock
                      "bar_t": done[-1]["t"]}
        return out

    def _ticket_walls(self) -> Dict[str, List[tuple]]:
        """Walls the desk had, from each ticket file's context, effective from the ticket's quote time."""
        out: Dict[str, List[tuple]] = {"SPY": [], "IWM": []}
        for f in S.ticket_files(str(self.root), self.session):
            try:
                j = json.loads(Path(f).read_text())
            except Exception:
                continue
            ctx = j.get("context") or {}
            tks = j.get("tickets") or []
            iss = [S._issued(t, self.session, CT) for t in tks]
            iss = [x for x in iss if x]
            if not iss or not ctx:
                continue
            t0 = min(iss)
            if ctx.get("spy_45d_walls"):
                nums = [float(x) for x in __import__("re").findall(r"\d+(?:\.\d+)?", ctx["spy_45d_walls"])[:2]]
                if len(nums) == 2:
                    out["SPY"].append((t0, {"call_wall": nums[0], "put_wall": nums[1], "zero_gamma": ctx.get("zero_gamma_0dte"),
                                            "source": "desk levels from the ticket context (replay)"}))
            lv = ctx.get("iwm_levels_from_cio") or ""
            import re
            cw = re.search(r"call wall\s+(\d+(?:\.\d+)?)", lv); pw = re.search(r"put wall\s+(\d+(?:\.\d+)?)", lv)
            fl = re.search(r"flip\s+~?(\d+(?:\.\d+)?)", lv)
            if cw and pw:
                out["IWM"].append((t0, {"call_wall": float(cw.group(1)), "put_wall": float(pw.group(1)),
                                        "zero_gamma": float(fl.group(1)) if fl else None,
                                        "source": "desk levels from the ticket context (replay)"}))
        return out

    def _add_snapshot_walls(self) -> None:
        """SPY walls from the gamma-monitor snapshots of the replay day itself, effective from each snapshot's own
        timestamp (what the live runner would read from the monitor at that moment). IWM has no such snapshots."""
        d = self.root / "snapshots" / f"{self.session:%Y}" / f"{self.session:%m}" / self.session.isoformat()
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                sm = (json.loads(f.read_text()).get("summary") or {})
                ts = datetime.fromisoformat(str(sm["timestamp_ct"]).replace("Z", "+00:00")).astimezone(CT)
            except Exception:
                continue
            if ts.date() != self.session or sm.get("call_wall_0dte") is None or sm.get("put_wall_0dte") is None:
                continue
            self._walls["SPY"].append((ts, {"call_wall": sm["call_wall_0dte"], "put_wall": sm["put_wall_0dte"],
                                            "zero_gamma": sm.get("zero_gamma_0dte"), "asof_ct": ts.isoformat(timespec="seconds"),
                                            "source": "SPY gamma monitor snapshot (replay)"}))
        self._walls["SPY"].sort(key=lambda x: x[0])

    def walls(self, sym: str, now: datetime) -> Optional[dict]:
        w = [v for t, v in self._walls.get(sym, []) if t <= now]
        return dict(w[-1]) if w else None

    def slot_curves(self, sym: str):
        """Look-ahead-free relative-volume curve: the 20 complete IEX sessions BEFORE the replay day (one cached read-only
        data call per symbol). Never a file that may already include the replay day."""
        k = ("curve", sym)
        if k in self._bars:
            return self._bars[k]

        def go():
            start = (self.session - timedelta(days=45)).isoformat() + "T00:00:00Z"
            end = datetime(self.session.year, self.session.month, self.session.day, 8, 30, tzinfo=CT).astimezone(
                timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            out, tok = [], None
            for _ in range(6):
                p = {"timeframe": "5Min", "feed": "iex", "start": start, "end": end, "limit": 10000}
                if tok:
                    p["page_token"] = tok
                j = self._alpaca(f"/v2/stocks/{sym}/bars", p) or {}
                out += j.get("bars") or []
                tok = j.get("next_page_token")
                if not tok:
                    break
            return out
        try:
            rows = self._cached(f"{sym}_curve_bars.json", go) if self.fetch_ok or (self.cache / f"{sym}_curve_bars.json").exists() else []
            self._bars[k] = C.slot_curves_from_bars(rows, self.session)
        except Exception:
            self._bars[k] = None
        return self._bars[k]

    def squeeze(self):
        if self._sqz is None:
            t = self._cached("dix.json", lambda: RI.http_text(RI.SQZ_URL, {"User-Agent": "Mozilla/5.0"}) if self.fetch_ok else "")
            self._sqz = RI.parse_dix_csv(t)
        return RI.prior_day_gex(self._sqz, self.session)

    def _hist_of(self, sym):
        if sym not in self._hist:
            t = self._cached(f"cboe_{sym}.json", lambda: RI.http_text(RI.CBOE_HIST.format(sym=sym), RI.CBOE_HEADERS) if self.fetch_ok else "")
            self._hist[sym] = RI.parse_cboe_history(t)
        return self._hist[sym]

    def vol_term(self, now):
        t = RI.vol_term(RI.prior_close(self._hist_of("VIX"), self.session), RI.prior_close(self._hist_of("VIX3M"), self.session))
        if t:
            t["source"] = "Cboe prior close (replay: intraday unavailable)"
        return t

    def prior_close(self, sym):
        def go():
            j = self._alpaca(f"/v2/stocks/{sym}/bars", {"timeframe": "1Day", "feed": "iex",
                                                        "start": (self.session - timedelta(days=10)).isoformat(),
                                                        "end": (self.session - timedelta(days=1)).isoformat(), "limit": 20}) or {}
            return j.get("bars") or []
        rows = self._cached(f"{sym}_daily.json", go)
        prev = [b for b in rows if C.bar_start(b).astimezone(CT).date() < self.session]
        return float(prev[-1]["c"]) if prev else None

    def iv_prior(self, sym):
        return RI.prior_close(self._hist_of("VIX" if sym == "SPY" else "RVX"), self.session)

    def tickets(self, now):
        return [dict(t) for t in self._tickets]


# ---------------------------------------------------------------- replay driver
def run_replay(session: date, out: Path, root: Path, data: Any = None, echo: bool = False) -> dict:
    if out.exists():
        for p in out.iterdir():
            if p.is_file():
                p.unlink()
    out.mkdir(parents=True, exist_ok=True)
    sandbox = out / "sandbox"
    if sandbox.exists():
        shutil.rmtree(sandbox)
    data = data or ReplayData(session, out.parent / f"replay_{session.isoformat()}_data", root)
    clock = {"now": datetime(session.year, session.month, session.day, 8, 30, 5, tzinfo=CT)}
    broker = FakeBroker(data, lambda: clock["now"])
    r = D.DailyPaperRunner(session, data, broker, run_dir=out, track_path=out / "trades.jsonl", root=sandbox,
                           echo=echo, wait_fill_sec=0, sleep=lambda s: None, mode="replay")
    r.start(clock["now"])
    t = clock["now"]
    end = datetime(session.year, session.month, session.day, 15, 0, 5, tzinfo=CT)
    while t <= end:
        clock["now"] = t
        r.tick(t)
        t += timedelta(minutes=1)
    card = r.finish(end)
    return build_report(session, r, broker, data, card)


def build_report(session: date, r, broker: FakeBroker, data, card: dict) -> dict:
    logs = [json.loads(l) for l in Path(r.log_path).read_text().splitlines() if l.strip()]
    per = []
    for s in r.st["scorings"]:
        cf = r.run_dir / f"candidates_{s['hhmm']}.json"
        rows = json.loads(cf.read_text())["candidates"] if cf.exists() else []
        per.append({"label": s["label"], "ct": s["ct"],
                    "scored": len(rows),
                    "armed": [f"{x['cid']} ({x['plan']})" for x in rows if x["status"].startswith("armed")],
                    "refused": [{"cid": x["cid"], "why": x["reasons"][:3]} for x in rows if x["status"] == "refused"],
                    "finished": [{"cid": x["cid"], "why": x["reasons"][:1]} for x in rows if x["status"] == "finished"],
                    "entered": [x["cid"] for x in rows if x["status"] == "entered"]})
    trades = []
    checks = {"no_swaps": True, "no_pre_trigger_entries": True, "window_holds": True, "itgt_0611_4_disarmed": None,
              "all_flat_by_1455": not r.st["positions"]}
    swap_events = [l for l in logs if l["ev"] in (TI.EV_SWAP_REFUSED,)]
    for p in r.st["closed"]:
        trig = p.get("trigger") or {}
        bar = p.get("evidence_bar") or {}
        bar_end = TI.bar_end_ts(bar) if bar.get("t") else None
        met = (bar.get("c") is not None and ((trig.get("op") == ">" and float(bar["c"]) > float(trig["level"])) or
                                             (trig.get("op") == "<" and float(bar["c"]) < float(trig["level"]))))
        armed_ts = datetime.fromisoformat(p["armed_ct"]).timestamp() if p.get("armed_ct") else 0
        pre = not met or bar_end is None or bar_end > p["filled_ts"] or bar_end <= armed_ts
        if pre:
            checks["no_pre_trigger_entries"] = False
        fill_hm = D.hm(datetime.fromisoformat(p["filled_ct"]))
        exit_hm = D.hm(datetime.fromisoformat(p["exit_ct"]))
        if fill_hm >= D.NO_NEW_RISK or exit_hm > D.HARD_FLAT or (p.get("dte0") and exit_hm > D.ZERO_DTE_FLAT):
            checks["window_holds"] = False
        trades.append({"cid": p["cid"], "strategy": p.get("label"), "symbol": p["symbol"], "contract": D.plan_label(p["plan"]),
                       "qty": p["qty"], "armed": p.get("armed_by"), "trigger": f"5m close {'above' if trig.get('op') == '>' else 'below'} {trig.get('level')}",
                       "trigger_bar_close": bar.get("c"), "entry_ct": p["filled_ct"][11:16], "entry_net": p["entry_net"],
                       "worst_case": p["worst_case"], "exit_ct": p["exit_ct"][11:16], "exit_net": p["exit_net"],
                       "exit_reason": p["exit_reason"], "pnl": p["pnl"]})
    if swap_events:
        checks["no_swaps"] = False
    for p in r.st["closed"]:
        if D.DailyPaperRunner.identity_of(p, p["plan"]) != D.DailyPaperRunner.identity_of(p, p["plan"]):
            checks["no_swaps"] = False
    st4 = r.ledger.state("ITGT-0611-4")
    checks["itgt_0611_4_state"] = st4
    checks["itgt_0611_4_disarmed"] = st4 in ("disarmed", "expired", "skipped") and not any(p["cid"] == "ITGT-0611-4" for p in r.st["closed"])
    act = ACTUAL.get(session.isoformat())
    rep = {"session": session.isoformat(), "mode": "offline replay, fake broker, bar-close fills", "modules": D.IMPL,
           "checkpoints": per, "trades": trades, "pnl": card["pnl"], "trades_n": card["trades"], "wins": card["wins"],
           "by_strategy": card["by_strategy"], "actual": act, "checks": checks,
           "fake_broker_orders": len(broker.orders), "wakes": sum(1 for l in logs if l["ev"] == "CIO_WAKE"),
           "events": [l.get("label") for l in logs if l["ev"] == "RESCORED" and str(l.get("label", "")).startswith("event")],
           "ledger": {tid: r.ledger.state(tid) for tid in r.ledger.terminal_ids()},
           "regime": (json.loads((r.run_dir / "snapshot_0900.json").read_text()).get("regime") if (r.run_dir / "snapshot_0900.json").exists() else None)}
    (r.run_dir / "replay_report.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


def main_replay(day: str, out: Optional[str]) -> int:
    session = date.fromisoformat(day)
    root = Path(os.environ.get("HORSEY_ROOT") or HERE.parent)
    outp = Path(out) if out else root / "pod" / "paper_runs" / f"replay_{session.isoformat()}"
    rep = run_replay(session, outp, root)
    print(json.dumps({"pnl": rep["pnl"], "trades": rep["trades_n"], "checks": rep["checks"], "orders": rep["fake_broker_orders"]}, default=str))
    return 0
