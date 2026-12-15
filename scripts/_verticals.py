#!/usr/bin/env python3
"""Paper-only debit verticals: the DEFAULT paper options structure (CIO decision Dec 11 2026, P0 Dec 13/15).

A debit vertical buys a near-ATM option and sells a further-OTM option of the same right and expiry:
  bull_call  buy call K_long, sell call K_short > K_long
  bear_put   buy put  K_long, sell put  K_short < K_long
Defaults: 1-2 trading-day expiry, long leg nearest ATM, short leg further OTM by $3-5 (SPY) or $1-2 (IWM).
Worst case = net debit x qty x 100, which must be <= $550 per ticket (<= $825 for a same-direction SPY+IWM pair).

This module builds specs and Alpaca PAPER order payloads only. It has no network code: the one helper that talks to the
broker (guarded_close_vertical) takes an injected request(method, path, params=None, body=None) bound to the paper host,
exactly like scripts/_reduce_only.py. Never used for live orders.

Alpaca multi-leg schema (docs.alpaca.markets, Create an Order + Options Level 3 Trading, checked Dec 15 2026):
  POST /v2/orders {"order_class": "mleg", "qty": "<units of the strategy>", "type": "limit", "limit_price": "<net>",
                   "time_in_force": "day", "legs": [{"symbol", "ratio_qty", "side", "position_intent"}, ...]}
  limit_price for mleg: POSITIVE = net debit paid, NEGATIVE = net credit received. Top-level "symbol"/"side" are omitted.
  position_intent: buy_to_open / sell_to_open / buy_to_close / sell_to_close. Options TIF: day or gtc. <= 4 legs.
Standard library only.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
ORDERS_PATH = "/v2/orders"
WORST_CASE_CAP = 550.0           # per ticket, USD
PAIR_CAP = 825.0                 # same-direction SPY + IWM pair, USD
MULTIPLIER = 100
DIRECTIONS = ("bull_call", "bear_put")
WIDTHS = {"SPY": (5.0, 4.0, 3.0), "IWM": (2.0, 1.0)}     # preferred first; GR-H1 uses the $5 SPY width
WIDTH_RANGE = {"SPY": (3.0, 5.0), "IWM": (1.0, 2.0)}
DTE_RANGE = (1, 2)               # trading days
EPS = 1e-9

# NYSE full-day closures 2026-2027 (used only to count trading days to expiry).
NYSE_HOLIDAYS = frozenset(date.fromisoformat(d) for d in (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
))

_OCC = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


class Result(dict):
    """Structured outcome: a dict with ok / code / reason (plain English) / detail. Truthy when ok."""
    def __init__(self, ok: bool, code: str = "", reason: str = "", **detail: Any):
        super().__init__(ok=bool(ok), code=code or ("OK" if ok else "REFUSED"), reason=reason, **detail)

    def __bool__(self) -> bool:
        return bool(self.get("ok"))

    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))


# ---------------------------------------------------------------------------------------------------------------- utils
def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _to_date(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    if re.fullmatch(r"\d{6}", s):
        return date(2000 + int(s[:2]), int(s[2:4]), int(s[4:6]))
    return date.fromisoformat(s[:10])


def occ_symbol(symbol: str, expiry: Any, right: str, strike: float) -> str:
    d = _to_date(expiry)
    r = right.upper()[0]
    if r not in "CP":
        raise ValueError("right must be C or P")
    k = int(round(float(strike) * 1000))
    return f"{symbol.upper()}{d:%y%m%d}{r}{k:08d}"


def parse_occ(sym: Any) -> Optional[dict]:
    m = _OCC.match(str(sym or "").strip().upper())
    if not m:
        return None
    return {"underlying": m.group(1), "expiry": date(2000 + int(m.group(2)), int(m.group(3)), int(m.group(4))),
            "right": m.group(5), "strike": int(m.group(6)) / 1000.0}


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NYSE_HOLIDAYS


def trading_dte(today: Any, expiry: Any) -> int:
    """Trading sessions from today's close to the expiry close (0 = expires today; Fri->Mon = 1; past = -1)."""
    t, e = _to_date(today), _to_date(expiry)
    if e <= t:
        return 0 if e == t else -1
    n, d = 0, t
    while d < e:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n


