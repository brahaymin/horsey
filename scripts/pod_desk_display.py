#!/usr/bin/env python3
"""Display-only Pod Desk snapshot for the dashboard (Dec 11 paper runner).

READ-ONLY over pod/exec_1211 (runner state + log) and today's ticket files.
Writes one sanitized file, pod/pod_desk_today.json, which the vault build picks up.
Never writes, signals or touches the runner, its files, or any order logic.
Output carries only human labels: no OCC symbols, order ids, UUIDs, paths or snake_case.
"""
import json, os, re, glob, sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = os.environ.get("HORSEY_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CT = ZoneInfo("America/Chicago")
EX = os.path.join(ROOT, "pod", "exec_1211")
OUT = os.path.join(ROOT, "pod", "pod_desk_today.json")
SESSION = "2026-12-11"
RUNNER_START = re.compile(r"^runner\d*_start$")
RUNNER_DONE = re.compile(r"^runner\d*_done$")
MON = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

def rj(p):
    try:
        with open(p) as f: return json.load(f)
    except Exception: return None

def occ_words(s):
    m = re.match(r"^([A-Z]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$", str(s or ""))
    if not m: return None
    u, yy, mo, dd, cp, k = m.groups()
    k = int(k) / 1000
    ks = str(int(k)) if k == int(k) else ("%.2f" % k).rstrip("0")
    return f"{u} {MON[int(mo)-1]} {int(dd)} ${ks} {'Put' if cp=='P' else 'Call'}"

def contract_words(t):
    c = str(t.get("contract") or "")
    m = re.match(r"^([A-Z]+)\s+([\d.]+)([CP])\s+exp\s+(\d{4})-(\d{2})-(\d{2})", c)
    if m:
        u, k, cp, y, mo, dd = m.groups()
        return f"{u} {MON[int(mo)-1]} {int(dd)} ${k} {'Put' if cp=='P' else 'Call'}"
    return None

def ct_label(iso):
    if not iso: return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None: d = d.replace(tzinfo=CT)
        d = d.astimezone(CT)
        return d.strftime("%-I:%M %p CT")
    except Exception:
        return None

def money(v):
    try: return "$%.2f" % float(v)
    except Exception: return None

def current_stop(p):
    """Plain-words CURRENT stop for an open position, from the runner state."""
    if not isinstance(p, dict):
        return None
    if str(p.get("stop_policy") or "") == "v2":
        u = p.get("u") or ""
        right = str(p.get("right") or "").upper()
        if not right:
            w = occ_words(p.get("sym")) or ""
            right = "C" if w.endswith("Call") else ("P" if w.endswith("Put") else "")
        parts = []
        if p.get("ustop") is not None and right in ("C", "P"):
            parts.append("5-minute close %s %s %s" % ("below" if right == "C" else "above", u, p.get("ustop")))
        elif p.get("fb_vw") is not None and right in ("C", "P"):
            parts.append("5-minute close %s session VWAP %s" % ("below" if right == "C" else "above", p.get("fb_vw")))
        if p.get("stop") is not None:
            cat = "catastrophe stop " + (money(p.get("stop")) or "—")
            try:
                if p.get("entry"):
                    pct = round((1 - float(p["stop"]) / float(p["entry"])) * 100)
                    if pct > 0:
                        cat += " (-%d%% of entry)" % pct
                    elif float(p["stop"]) >= float(p["entry"]):
                        cat += " (at or above entry)"
            except Exception:
                pass
            parts.append(cat)
        return ("Current stop: " + " + ".join(parts)) if parts else None
    if p.get("stop") is not None:
        return "Current stop: " + (money(p.get("stop")) or "—") + " premium"
    return None

def event_label(ev, ev_map):
    if ev in ev_map:
        return ev_map[ev]
    if str(ev).upper() in ev_map:  # guard events (EXIT_SKIPPED_NOT_LONG, RECON_MISMATCH, RUNNER_KILLED) in any case
        return ev_map[str(ev).upper()]
    if RUNNER_START.match(ev):
        return "Paper runner started"
    if RUNNER_DONE.match(ev):
        return "Paper runner finished"
    return "Runner update"

def exit_status(p):
    try:
        v = float(p.get("pnl"))
        return "Exited (" + ("+" if v >= 0 else "-") + "$%.2f" % abs(v) + ")"
    except Exception:
        return "Exited (P&L —)"

def clean(txt):
    s = str(txt or "").strip()
    if not s:
        return "—"
    s = s.replace("->", "→")
    s = re.sub(r"\b[A-Z]{1,6}\d{6}[CP]\d{8}\b", lambda m: occ_words(m.group(0)) or "—", s)
    s = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "", s, flags=re.I)
    return s

