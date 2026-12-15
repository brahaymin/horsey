#!/usr/bin/env python3
"""Fill logging for paper option tickets (CIO P0 Dec 13/15 2026): bid, ask, mid, IV and Greeks per leg and net at
every fill, plus a MAE/MFE tracker. Standard library only (math), no network, no orders.

IV / Greeks source, per leg:
  1. Alpaca option snapshot fields when present ('impliedVolatility', 'greeks': delta/gamma/theta/vega/rho).
     Alpaca computes them with Black-Scholes (gopriceoptions) and has none for 0DTE contracts.
  2. Otherwise Black-Scholes here: IV backed out of the leg mid, Greeks from that IV. Time convention matches Alpaca:
     calendar time to the 15:00 CT expiry close / 365 days. r = 0, no dividends (stated in each row as 'model').
IV is stored as a fraction (0.18 = 18%), like Alpaca. theta is per calendar day, vega per 1 vol point (0.01).
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))

EXPIRY_CLOSE_CT = time(15, 0)
YEAR_DAYS = 365.0
MULTIPLIER = 100
MODEL = "black_scholes_r0_cal365"
_GREEKS = ("delta", "gamma", "theta", "vega", "rho")


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def years_to_expiry(now: datetime, expiry: Any) -> float:
    """Calendar years from now to the expiry's 15:00 CT close (Alpaca-style /365, but continuous)."""
    e = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry)[:10])
    now = now.astimezone(CT) if now.tzinfo else now.replace(tzinfo=CT)
    end = datetime.combine(e, EXPIRY_CLOSE_CT, tzinfo=CT)
    return max((end - now).total_seconds(), 0.0) / (YEAR_DAYS * 86400.0)


def bs_price(S: float, K: float, T: float, sigma: float, call: bool, r: float = 0.0) -> float:
    if T <= 1e-12 or sigma <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    v = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / v
    d2 = d1 - v
    if call:
        return S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1)


def bs_greeks(S: float, K: float, T: float, sigma: float, call: bool, r: float = 0.0) -> Dict[str, float]:
    """delta, gamma, theta (per calendar day), vega (per 1 vol point), rho (per 1% rate)."""
    if T <= 1e-12 or sigma <= 0:
        itm = (S > K) if call else (S < K)
        return {"delta": (1.0 if call else -1.0) if itm else 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0, "rho": 0.0}
    v = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / v
    d2 = d1 - v
    disc = math.exp(-r * T)
    gamma = _npdf(d1) / (S * v)
    vega = S * _npdf(d1) * math.sqrt(T) / 100.0
    if call:
        delta = _ncdf(d1)
        theta = (-S * _npdf(d1) * sigma / (2 * math.sqrt(T)) - r * K * disc * _ncdf(d2)) / YEAR_DAYS
        rho = K * T * disc * _ncdf(d2) / 100.0
    else:
        delta = _ncdf(d1) - 1.0
        theta = (-S * _npdf(d1) * sigma / (2 * math.sqrt(T)) + r * K * disc * _ncdf(-d2)) / YEAR_DAYS
        rho = -K * T * disc * _ncdf(-d2) / 100.0
    return {"delta": delta, "gamma": gamma, "theta": theta, "vega": vega, "rho": rho}


def implied_vol(price: float, S: float, K: float, T: float, call: bool, r: float = 0.0) -> Optional[float]:
    """IV (fraction) by bisection on [0.001, 5.0]; None at/below intrinsic or when T is zero."""
    if T <= 1e-12 or price is None or price <= 0:
        return None
    intrinsic = max(S - K * math.exp(-r * T), 0.0) if call else max(K * math.exp(-r * T) - S, 0.0)
    if price <= intrinsic + 1e-9:
        return None
    lo, hi = 1e-3, 5.0
    if bs_price(S, K, T, hi, call, r) < price:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if bs_price(S, K, T, mid, call, r) > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def _parse_occ(sym: str) -> Optional[dict]:
    s = str(sym or "").upper()
    if len(s) < 16:
        return None
    try:
        i = len(s) - 15
        return {"underlying": s[:i], "expiry": date(2000 + int(s[i:i + 2]), int(s[i + 2:i + 4]), int(s[i + 4:i + 6])),
                "right": s[i + 6], "strike": int(s[i + 7:]) / 1000.0}
    except ValueError:
        return None