def quote_of(q: Any) -> Dict[str, Optional[float]]:
    """Normalise a quote: {'bid','ask'} / {'bp','ap'} / Alpaca snapshot {'latestQuote': {'bp','ap'}}. mid = None if unusable."""
    q = q if isinstance(q, dict) else {}
    lq = q.get("latestQuote")
    src = lq if isinstance(lq, dict) else q
    bid = _f(src.get("bid", src.get("bp")))
    ask = _f(src.get("ask", src.get("ap")))
    mid = None
    if bid is not None and ask is not None and bid > 0 and ask > 0 and ask >= bid:
        mid = (bid + ask) / 2.0
    return {"bid": bid, "ask": ask, "mid": mid}


def _round_cents(x: float) -> float:
    return math.floor(x * 100 + 0.5 + EPS) / 100.0


def symbol_of(spec: dict) -> str:
    """Underlying of a ticket/spec (from underlying, symbol, an OCC field, or the first leg)."""
    s = str(spec.get("underlying") or spec.get("u") or spec.get("symbol") or "").upper()
    if not s:
        legs = spec.get("legs") or [{}]
        s = str(spec.get("occ_symbol") or spec.get("occ") or (legs[0] or {}).get("occ") or "").upper()
    p = parse_occ(s)
    return p["underlying"] if p else s


# ---------------------------------------------------------------------------------------------------------------- pricing
def net_mid(long_quote: Any, short_quote: Any = None) -> Optional[float]:
    """Net debit at the mid (long mid - short mid), rounded to the cent. Accepts two quotes, or one vertical spec.
    None when either leg has no usable two-sided quote (fail closed)."""
    if short_quote is None and isinstance(long_quote, dict) and "leg_quotes" in long_quote:
        lq = long_quote["leg_quotes"]
        long_quote, short_quote = lq.get("long"), lq.get("short")
    a, b = quote_of(long_quote), quote_of(short_quote)
    if a["mid"] is None or b["mid"] is None:
        return None
    return _round_cents(a["mid"] - b["mid"])


def natural_debit(long_quote: Any, short_quote: Any) -> Optional[float]:
    """What it costs to cross both spreads: long ask - short bid."""
    a, b = quote_of(long_quote), quote_of(short_quote)
    if a["ask"] is None or b["bid"] is None:
        return None
    return _round_cents(a["ask"] - b["bid"])


def worst_case(net_debit: Any, qty: Any) -> float:
    """Max loss of a debit vertical held to expiry: net debit x qty x 100 (USD)."""
    d, q = _f(net_debit), _f(qty)
    if d is None or q is None:
        raise ValueError("net_debit and qty must be numbers")
    return round(max(d, 0.0) * max(q, 0.0) * MULTIPLIER, 2)


def size_vertical(net_debit: Any, cap: float = WORST_CASE_CAP, max_qty: Optional[int] = None) -> int:
    """Largest whole qty whose worst case stays <= cap. 0 means skip the ticket (even 1 spread exceeds the cap, or the
    debit is missing/invalid). Sizing never rounds up."""
    d = _f(net_debit)
    if d is None or d <= 0 or cap <= 0:
        return 0
    n = int(math.floor(cap / (d * MULTIPLIER) + EPS))
    while n > 0 and worst_case(d, n) > cap + EPS:
        n -= 1
    if max_qty is not None:
        n = min(n, max(int(max_qty), 0))
    return max(n, 0)


def breakeven(spec: dict) -> Optional[float]:
    """Underlying price where the vertical breaks even at expiry (mid debit)."""
    d = _f(spec.get("net_debit"))
    k = _f((spec.get("long") or {}).get("strike"))
    if d is None or k is None:
        return None
    return round(k + d, 4) if spec.get("direction") == "bull_call" else round(k - d, 4)


def breakeven_move(spec: dict, spot: Any) -> Optional[float]:
    """Favourable underlying move ($) needed to reach breakeven at expiry (0 if already past it)."""
    be, s = breakeven(spec), _f(spot)
    if be is None or s is None:
        return None
    mv = (be - s) if spec.get("direction") == "bull_call" else (s - be)
    return round(max(mv, 0.0), 4)