def spec_fields(t):
    mc = re.search(r"[Mm]ax chase\s+(\d+(?:\.\d+)?)", str(t.get("notes") or ""))
    stop = []
    if t.get("premium_stop") is not None: stop.append(money(t["premium_stop"]) + " premium")
    if t.get("underlying_stop") is not None: stop.append("%s %s underlying" % (t.get("symbol"), t["underlying_stop"]))
    tgt = []
    if t.get("target_premium_est") is not None: tgt.append("~" + money(t["target_premium_est"]) + " premium (est.)")
    if t.get("target_underlying") is not None: tgt.append("%s %s underlying" % (t.get("symbol"), t["target_underlying"]))
    ent = (money(t["entry_limit_premium"]) + " limit (est.)") if t.get("entry_limit_premium") is not None else "—"
    return {
        "trigger": clean(t.get("underlying_trigger")),
        "disarm": clean(t.get("invalidation")),
        "entry_chase": ent + " · max chase " + (money(mc.group(1)) if mc else "—"),
        "stop_target": "Stop: " + (" / ".join(stop) or "—") + " · Target: " + (" / ".join(tgt) or "—"),
        "worst_case": money(t.get("worst_case_loss_usd")) or "—",
    }

def main():
    now = datetime.now(CT)
    # latest runner state: highest stateN
    cands = []
    for p in glob.glob(os.path.join(EX, "state*.json")):
        b = os.path.basename(p)
        m = re.match(r"^state(\d*)\.json$", b)
        if m: cands.append((int(m.group(1) or 1), p))
    cands.sort()
    state_path = cands[-1][1] if cands else None
    st = rj(state_path) or {} if state_path else {}
    runner_n = cands[-1][0] if cands else None
    mt = datetime.fromtimestamp(os.path.getmtime(state_path), CT) if state_path else None
    log = []
    try:
        for ln in open(os.path.join(EX, "log.jsonl")):
            ln = ln.strip()
            if ln:
                try: log.append(json.loads(ln))
                except Exception: pass
    except Exception: pass
    # runner finished?
    last_start = max([i for i, e in enumerate(log) if RUNNER_START.match(str(e.get("ev", "")))] or [-1])
    finished = any(RUNNER_DONE.match(str(e.get("ev", ""))) for e in log[last_start+1:]) if last_start >= 0 else False

    tickets = {}
    order = []
    for p in sorted(glob.glob(os.path.join(ROOT, "pod", "intraday_tape_gamma", f"{SESSION}_paper_tickets*.json"))):
        d = rj(p) or {}
        for t in d.get("tickets") or []:
            tid = t.get("ticket_id")
            if not tid or not re.match(r"^ITGT-\d{4}-\d+$", tid): continue
            if tid not in tickets: order.append(tid)
            tickets[tid] = t

    positions = {p.get("tid"): p for p in st.get("positions") or [] if isinstance(p, dict)}
    closed = {p.get("tid"): p for p in st.get("closed") or [] if isinstance(p, dict)}
    done = set(st.get("done") or [])
    tstate = st.get("tstate") or {}
    skips = st.get("skips") or []
    skipped = set()
    for s in skips:
        if isinstance(s, str): skipped.add(s)
        elif isinstance(s, dict) and s.get("tid"): skipped.add(s["tid"])
    triggered = set(e.get("tid") for e in log if e.get("ev") == "triggered" and e.get("tid"))
    submitted = {}
    for e in log:
        if e.get("ev") == "entry_submitted" and e.get("tid"): submitted[e["tid"]] = e
    entered = {}
    for e in log:
        if e.get("ev") == "entered" and e.get("tid"): entered[e["tid"]] = e

    after_window = now.strftime("%Y-%m-%d") > SESSION or (now.strftime("%Y-%m-%d") == SESSION and (now.hour, now.minute) >= (14, 45))

    def exit_label(reason):
        r = str(reason or "")
        if "stop" in r and "time_stop" not in r: return "Stopped", "Premium stop hit" if "premium" in r else "Stop hit"
        if r.startswith("invalidation"): return "Closed", "Invalidated on a 5-minute close"
        if "target" in r: return "Closed", "Target reached"
        if "no_progress" in r: return "Closed", "No-progress time stop"
        if "time_stop" in r: return "Closed", "Hard exit at 2:55 PM CT"
        return "Closed", "Closed"

    rows = []
    for tid in order:
        t = tickets[tid]
        row = {
            "ticket": tid,
            "symbol": t.get("symbol"),
            "contract": contract_words(t) or "Contract pending",
            "side": "Buy to open",
            "qty": t.get("contracts"),
            "fill": None,
        }
        row.update(spec_fields(t))
        note = ""
        if tid in positions:
            p = positions[tid]
            status = "Fallback" if p.get("fallback") else "Triggered / Filled"
            row["qty"] = p.get("qty", row["qty"])
            row["fill"] = f"{money(p.get('entry')) or '—'} at {ct_label(p.get('entry_time')) or '—'}"
            note = "Open position"
            if p.get("fallback"): note = "Open position (afternoon fallback entry)"
            cs = current_stop(p)
            if cs: row["stop_target"] = cs + " · " + row["stop_target"].split(" · Target: ")[0].replace("Stop: ", "Planned stop: ") + " · Target: " + row["stop_target"].split(" · Target: ", 1)[-1]
        elif tid in closed:
            p = closed[tid]
            _, note = exit_label(p.get("exit_reason"))
            status = exit_status(p)
            if p.get("fallback"): note = "Fallback entry · " + note
            row["qty"] = p.get("qty", row["qty"])
            row["fill"] = f"{money(p.get('entry')) or '—'} at {ct_label(p.get('entry_time')) or '—'}"
            if p.get("exit") is not None:
                note += f" · exit {money(p.get('exit'))} at {ct_label(p.get('exit_time')) or '—'}"
            if p.get("pnl") is not None:
                try: note += f" · P&L {'+' if float(p['pnl'])>=0 else '-'}${abs(float(p['pnl'])):.2f}"
                except Exception: pass
        elif tid in entered:
            e = entered[tid]
            status = "Fallback" if e.get("fallback") else "Triggered / Filled"
            row["fill"] = f"{money(e.get('entry')) or '—'} at {ct_label(e.get('entry_time')) or '—'}"
        elif tid in triggered and tid not in done:
            status = "Triggered / Filled"
            note = "Trigger hit · entry not filled yet"
        elif tid in submitted and tid not in done:
            status = "Triggered / Filled"
            note = "Triggered · entry order working, not filled yet"
        elif (tstate.get(tid) or {}).get("dead"):
            status = "Skipped / Disarmed"
            note = "Runner disarmed this setup; no entry"
        elif tid in skipped:
            status = "Skipped / Disarmed"
            note = "Runner skipped this setup"
        elif tid in done:
            status = "Skipped / Disarmed"
            note = "Closed out without a fill"
        elif after_window or finished:
            status = "Skipped / Disarmed"
            note = "Not triggered before the entry window closed"
        else:
            status = "Armed"
            note = "Watching for trigger"
        # fallback swap: runner may have entered a different contract under this ticket id
        src = positions.get(tid) or closed.get(tid)
        if src and src.get("sym"):
            w = occ_words(src.get("sym"))
            if w and w != row["contract"]:
                row["contract"] = w
        row["status"] = status
        row["note"] = note
        rows.append(row)

    # fallback entries created by the runner itself (not in the ticket files)
    for tid, p in list(positions.items()) + list(closed.items()):
        if tid in tickets or not tid: continue
        status = "Fallback" if tid in positions else exit_status(p)
        wc = "—"
        try: wc = money(float(p["entry"]) * 100 * int(p["qty"]))
        except Exception: pass
        rows.append({"ticket": "Afternoon fallback", "symbol": p.get("u"), "contract": occ_words(p.get("sym")) or "Contract pending",
                     "side": "Buy to open", "qty": p.get("qty"), "status": status,
                     "fill": f"{money(p.get('entry')) or '—'} at {ct_label(p.get('entry_time')) or '—'}",
                     "note": "Open position" if tid in positions else "Fallback entry · " + exit_label(p.get("exit_reason"))[1],
                     "trigger": "Afternoon fallback from 1:45 PM CT: contract picked in the direction of price vs session VWAP",
                     "disarm": "5-minute close back through session VWAP; hard exit 2:55 PM CT",
                     "entry_chase": (money(p.get("entry")) or "—") + " filled · max chase —",
                     "stop_target": "Stop: " + (money(p.get("stop")) or "—") + " premium · Target: " + (money(p.get("target_premium")) or "—") + " premium",
                     "worst_case": wc})

    pos_rows = []
    for p in st.get("positions") or []:
        pos_rows.append({"contract": occ_words(p.get("sym")) or "Contract pending", "qty": p.get("qty"),
                         "entry": money(p.get("entry")), "since": ct_label(p.get("entry_time")),
                         "stop": current_stop(p) or money(p.get("stop")) or "—", "ticket": p.get("tid") if str(p.get("tid","")).startswith("ITGT-") else "Afternoon fallback"})
    fill_rows = []
    for e in log:
        ev = e.get("ev")
        if ev == "entered":
            fill_rows.append({"time": ct_label(e.get("entry_time") or e.get("ts_ct")), "action": "Bought to open",
                              "contract": occ_words(e.get("sym")) or "Contract pending", "qty": e.get("qty"), "price": money(e.get("entry")),
                              "ticket": e.get("tid") if str(e.get("tid","")).startswith("ITGT-") else "Afternoon fallback"})
        elif ev == "exited":
            lab = exit_label(e.get("exit_reason"))[0]
            fill_rows.append({"time": ct_label(e.get("exit_time") or e.get("ts_ct")), "action": "Sold to close" + (" (stopped)" if lab == "Stopped" else ""),
                              "contract": occ_words(e.get("sym")) or "Contract pending", "qty": e.get("qty"), "price": money(e.get("exit")),
                              "ticket": e.get("tid") if str(e.get("tid","")).startswith("ITGT-") else "Afternoon fallback"})

    EV_MAP = {
        "runner_start": "Paper runner started",
        "runner2_start": "Paper runner started (tickets 1–3)",
        "runner3_start": "Paper runner started (tickets 1–5, cap 5)",
        "runner2_done": "Paper runner finished",
        "runner3_done": "Paper runner finished",
        "runner4_start": "Paper runner restarted (stop policy v2)",
        "runner4_done": "Paper runner finished",
        "exit_submitted": "Exit order submitted",
        "stop_policy_v2": "Stop policy updated (5-minute close stop + catastrophe stop)",
        "open_positions_migrated_v2": "Open positions moved to new stop policy",
        "tickets_4_5_loaded": "Tickets 4–5 loaded",
        "ticket_disarmed": "Ticket disarmed",
        "ticket_disarmed_history": "Ticket disarmed (earlier close below its level)",
        "ticket_skipped_kill": "Ticket skipped (kill level crossed)",
        "ticket_skipped_history": "Ticket skipped (kill level crossed earlier)",
        "ticket_fallback_only": "Ticket limited to afternoon fallback",
        "triggered": "Trigger hit",
        "entry_submitted": "Entry order submitted",
        "entry_unfilled": "Entry not filled",
        "chase_exceeded": "Entry skipped (price above max chase)",
        "entered": "Filled",
        "exited": "Position closed",
        "trail_to_breakeven": "Stop trailed to breakeven",
        "fallback_entry": "Afternoon fallback entry",
        "fallback_no_contract": "No fallback contract found",
        "entry_blocked_after_1445": "Entry blocked after 2:45 PM CT",
        "entry_blocked_cap": "Entry blocked (daily cap reached)",
        "entry_blocked_duplicate_open": "Entry blocked (contract already open)",
        "no_quote": "No quote available",
        "loop_error": "Runner error (retried)",
        "EXIT_SKIPPED_NOT_LONG": "Exit skipped: no position",
        "RECON_MISMATCH": "Position check mismatch",
        "RUNNER_KILLED": "Runner stopped by kill switch",
        "TICKET_SKIPPED_NO_FIT": "Ticket skipped (does not fit as written)",
        "TICKET_SWAP_REFUSED": "Contract change refused",
        "ENTRY_REFUSED_PRE_TRIGGER": "Entry refused (trigger not met on a closed 5-minute bar)",
        "ENTRY_REFUSED_INTRABAR_TRIGGER": "Entry refused (needs a closed 5-minute bar)",
        "ENTRY_REFUSED_TERMINAL_TICKET": "Entry refused (ticket already finished)",
        "ENTRY_REFUSED_FALLBACK": "Fallback entry refused",
        "TICKET_EXPIRED": "Ticket expired",
        "TICKET_DISARMED": "Ticket disarmed",
        "ENTRY_AUDIT_VIOLATION": "Entry timing check failed",
    }
    activity = []
    for e in log:
        ev = str(e.get("ev") or "")
        lab = event_label(ev, EV_MAP)
        tid = e.get("tid") or e.get("tag")
        det = []
        if tid: det.append(tid if str(tid).startswith("ITGT-") else "Afternoon fallback")
        if e.get("sym") and occ_words(e.get("sym")): det.append(occ_words(e.get("sym")))
        if ev == "tickets_4_5_loaded":
            for a in e.get("added") or []:
                if isinstance(a, dict) and a.get("id"):
                    det.append(f"{a['id']}: {'disarmed at load' if a.get('dead') else 'armed'}")
        if ev in ("ticket_disarmed", "ticket_skipped_kill") and e.get("close") is not None:
            det.append(f"5-minute close {e.get('close')} vs level {e.get('level')}")
        if ev == "triggered" and e.get("close") is not None:
            det.append(f"5-minute close {e.get('close')}")
        if ev == "entered": det.append(f"{e.get('qty')} @ {money(e.get('entry'))}")
        if ev == "exit_submitted":
            det.append("%s contract%s" % (e.get("qty"), "" if e.get("qty") == 1 else "s") + ((" · limit " + money(e.get("limit"))) if e.get("limit") is not None else (" · market" if e.get("type") == "market" else "")))
        if ev == "open_positions_migrated_v2":
            for a in e.get("positions") or []:
                if isinstance(a, dict):
                    bits = [str(a.get("tid") or "")]
                    if a.get("old_stop") is not None: bits.append("previous premium stop " + (money(a.get("old_stop")) or "—"))
                    if a.get("new_catastrophe_stop") is not None: bits.append("catastrophe stop " + (money(a.get("new_catastrophe_stop")) or "—"))
                    if a.get("ustop") is not None: bits.append("structure stop level %s %s" % (a.get("sym") and (occ_words(a.get("sym")) or "").split(" ")[0] or "", a.get("ustop")))
                    det.append(" · ".join(b for b in bits if b.strip()))
        if ev == "stop_policy_v2":
            if e.get("catastrophe_premium_stop"): det.append("Catastrophe stop: " + str(e.get("catastrophe_premium_stop")).replace("-", "−", 1))
            if e.get("primary_exit"): det.append("Primary exit: 5-minute close beyond the ticket's underlying stop")
        if ev == "exited": det.append(f"{e.get('qty')} @ {money(e.get('exit'))} · {exit_label(e.get('exit_reason'))[1]}")
        activity.append({"time": ct_label(e.get("ts_ct")), "event": lab, "detail": " · ".join(str(x) for x in det)})

    # expired Nov 13 entries
    expired = []
    try:
        for ln in open(os.path.join(ROOT, "pod", "ledger", "paper_blotter.jsonl")):
            try: b = json.loads(ln)
            except Exception: continue
            tid = str(b.get("ticket_id") or "")
            if tid.startswith("CARD-20261113"):
                k = b.get("strike"); right = str(b.get("right") or "").lower()
                exp = str(b.get("option_expiration") or "")
                cw = f"{b.get('symbol')} {MON[int(exp[5:7])-1]} {int(exp[8:10])} ${int(k) if float(k)==int(k) else k} {'Put' if right.startswith('p') else 'Call'}" if exp and k is not None else str(b.get("symbol"))
                expired.append({"session": "Nov 13", "contract": cw, "qty": b.get("quantity"), "status": "Expired"})
    except Exception: pass

    age_min = (now - mt).total_seconds() / 60 if mt else None
    in_mkt = now.weekday() < 5 and (8, 30) <= (now.hour, now.minute) < (15, 0)
    out = {
        "session": SESSION,
        "display_only": True,
        "built_ct": now.isoformat(timespec="seconds"),
        "runner": {"label": f"Paper runner {'finished' if finished else 'active'}", "finished": finished,
                   "state_updated_ct": mt.isoformat(timespec="seconds") if mt else None,
                   "state_updated_label": mt.strftime("%-I:%M %p CT") if mt else None,
                   "stale_after_min": 15},
        "tickets": rows,
        "open_positions": pos_rows,
        "fills": fill_rows,
        "activity": activity[-30:],
        "expired": expired,
        "entries_today": st.get("entries"),
    }
    try:
        out["paper_runner"] = paper_runner_section(ROOT, now)
    except Exception as e:
        out["paper_runner"] = {"title": "Daily paper runner", "status": "Unavailable (" + type(e).__name__ + ")"}
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f: json.dump(out, f, indent=1, ensure_ascii=False)
    os.replace(tmp, OUT)
    print(json.dumps({"ok": True, "state": os.path.basename(state_path or ""), "tickets": [(r["ticket"], r["status"]) for r in rows],
                      "updated": out["runner"]["state_updated_label"], "age_min": round(age_min, 1) if age_min is not None else None}))

