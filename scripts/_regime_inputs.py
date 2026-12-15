#!/usr/bin/env python3
"""Regime inputs for the daily paper runner (data only; stdlib only; no orders).

- Gamma regime = SqueezeMetrics PRIOR-DAY GEX (free DIX.csv). Our own GEX sign is unverified and is used for levels only.
- Volatility term structure = VIX vs VIX3M (Cboe delayed quotes intraday; Cboe daily history CSV as the fallback).
- Implied-move inputs: prior closes of VIX (SPY) and RVX (IWM) from the Cboe daily history CSVs.
- Expected move = 1.25 x the ATM straddle (pod decision, Dec 11): never VIX scaling.
Network access is injected (fetch(url, headers) -> text) so tests never touch the internet.
"""
from __future__ import annotations

import csv
import io
import json
import urllib.request
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

SQZ_URL = "https://squeezemetrics.com/monitor/static/DIX.csv"
CBOE_HIST = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{sym}_History.csv"
CBOE_DELAYED = "https://cdn.cboe.com/api/global/delayed_quotes/quotes/_{sym}.json"
# cdn.cboe.com 307-redirects to cdn-api.cboe.com, which refuses default user agents (same headers as spy_gamma_monitor.py)
CBOE_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*", "Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"}
EM_STRADDLE_MULT = 1.25


def http_text(url: str, headers: Optional[dict] = None, timeout: float = 20.0) -> str:
    rq = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _d(s: str) -> Optional[date]:
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


# ------------------------------------------------------------------ SqueezeMetrics
def parse_dix_csv(text: str) -> List[dict]:
    rows = []
    for r in csv.DictReader(io.StringIO(text or "")):
        d = _d(r.get("date", ""))
        try:
            g = float(r.get("gex"))
        except (TypeError, ValueError):
            continue
        if d:
            rows.append({"date": d, "gex": g})
    return sorted(rows, key=lambda r: r["date"])


def prior_day_gex(rows: List[dict], session: date) -> Optional[dict]:
    """Latest SqueezeMetrics row strictly before the session date (no look-ahead)."""
    prev = [r for r in rows if r["date"] < session]
    if not prev:
        return None
    r = prev[-1]
    return {"date": r["date"].isoformat(), "gex": r["gex"], "sign": "positive" if r["gex"] >= 0 else "negative",
            "source": "SqueezeMetrics prior-day GEX"}


# ------------------------------------------------------------------ Cboe
def parse_cboe_history(text: str) -> Dict[date, float]:
    out: Dict[date, float] = {}
    rd = csv.reader(io.StringIO(text or ""))
    head = None
    for row in rd:
        if not row:
            continue
        if head is None:
            head = [h.strip().upper() for h in row]
            continue
        d = _d(row[0])
        if not d:
            continue
        try:
            ci = head.index("CLOSE") if "CLOSE" in head else len(row) - 1
            out[d] = float(row[ci])
        except (ValueError, IndexError):
            continue
    return out


def prior_close(hist: Dict[date, float], session: date) -> Optional[float]:
    ks = [d for d in hist if d < session]
    return hist[max(ks)] if ks else None


def parse_cboe_delayed(text: str) -> Optional[float]:
    try:
        j = json.loads(text)
    except ValueError:
        return None
    d = (j or {}).get("data") or {}
    for k in ("current_price", "last_trade_price", "close"):
        try:
            v = float(d.get(k))
            if v > 0:
                return v
        except (TypeError, ValueError):
            continue
    return None


def vol_term(vix: Optional[float], vix3m: Optional[float]) -> Optional[dict]:
    if not vix or not vix3m:
        return None
    r = float(vix) / float(vix3m)
    return {"vix": vix, "vix3m": vix3m, "ratio": round(r, 4), "state": "backwardation" if r > 1.0 else "contango"}


# ------------------------------------------------------------------ expected move
def straddle_em(call_mid: Optional[float], put_mid: Optional[float]) -> Optional[float]:
    """1-sigma expected move ~= 1.25 x the ATM straddle (call mid + put mid)."""
    if call_mid is None or put_mid is None or call_mid <= 0 or put_mid <= 0:
        return None
    return round(EM_STRADDLE_MULT * (float(call_mid) + float(put_mid)), 4)


def em_bounds(anchor: float, em: Optional[float]) -> Optional[dict]:
    if not em:
        return None
    return {"anchor": anchor, "upper": round(anchor + em, 4), "lower": round(anchor - em, 4), "em": em}


# ------------------------------------------------------------------ live fetchers (network injected)
class RegimeSource:
    """Fetches and caches the day's regime inputs. fetch(url, headers) -> text; failures leave the field None and
    are listed in .errors (the runner treats a missing input as 'unavailable', never as a pass)."""

    def __init__(self, fetch: Callable[[str, Optional[dict]], str] = http_text):
        self.fetch = fetch
        self.errors: List[str] = []
        self._hist: Dict[str, Dict[date, float]] = {}
        self._sqz: Optional[List[dict]] = None

    def _get(self, url: str, headers: Optional[dict] = None) -> Optional[str]:
        try:
            return self.fetch(url, headers)
        except Exception as e:
            self.errors.append(f"{url.split('/')[2]}: {str(e)[:120]}")
            return None

    def squeeze(self, session: date) -> Optional[dict]:
        if self._sqz is None:
            t = self._get(SQZ_URL, {"User-Agent": "Mozilla/5.0"})
            self._sqz = parse_dix_csv(t) if t else []
        return prior_day_gex(self._sqz, session)

    def history(self, sym: str) -> Dict[date, float]:
        if sym not in self._hist:
            t = self._get(CBOE_HIST.format(sym=sym), CBOE_HEADERS)
            self._hist[sym] = parse_cboe_history(t) if t else {}
        return self._hist[sym]

    def prior(self, sym: str, session: date) -> Optional[float]:
        return prior_close(self.history(sym), session)

    def delayed(self, sym: str) -> Optional[float]:
        t = self._get(CBOE_DELAYED.format(sym=sym), CBOE_HEADERS)
        return parse_cboe_delayed(t) if t else None

    def term_now(self, session: date) -> Optional[dict]:
        v, v3 = self.delayed("VIX"), self.delayed("VIX3M")
        if v and v3:
            t = vol_term(v, v3); t["source"] = "Cboe delayed"; return t
        t = vol_term(self.prior("VIX", session), self.prior("VIX3M", session))
        if t:
            t["source"] = "Cboe prior close (intraday unavailable)"
        return t