# ---------------------------------------------------------------------------------------------------------------- build
def build_vertical(symbol: str, direction: str, expiry: Any, long_strike: Any, short_strike: Any, qty: Any,
                   quotes: Optional[dict] = None, *, ticket_id: Optional[str] = None,
                   cap: float = WORST_CASE_CAP) -> dict:
    """Return a vertical spec (a dict; spec['ok'] False with plain-English spec['reasons'] when it must not trade).

    quotes: {occ: quote} where a quote is {'bid','ask'}, {'bp','ap'} or an Alpaca option snapshot.
    The identity keys (underlying, structure, direction, expiry, right, legs) are what the ticket-integrity rules
    compare, so a vertical can never be swapped into a single leg or different strikes."""
    sym = str(symbol or "").upper()
    reasons: List[str] = []
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    right = "C" if direction == "bull_call" else "P"
    exp = _to_date(expiry)
    kl, ks = float(long_strike), float(short_strike)
    width = round(abs(ks - kl), 4)
    if direction == "bull_call" and not ks > kl:
        reasons.append("A bull call spread sells the higher strike; the short strike must be above the long strike.")
    if direction == "bear_put" and not ks < kl:
        reasons.append("A bear put spread sells the lower strike; the short strike must be below the long strike.")
    rng = WIDTH_RANGE.get(sym)
    if rng is None:
        reasons.append(f"{sym or 'This symbol'} is not in the paper vertical universe (SPY, IWM).")
    elif not (rng[0] - EPS <= width <= rng[1] + EPS):
        reasons.append(f"Spread width ${width:g} is outside the ${rng[0]:g}-{rng[1]:g} range for {sym}.")
    q = qty if isinstance(qty, int) and not isinstance(qty, bool) else None
    if q is None or q < 1:
        reasons.append("Quantity must be a whole number of spreads, at least 1.")
    long_occ, short_occ = occ_symbol(sym or "X", exp, right, kl), occ_symbol(sym or "X", exp, right, ks)
    quotes = quotes or {}
    lq, sq = quote_of(quotes.get(long_occ)), quote_of(quotes.get(short_occ))
    nd = net_mid(lq, sq)
    nat = natural_debit(lq, sq)
    if nd is None:
        reasons.append("No usable two-sided quote on both legs, so the net mid is unknown.")
    elif nd <= 0:
        reasons.append("The spread does not price as a debit at the mid.")
    elif width and nd >= width - EPS:
        reasons.append("The net debit is at or above the spread width, so the trade cannot make money.")
    wc = worst_case(nd, q) if (nd is not None and q) else None
    if wc is not None and wc > cap + EPS:
        reasons.append(f"Worst case ${wc:,.0f} is above the ${cap:,.0f} per-ticket cap.")
    spec = {
        "ok": not reasons, "reasons": reasons,
        "structure": "vertical", "direction": direction, "underlying": sym, "expiry": exp.isoformat(), "right": right,
        "legs": [{"occ": long_occ, "side": "long", "ratio": 1}, {"occ": short_occ, "side": "short", "ratio": 1}],
        "long": {"occ": long_occ, "strike": kl, **lq}, "short": {"occ": short_occ, "strike": ks, **sq},
        "leg_quotes": {"long": lq, "short": sq},
        "width": width, "qty": q, "net_debit": nd, "natural_debit": nat,
        "max_value": width, "worst_case": wc,
        "max_gain": (round((width - nd) * q * MULTIPLIER, 2) if (nd is not None and q) else None),
        "paper_only": True,
    }
    spec["breakeven"] = breakeven(spec)
    if ticket_id:
        spec["ticket_id"] = str(ticket_id)
    return spec


def _chain_contracts(chain: Any) -> List[dict]:
    """chain: {occ: quote/snapshot} (or {'snapshots': {...}}) or an iterable of OCC strings / dicts with 'symbol'."""
    items: List[Tuple[str, Any]] = []
    if isinstance(chain, dict):
        snaps = chain.get("snapshots") if isinstance(chain.get("snapshots"), dict) else chain
        items = list(snaps.items())
    else:
        for c in chain or []:
            if isinstance(c, str):
                items.append((c, None))
            elif isinstance(c, dict) and c.get("symbol"):
                items.append((c["symbol"], c))
    out = []
    for occ, q in items:
        p = parse_occ(occ)
        if p:
            p["occ"] = str(occ).upper()
            p["quote"] = quote_of(q) if q is not None else None
            out.append(p)
    return out