# ---------------------------------------------------------------- daily paper runner (checkpoint snapshot + candidates)
PR_DIR = os.path.join(ROOT, "pod", "paper_runs")
GRADE_WORDS = {"TRADE": "trade grade", "LEAN": "lean", "NO_EDGE": "no edge"}
STATUS_WORDS = {"armed": "Armed", "refused": "Refused", "finished": "Finished", "entered": "Entered", "pending": "Waiting"}
FACTOR_WORDS = {"breadth_proxy": "breadth", "nyse_tick": "NYSE TICK", "cum_delta": "cumulative delta", "rvol": "relative volume"}


def _day_label(iso):
    try:
        d = datetime.fromisoformat(str(iso)[:10])
        return f"{d.strftime('%a')} {MON[d.month-1]} {d.day}"
    except Exception:
        return None


def _num(v, nd=2):
    try:
        return f"{float(v):,.{nd}f}"
    except Exception:
        return None


def _plain(txt, names):
    s = clean(txt)
    for cid, lab in names.items():
        s = s.replace(cid, lab)
    s = re.sub(r"\b[a-z]+(?:_[a-z0-9]+)+\b", lambda m: m.group(0).replace("_", " "), s)   # no snake_case on screen
    s = re.sub(r"(?:/[\w.-]+){2,}", "", s)                                               # no paths
    s = re.sub(r"\b5m close\b", "5-minute close", s)
    return s.strip()