def leg_metrics(leg: dict, *, spot: Optional[float], now: datetime, r: float = 0.0) -> Dict[str, Any]:
    """One leg: {'occ', 'side': long|short, 'ratio', bid/ask or bp/ap or an Alpaca snapshot ('latestQuote',
    'impliedVolatility', 'greeks')}. Returns bid, ask, mid, iv, greeks and their source."""
    q = leg.get("latestQuote") if isinstance(leg.get("latestQuote"), dict) else leg
    bid, ask = _f(q.get("bid", q.get("bp"))), _f(q.get("ask", q.get("ap")))
    mid = (bid + ask) / 2.0 if (bid is not None and ask is not None and ask >= bid and ask > 0) else None
    occ = leg.get("occ") or leg.get("symbol")
    p = _parse_occ(occ) or {}
    out: Dict[str, Any] = {"occ": occ, "side": leg.get("side", "long"), "ratio": int(leg.get("ratio") or 1),
                           "bid": bid, "ask": ask, "mid": None if mid is None else round(mid, 4)}
    iv = _f(leg.get("impliedVolatility", leg.get("iv")))
    g = leg.get("greeks") if isinstance(leg.get("greeks"), dict) else None
    if iv is not None and iv > 0 and g and all(_f(g.get(k)) is not None for k in ("delta", "gamma", "theta", "vega")):
        out.update(iv=iv, greeks={k: _f(g.get(k)) for k in _GREEKS if _f(g.get(k)) is not None}, source="alpaca")
        return out
    S = _f(spot)
    if S and p and mid is not None:
        T = years_to_expiry(now, p["expiry"])
        call = p["right"] == "C"
        biv = iv if (iv is not None and iv > 0) else implied_vol(mid, S, p["strike"], T, call, r)
        if biv is not None:
            out.update(iv=biv, greeks=bs_greeks(S, p["strike"], T, biv, call, r), source="bs_fallback", model=MODEL,
                       t_years=T)
            return out
    out.update(iv=iv, greeks=None, source="unavailable")
    return out