def _atm(ks: List[float], spot: float, right: str) -> float:
    """Nearest listed strike; a tie goes to the in-the-money side (lower for calls, higher for puts)."""
    return min(ks, key=lambda k: (round(abs(k - spot), 6), k if right == "C" else -k))


def default_strikes(symbol: str, direction: str, spot: Any, chain: Any, *, today: Any = None) -> Result:
    """Pick the default 1-2 trading-day debit vertical from a listed chain.
    Long leg: the listed strike nearest spot. Short leg: further OTM by the widest listed width in the symbol's
    preference list (SPY $5, $4, $3; IWM $2, $1). When the chain carries quotes, both legs need a usable two-sided quote.
    Returns a Result with expiry, dte, long_strike, short_strike, width (ok False + reason when nothing fits)."""
    sym = str(symbol or "").upper()
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    s = _f(spot)
    if sym not in WIDTHS:
        return Result(False, "NOT_IN_UNIVERSE", f"{sym or 'This symbol'} is not in the paper vertical universe (SPY, IWM).")
    if s is None or s <= 0:
        return Result(False, "NO_SPOT", "No underlying price, so the at-the-money strike is unknown.")
    td = _to_date(today) if today is not None else datetime.now(CT).date()
    right = "C" if direction == "bull_call" else "P"
    cons = [c for c in _chain_contracts(chain) if c["underlying"] == sym and c["right"] == right]
    by_exp: Dict[date, Dict[float, dict]] = {}
    for c in cons:
        n = trading_dte(td, c["expiry"])
        if DTE_RANGE[0] <= n <= DTE_RANGE[1]:
            by_exp.setdefault(c["expiry"], {})[c["strike"]] = c
    if not by_exp:
        return Result(False, "NO_EXPIRY", f"No {sym} expiry 1-2 trading days out is listed in the chain.")
    tried = []
    for exp in sorted(by_exp):
        strikes = by_exp[exp]

        def usable(c):
            return c["quote"] is None or c["quote"]["mid"] is not None
        ks = sorted(k for k, c in strikes.items() if usable(c))
        if not ks:
            tried.append(f"{exp}: no quoted strikes")
            continue
        kl = _atm(ks, s, right)
        for w in WIDTHS[sym]:
            kshort = round(kl + w, 4) if right == "C" else round(kl - w, 4)
            c = strikes.get(kshort)
            if c is not None and usable(c):
                return Result(True, "OK",
                              f"{sym} {exp.isoformat()} {kl:g}/{kshort:g} {'call' if right == 'C' else 'put'} debit spread, ${w:g} wide.",
                              symbol=sym, direction=direction, expiry=exp.isoformat(), dte=trading_dte(td, exp),
                              long_strike=kl, short_strike=kshort, width=w, right=right)
        tried.append(f"{exp}: no quoted short strike {'/'.join('%g' % w for w in WIDTHS[sym])} dollars beyond {kl:g}")
    return Result(False, "NO_SHORT_STRIKE", "No listed short strike at the allowed width: " + "; ".join(tried) + ".")


def gr_h1(spot: Any, chain: Any, qty: int = 1, *, today: Any = None, ticket_id: str = "GR-H1") -> dict:
    """GR-H1: SPY 1DTE ATM / -$5 put debit spread (bear_put), built from the listed chain and its quotes."""
    s = _f(spot)
    td = _to_date(today) if today is not None else datetime.now(CT).date()
    cons = [c for c in _chain_contracts(chain)
            if c["underlying"] == "SPY" and c["right"] == "P" and trading_dte(td, c["expiry"]) == 1]
    if s is None or not cons:
        return {"ok": False, "reasons": ["GR-H1 needs a SPY spot price and a listed 1DTE put chain."], "ticket_id": ticket_id}
    exp = min(c["expiry"] for c in cons)
    ks = sorted({c["strike"] for c in cons if c["expiry"] == exp})
    kl = _atm(ks, s, "P")
    quotes = {c["occ"]: (c["quote"] or {}) for c in cons}
    return build_vertical("SPY", "bear_put", exp, kl, kl - 5.0, qty, quotes, ticket_id=ticket_id)