def _pnl(v):
    try:
        x = float(v)
    except Exception:
        return None
    return ("−" if x < 0 else "+") + "$" + f"{abs(x):,.2f}"


def _when(lbl, iso):
    return _pr_label(lbl) if str(lbl or "").startswith("checkpoint ") else _pr_label(lbl) + " · " + (ct_label(iso) or "")


def _pr_label(lbl):
    s = str(lbl or "")
    m = re.match(r"^checkpoint (\d{1,2}):(\d{2})$", s)
    if m:
        h, mi = int(m.group(1)), m.group(2)
        return f"{(h - 1) % 12 + 1}:{mi} {'AM' if h < 12 else 'PM'} CT checkpoint"
    if s.startswith("event: "):
        return "Event re-score: " + s[7:]
    return s


def _cand_name(c):
    if str(c.get("cid", "")).startswith("ITGT-"):
        return c["cid"]
    return f"{c.get('label') or 'Setup'} · {c.get('symbol') or ''} {'long' if c.get('direction') == 'long' else 'short'}".strip()


def paper_runner_section(root=None, now=None):
    root = root or ROOT
    now = now or datetime.now(CT)
    base = os.path.join(root, "pod", "paper_runs")
    days = sorted(d for d in (os.listdir(base) if os.path.isdir(base) else [])
                  if re.match(r"^\d{4}-\d{2}-\d{2}$", d) and os.path.isdir(os.path.join(base, d)) and d <= now.date().isoformat())
    out = {"title": "Daily paper runner", "paper_only": True}
    today = now.date().isoformat()
    if not days:
        out.update(status=f"No runner session yet ({_day_label(today)})", session_label=_day_label(today))
    else:
        d = days[-1]
        rd = os.path.join(base, d)
        snaps = sorted(glob.glob(os.path.join(rd, "snapshot_*.json")))
        cands = sorted(glob.glob(os.path.join(rd, "candidates_*.json")))
        snap = rj(snaps[-1]) if snaps else None
        cj = rj(cands[-1]) if cands else None
        st = rj(os.path.join(rd, "state.json")) or {}
        out["session_label"] = _day_label(d) + ("" if d == today else " (latest session)")
        out["status"] = "Session in progress" if (d == today and not os.path.exists(os.path.join(rd, "scorecard.json"))) else "Session finished"
        out["checkpoints_done"] = [_pr_label("checkpoint " + str(k)) for k in sorted(st.get("checkpoints_done") or [])] \
            if isinstance(st.get("checkpoints_done"), list) else []
        if snap:
            out.update(_snapshot_rows(snap))
        if cj:
            out["candidates"] = _candidate_rows(cj)
            out["candidates_label"] = _when(cj.get("label"), cj.get("ct"))
        sc = rj(os.path.join(rd, "scorecard.json"))
        if sc:
            out["scorecard"] = {"trades": sc.get("trades_n", sc.get("trades") if isinstance(sc.get("trades"), int) else None),
                                "pnl": _pnl(sc.get("pnl")), "wins": sc.get("wins")}
    rep = sorted(glob.glob(os.path.join(base, "replay_*", "replay_report.json")))
    if rep:
        r = rj(rep[-1]) or {}
        names = {}
        trades = [{"setup": t.get("strategy"), "contract": t.get("contract"), "qty": t.get("qty"),
                   "entry": f"{money(t.get('entry_net'))} at {t.get('entry_ct')} CT", "exit": f"{money(t.get('exit_net'))} at {t.get('exit_ct')} CT",
                   "why_exit": _plain(t.get("exit_reason"), names), "pnl": _pnl(t.get("pnl"))} for t in r.get("trades") or []]
        act = r.get("actual") or {}
        ck = r.get("checks") or {}
        out["replay"] = {"label": f"Offline replay of {_day_label(r.get('session'))} (fake broker, bar-close fills)",
                         "pnl": _pnl(r.get("pnl")), "trades": trades, "actual_pnl": _pnl(act.get("strategy_pnl")),
                         "actual_trades": act.get("trades"),
                         "checks": [{"check": "No contract swaps", "ok": bool(ck.get("no_swaps"))},
                                    {"check": "No entries before a completed trigger bar", "ok": bool(ck.get("no_pre_trigger_entries"))},
                                    {"check": "Entry window and 2:55 PM flat held", "ok": bool(ck.get("window_holds")) and bool(ck.get("all_flat_by_1455", True))},
                                    {"check": "Disarmed ticket never re-armed", "ok": bool(ck.get("itgt_0611_4_disarmed"))}]}
    return out