def net_metrics(legs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Net of the legs (long +, short -): bid = what selling the package gets (long bids - short asks), ask = what
    buying it costs (long asks - short bids), mid, Greeks summed with sign x ratio, IV per side."""
    def sgn(l):
        return (1 if l["side"] == "long" else -1) * l.get("ratio", 1)
    net: Dict[str, Any] = {}
    try:
        net["bid"] = round(sum((l["bid"] if sgn(l) > 0 else l["ask"]) * sgn(l) for l in legs), 4)
        net["ask"] = round(sum((l["ask"] if sgn(l) > 0 else l["bid"]) * sgn(l) for l in legs), 4)
    except TypeError:
        net["bid"] = net["ask"] = None
    net["mid"] = round(sum(l["mid"] * sgn(l) for l in legs), 4) if all(l.get("mid") is not None for l in legs) else None
    if all(l.get("greeks") for l in legs):
        net["greeks"] = {k: round(sum((l["greeks"].get(k) or 0.0) * sgn(l) for l in legs), 6) for k in _GREEKS}
    else:
        net["greeks"] = None
    longs = [l.get("iv") for l in legs if l["side"] == "long"]
    shorts = [l.get("iv") for l in legs if l["side"] != "long"]
    net["iv_long"] = longs[0] if longs else None
    net["iv_short"] = shorts[0] if shorts else None
    net["iv_diff"] = (round(net["iv_long"] - net["iv_short"], 6)
                      if (net["iv_long"] is not None and net["iv_short"] is not None) else None)
    return net


def fill_record(ticket_id: str, legs_quotes: List[dict], *, spot: Optional[float] = None, now: Optional[datetime] = None,
                event: str = "fill", fill_price: Optional[float] = None, qty: Optional[int] = None,
                r: float = 0.0, extra: Optional[dict] = None) -> Dict[str, Any]:
    now = now or datetime.now(CT)
    legs = [leg_metrics(l, spot=spot, now=now, r=r) for l in legs_quotes]
    rec: Dict[str, Any] = {"ts_ct": now.astimezone(CT).isoformat(timespec="seconds"), "ticket_id": ticket_id, "event": event,
                           "spot": spot, "qty": qty, "fill_price": fill_price, "legs": legs, "net": net_metrics(legs)}
    if extra:
        rec.update(extra)
    return rec


def log_fill(path: Any, ticket_id: str, legs_quotes: List[dict], **kw: Any) -> Dict[str, Any]:
    """Append one JSON line with bid, ask, mid, IV and Greeks per leg and net. kw: spot, now, event ('entry'/'exit'/...),
    fill_price, qty, r, extra. Returns the record. The path must be a local, gitignored pod/ log."""
    rec = fill_record(ticket_id, legs_quotes, **kw)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return rec


class MaeMfeTracker:
    """Maximum adverse / favourable excursion of an open option position, in per-unit price and in dollars.
    entry_value: the net price paid per unit (debit vertical: net debit; long single: premium).
    update(mark) with the current per-unit value (net mid, or net bid for a liquidation mark)."""

    def __init__(self, ticket_id: str, entry_value: float, qty: int = 1, multiplier: int = MULTIPLIER,
                 entry_ts: Optional[str] = None):
        ev = _f(entry_value)
        if ev is None:
            raise ValueError("entry_value must be a number")
        self.ticket_id, self.entry_value, self.qty, self.multiplier = ticket_id, ev, int(qty), int(multiplier)
        self.entry_ts = entry_ts
        self.mae = 0.0          # <= 0, per unit
        self.mfe = 0.0          # >= 0, per unit
        self.mae_ts: Optional[str] = None
        self.mfe_ts: Optional[str] = None
        self.last: Optional[float] = None
        self.n = 0

    def update(self, mark: Any, ts: Any = None) -> "MaeMfeTracker":
        m = _f(mark)
        if m is None:
            return self
        pnl = m - self.entry_value
        stamp = ts.isoformat(timespec="seconds") if isinstance(ts, datetime) else (str(ts) if ts is not None else None)
        if pnl < self.mae:
            self.mae, self.mae_ts = pnl, stamp
        if pnl > self.mfe:
            self.mfe, self.mfe_ts = pnl, stamp
        self.last, self.n = m, self.n + 1
        return self

    def _usd(self, x: float) -> float:
        return round(x * self.qty * self.multiplier, 2)

    def to_dict(self) -> Dict[str, Any]:
        return {"ticket_id": self.ticket_id, "entry_value": self.entry_value, "qty": self.qty, "multiplier": self.multiplier,
                "entry_ts": self.entry_ts, "mae": round(self.mae, 4), "mfe": round(self.mfe, 4),
                "mae_usd": self._usd(self.mae), "mfe_usd": self._usd(self.mfe), "mae_ts": self.mae_ts, "mfe_ts": self.mfe_ts,
                "mae_pct": round(self.mae / self.entry_value, 4) if self.entry_value else None,
                "mfe_pct": round(self.mfe / self.entry_value, 4) if self.entry_value else None,
                "last": self.last, "marks": self.n}

    @classmethod
    def from_dict(cls, d: dict) -> "MaeMfeTracker":
        t = cls(d["ticket_id"], d["entry_value"], d.get("qty", 1), d.get("multiplier", MULTIPLIER), d.get("entry_ts"))
        t.mae, t.mfe = float(d.get("mae") or 0.0), float(d.get("mfe") or 0.0)
        t.mae_ts, t.mfe_ts, t.last, t.n = d.get("mae_ts"), d.get("mfe_ts"), d.get("last"), int(d.get("marks") or 0)
        return t