# ---------------------------------------------------------------------------------------------------------------- caps
def _ticket_wc(t: dict) -> Optional[float]:
    wc = _f(t.get("worst_case"))
    if wc is None and t.get("net_debit") is not None and t.get("qty") is not None:
        wc = worst_case(t["net_debit"], t["qty"])
    return wc


def bias(t: dict) -> Optional[str]:
    """'bull' / 'bear' view of a ticket (vertical direction, single-leg right, or stated direction)."""
    d = str(t.get("direction") or "").lower()
    if d in ("bull_call", "bull", "bullish", "call"):
        return "bull"
    if d in ("bear_put", "bear", "bearish", "put"):
        return "bear"
    r = str(t.get("right") or t.get("option_type") or "").upper()[:1]
    if not r:
        p = parse_occ(t.get("occ_symbol") or t.get("occ") or t.get("symbol"))
        r = p["right"] if p else ""
    if r in ("C", "P"):
        return "bull" if r == "C" else "bear"
    if d in ("long", "short"):
        return "bull" if d == "long" else "bear"
    return None


def pair_cap_ok(tickets: Iterable[dict], cap: float = WORST_CASE_CAP, pair_cap: float = PAIR_CAP) -> Result:
    """Every ticket <= $550 worst case; a same-direction SPY + IWM pair <= $825 combined. A second same-direction
    ticket on the same underlying is refused too (one expression per view). Unknown worst case fails closed."""
    ts = [t for t in (tickets or []) if t]
    total = 0.0
    for t in ts:
        wc = _ticket_wc(t)
        if wc is None:
            return Result(False, "WORST_CASE_UNKNOWN", f"Worst case unknown for {t.get('ticket_id') or symbol_of(t) or 'a ticket'}; refused.")
        if wc > cap + EPS:
            return Result(False, "TICKET_CAP", f"{t.get('ticket_id') or symbol_of(t)} worst case ${wc:,.0f} is above the ${cap:,.0f} cap.", worst_case=wc)
        total += wc
    groups: Dict[str, List[dict]] = {}
    for t in ts:
        groups.setdefault(bias(t) or "?", []).append(t)
    for b, g in groups.items():
        syms = [symbol_of(t) for t in g]
        if len(set(syms)) < len(syms):
            return Result(False, "SAME_VIEW_TWICE", "Two same-direction tickets on the same underlying; one expression per view.")
        if b != "?" and set(syms) >= {"SPY", "IWM"}:
            s = sum(_ticket_wc(t) or 0.0 for t in g if symbol_of(t) in ("SPY", "IWM"))
            if s > pair_cap + EPS:
                return Result(False, "PAIR_CAP", f"Same-direction SPY + IWM pair worst case ${s:,.0f} is above the ${pair_cap:,.0f} pair cap.", pair_total=round(s, 2))
    return Result(True, "OK", f"Within caps: total worst case ${total:,.0f}.", total=round(total, 2))


# ---------------------------------------------------------------------------------------------------------------- payloads
def _coid(spec: dict, suffix: str) -> Optional[str]:
    tid = spec.get("ticket_id") or spec.get("client_order_id")
    if not tid:
        return None
    s = re.sub(r"[^A-Za-z0-9._-]", "-", str(tid))
    return (s[: 48 - len(suffix) - 1] + "-" + suffix)[:48]


def mleg_order_payload(spec: dict, limit_price: Any, *, time_in_force: str = "day") -> dict:
    """POST /v2/orders body (PAPER) that opens the vertical: buy_to_open the long leg, sell_to_open the short leg, net
    limit = positive debit (normally the net mid). Raises ValueError for anything that is not a valid paper vertical."""
    if spec.get("structure") != "vertical" or spec.get("direction") not in DIRECTIONS:
        raise ValueError("spec is not a vertical")
    if not spec.get("ok", True):
        raise ValueError("vertical spec failed its checks: " + "; ".join(spec.get("reasons") or []))
    qty = spec.get("qty")
    if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
        raise ValueError("qty must be a positive int")
    lp = _f(limit_price)
    if lp is None or lp <= 0:
        raise ValueError("an opening debit vertical needs a positive net limit (debit)")
    lp = _round_cents(lp)
    w = _f(spec.get("width"))
    if w is not None and lp >= w - EPS:
        raise ValueError("net limit is at or above the spread width")
    if worst_case(lp, qty) > WORST_CASE_CAP + EPS:
        raise ValueError(f"worst case at the limit {worst_case(lp, qty):,.0f} USD exceeds {WORST_CASE_CAP:,.0f} USD")
    if time_in_force not in ("day", "gtc"):
        raise ValueError("options time_in_force must be day or gtc")
    long_occ = next(l["occ"] for l in spec["legs"] if l["side"] == "long")
    short_occ = next(l["occ"] for l in spec["legs"] if l["side"] == "short")
    body = {
        "order_class": "mleg", "qty": str(qty), "type": "limit", "limit_price": f"{lp:.2f}", "time_in_force": time_in_force,
        "legs": [
            {"symbol": long_occ, "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_open"},
            {"symbol": short_occ, "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_open"},
        ],
    }
    c = _coid(spec, "open")
    if c:
        body["client_order_id"] = c
    return body