def _snapshot_rows(snap):
    reg = snap.get("regime") or {}
    g = reg.get("gamma") or {}
    vt = reg.get("vol_term") or {}
    regime = [{"label": "Gamma regime (prior-day SqueezeMetrics)",
               "value": ({"negative": "Negative", "positive": "Positive"}.get(g.get("sign")) or "Unavailable")
                        + (f" · as of {_day_label(g.get('date'))}" if g.get("date") else "")},
              {"label": "VIX vs VIX3M",
               "value": (f"{_num(vt.get('vix'))} / {_num(vt.get('vix3m'))} · " + ("backwardation" if vt.get("state") == "backwardation" else "contango"))
                        if vt.get("vix") and vt.get("vix3m") else "Unavailable"}]
    syms = []
    for sym, c in (snap.get("symbols") or {}).items():
        em = (c.get("expected_move") or {}).get("em")
        eb = c.get("em_bounds") or {}
        w = c.get("walls") or {}
        comp = c.get("composite")
        syms.append({"symbol": sym, "price": _num(c.get("price")),
                     "composite": (f"{comp:+.2f} · {GRADE_WORDS.get(c.get('grade'), 'no edge')}" if isinstance(comp, (int, float)) else "Unavailable"),
                     "trend": "Confirmed" if c.get("trend_confirmed") else "Not confirmed",
                     "expected_move": (f"±{_num(em)} · {_num(eb.get('lower'))} to {_num(eb.get('upper'))}" if em else "Unavailable"),
                     "walls": (" · ".join(x for x in [f"Call wall {_num(w.get('call_wall'), 0)}" if w.get("call_wall") else "",
                                                      f"Put wall {_num(w.get('put_wall'), 0)}" if w.get("put_wall") else ""] if x) or "Unavailable"),
                     "missing_inputs": ", ".join(FACTOR_WORDS.get(u, u.replace("_", " ")) for u in c.get("unavailable") or []) or "None"})
    return {"snapshot_label": _when(snap.get("label"), snap.get("ct")), "regime": regime, "symbols": syms,
            "kill_flag": "Set: no orders" if snap.get("kill_flag") else "Clear"}


def _candidate_rows(cj):
    cs = cj.get("candidates") or []
    names = {c["cid"]: _cand_name(c) for c in cs if c.get("cid")}
    rows = []
    for c in cs:
        t = c.get("trigger") or {}
        trig = (f"5-minute close {'above' if t.get('op') == '>' else 'below'} {_num(t.get('level'))}" if t.get("level") is not None else "No plain price trigger")
        rows.append({"setup": names.get(c.get("cid")) or "Setup", "symbol": c.get("symbol"),
                     "status": STATUS_WORDS.get(c.get("status"), "Waiting"), "plan": _plain(c.get("plan"), names) if c.get("plan") else "—",
                     "trigger": trig, "why": " · ".join(_plain(x, names) for x in (c.get("reasons") or [])) or "Passed every gate",
                     "flags": " · ".join(_plain(x, names) for x in (c.get("flags") or []))})
    return rows


def build():
    main()
    return json.load(open(OUT))

if __name__ == "__main__":
    main()