def plan_close(position: dict, limit_price: Any = None) -> Result:
    """Reduce-only sizing for closing a vertical (both legs in ONE mleg order), _reduce_only semantics:
    qty = min(intended, live long qty - working sells on it, live short qty - working buys on it).
    position: {'legs': [{'occ','side':'long'|'short'}], 'qty': intended, 'live': {occ: signed broker qty},
               'pending': {occ: working closing qty} (optional), 'ticket_id' (optional)}.
    'live' must come from a fresh broker read; a missing leg counts as flat. Nothing closable -> ok False, no payload."""
    legs = position.get("legs") or []
    lo = next((l for l in legs if l.get("side") == "long"), None)
    sh = next((l for l in legs if l.get("side") == "short"), None)
    if not lo or not sh or len(legs) != 2:
        return Result(False, "NOT_A_VERTICAL", "Close refused: the position is not a two-leg vertical.")
    live = position.get("live")
    if not isinstance(live, dict):
        return Result(False, "BROKER_READ_MISSING", "Close held: no fresh broker position read (fail closed).")
    pend = position.get("pending") or {}
    intended = _f(position.get("qty"))
    if intended is None or intended <= 0:
        return Result(False, "NOTHING_INTENDED", "Close skipped: intended quantity is zero.")
    lq = _f(live.get(lo["occ"])) or 0.0
    sq = _f(live.get(sh["occ"])) or 0.0
    long_closable = max(lq, 0.0) - (_f(pend.get(lo["occ"])) or 0.0)       # sell_to_close needs a long
    short_closable = max(-sq, 0.0) - (_f(pend.get(sh["occ"])) or 0.0)     # buy_to_close needs a short
    n = int(math.floor(min(intended, long_closable, short_closable) + EPS))
    detail = {"intended": intended, "live_long": lq, "live_short": sq, "long_closable": long_closable,
              "short_closable": short_closable}
    if n <= 0:
        if long_closable <= EPS and short_closable <= EPS:
            return Result(False, "NOT_OPEN", "Close skipped: no open spread left at the broker.", qty=0, **detail)
        return Result(False, "LEGS_UNMATCHED",
                      "Close held: the two legs are not both open at the broker; nothing sent, review by hand.", qty=0, **detail)
    lp = _f(limit_price)
    body: Dict[str, Any] = {"order_class": "mleg", "qty": str(n)}
    if lp is None:
        body["type"] = "market"
    else:
        body["type"] = "limit"
        body["limit_price"] = f"{-abs(_round_cents(lp)):.2f}"     # closing a debit spread receives a credit (negative)
    body["time_in_force"] = "day"
    body["legs"] = [
        {"symbol": lo["occ"], "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_close"},
        {"symbol": sh["occ"], "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_close"},
    ]
    c = position.get("exit_client_order_id") or _coid(position, "close")
    if c:
        body["client_order_id"] = str(c)[:48]
    reduced = n < intended - EPS
    return Result(True, "CLOSE_REDUCED" if reduced else "CLOSE",
                  "Close size reduced to the live broker position." if reduced else "Close both legs together.",
                  qty=n, payload=body, **detail)


def close_payload(position: dict, limit_price: Any = None) -> Optional[dict]:
    """The mleg POST body that closes both legs together, reduce-only (never more than held), or None when nothing
    may be sent. limit_price is the net CREDIT wanted (sent as a negative mleg limit); None sends a market mleg."""
    p = plan_close(position, limit_price if limit_price is not None else position.get("limit_price"))
    return p.get("payload") if p else None


# ---------------------------------------------------------------------------------------------------------------- broker (injected, paper)
def working_close_qty(orders: List[dict], occ: str, side: str) -> float:
    """Unfilled closing quantity working on one leg, in simple orders and inside mleg parents' legs."""
    tot = 0.0
    for o in orders or []:
        if not isinstance(o, dict):
            continue
        if str(o.get("order_class") or "").lower() == "mleg" or o.get("legs"):
            pq = (_f(o.get("qty")) or 0.0) - (_f(o.get("filled_qty")) or 0.0)
            for lg in o.get("legs") or []:
                if lg.get("symbol") == occ and str(lg.get("side") or "").lower() == side:
                    tot += max(pq * (_f(lg.get("ratio_qty")) or 1.0), 0.0)
        elif o.get("symbol") == occ and str(o.get("side") or "").lower() == side:
            tot += max((_f(o.get("qty")) or 0.0) - (_f(o.get("filled_qty")) or 0.0), 0.0)
    return tot


def _load_ro():
    import importlib.util
    import sys
    from pathlib import Path
    if "_reduce_only" in sys.modules:
        return sys.modules["_reduce_only"]
    sp = importlib.util.spec_from_file_location("_reduce_only", str(Path(__file__).resolve().parent / "_reduce_only.py"))
    ro = importlib.util.module_from_spec(sp)
    sys.modules["_reduce_only"] = ro
    sp.loader.exec_module(ro)
    return ro


def guarded_close_vertical(request: Callable[..., Any], position: dict, *, limit_price: Any = None,
                           log: Optional[Callable[..., Any]] = None, run_dirs: Iterable[Any] = (),
                           root: Any = None, ro: Any = None) -> Result:
    """Reduce-only two-leg close through the injected PAPER request. Kill flag set -> nothing sent. Broker read fails ->
    nothing sent (retry next loop). Sizes from a fresh positions + open-orders read. Result carries 'action':
    sent / killed / broker_read_failed / not_sent."""
    ro = ro or _load_ro()

    def _log(ev, **kw):
        if log:
            try:
                log(ev, **kw)
            except Exception:
                pass
    k = ro.is_killed(run_dirs, root)
    if k:
        _log("EXIT_SKIPPED_KILLED", flag=k.get("path"))
        return Result(False, "KILLED", "Close held: the runner kill switch is on; no orders placed.", action="killed")
    try:
        live = ro.read_positions(request)
        rows = request("GET", ORDERS_PATH, params={"status": "open", "limit": 500, "nested": "true"})
        if not isinstance(rows, list):
            raise RuntimeError("open-orders read returned a non-list")
    except Exception as e:
        _log("EXIT_SKIPPED_BROKER_READ_FAILED", err=str(e)[:200])
        return Result(False, "BROKER_READ_FAILED", "Close held: broker position could not be read; will retry.",
                      action="broker_read_failed")
    legs = position.get("legs") or []
    pend = {l["occ"]: working_close_qty(rows, l["occ"], "sell" if l.get("side") == "long" else "buy") for l in legs}
    plan = plan_close({**position, "live": {l["occ"]: live.get(l["occ"], 0.0) for l in legs}, "pending": pend}, limit_price)
    if not plan:
        _log("EXIT_SKIPPED_NOT_LONG" if plan.get("code") == "NOT_OPEN" else "EXIT_HELD_" + str(plan.get("code")),
             reason=plan.get("reason"))
        extra = {k2: v for k2, v in plan.items() if k2 not in ("ok", "code", "reason")}
        return Result(False, plan.get("code"), plan.get("reason"), action="not_sent", **extra)
    if plan.get("code") == "CLOSE_REDUCED":
        _log("EXIT_QTY_REDUCED", qty=plan["qty"], intended=plan.get("intended"))
    resp = request("POST", ORDERS_PATH, body=plan["payload"])
    return Result(True, plan["code"], plan["reason"], action="sent", qty=plan["qty"], payload=plan["payload"], response=resp)


def paper_endpoint() -> str:
    """The only host these payloads are meant for."""
    return PAPER_BASE_URL + ORDERS_PATH
