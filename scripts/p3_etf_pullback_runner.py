#!/usr/bin/env python3
"""G-HYP-02 (P3) Three-ETF Pullback Paper Runner (SPY, QQQ, IWM + SW60).

Paper-only end-of-day runner matching the pre-registered G-HYP-02 P3 spec:
  - Universe: SPY, QQQ, IWM exact integer shares (NO options, NO fractional shares, NO live broker orders)
  - Sizing: $10,000 notional per slot (floor integer shares), max 1 position per ETF, max 3 slots ($30,000 cap)
  - 6 pullback sleeves per ETF:
      S2: BB20 -2SD -> C > PDH (max hold 15 sessions)
      S1: IBS < 0.15 -> C > PDH (max hold 15 sessions)
      S3: Turn-of-Month 3d dip (bleft == 3 & ret5 < 0) -> 3rd trading day of next month (max hold 11 sessions)
      S4: Red Monday (dow == 0 & ret1 < 0) -> C > PDH (max hold 15 sessions)
      S6: RSI(2) < 10 & C > 200 SMA -> C > 5 SMA (max hold 15 sessions)
      S5: 3 down days & C > 200 SMA -> C > 5 SMA (max hold 15 sessions)
  - Priority tie-break: S2 (BB20) -> S1 (IBS) -> S3 (TOM) -> S4 (RedMon) -> S6 (RSI2) -> S5 (Down3),
                        then SPY -> QQQ -> IWM
  - SW60 rolling switch (causal, zero lookahead, per (symbol, sleeve)):
      Tracks each sleeve's own non-overlapping shadow trades completed strictly before today (xi < ei).
      Active while total prior completed trades < 5, or when no completed trades exited in trailing 60 sessions;
      otherwise active iff mean P&L of completed shadow trades with (ei - 60 < xi < ei) is > $0.00.

Hard guardrails:
  - Alpaca PAPER host ONLY (https://paper-api.alpaca.markets). Hard-refuses live host or any other host.
  - Fail-closed on CIO KILL flag (pod/runner_control/KILL or run_dir/KILL). Never clears KILL.
  - Default mode is DRY-RUN (places ZERO orders). Requires explicit --execute to submit paper orders.
  - Never touches options positions; reduce-only equity exits; guards against conflicting equity positions.
  - Idempotent per session date via client_order_id horsey-p3-{YYYYMMDD}-{SYM}-{side}-{attempt}.
  - Zero PII/secrets in state, logs, or sanitized shared-repo mirrors.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
    NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    CT = timezone(timedelta(hours=-6))
    NY = timezone(timedelta(hours=-5))

# Ensure sibling scripts are importable (for _reduce_only)
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import _reduce_only as RO  # noqa: E402

# ---------------------------------------------------------------------------
# Constants (exact P3 spec)
# ---------------------------------------------------------------------------
ALPACA_PAPER_HOST = "https://paper-api.alpaca.markets"
ALPACA_DATA_HOST = "https://data.alpaca.markets"
ALLOWED_PAPER_NETLOC = "paper-api.alpaca.markets"

UNIVERSE: Tuple[str, ...] = ("SPY", "QQQ", "IWM")
TPRI: Dict[str, int] = {"SPY": 0, "QQQ": 1, "IWM": 2}
PRI: Dict[str, int] = {"S2": 0, "S1": 1, "S3": 2, "S4": 3, "S6": 4, "S5": 5}

# Exact sleeve definitions matching cg_hyp_s2_portfolio.py
SLEEVES: Tuple[Tuple[str, str, str, str], ...] = (
    ("S2", "bb", "pdh", "BB20 -2SD -> C > PDH"),
    ("S1", "ibs", "pdh", "IBS < 0.15 -> C > PDH"),
    ("S3", "tom", "tom", "Turn-of-Month 3d dip"),
    ("S4", "mon", "pdh", "Red Monday -> C > PDH"),
    ("S6", "rsi2", "sma5", "RSI(2) < 10 & C > 200 SMA -> C > 5 SMA"),
    ("S5", "down3", "sma5", "3 down days & C > 200 SMA -> C > 5 SMA"),
)
SLEEVE_META: Dict[str, Tuple[str, str, str]] = {
    sid: (mk, rule, label) for sid, mk, rule, label in SLEEVES
}

NOTIONAL_PER_SLOT = 10000.0
MAX_SLOTS = 3
MAX_TOTAL_NOTIONAL = NOTIONAL_PER_SLOT * MAX_SLOTS  # $30,000
SHADOW_COST_PER_SHARE = 0.02  # Exact COST = 0.02 from cg_hyp_s2_portfolio.py
SW60_WINDOW_SESSIONS = 60
SW60_MIN_PRIOR_TRADES = 5
MIN_REQUIRED_BARS = 260  # >= 200-SMA + 60-session SW60 window
DEFAULT_LOOKBACK_DAYS = 1100  # ~3 calendar years (~750 trading days) for accurate warm-up

DEFAULT_ROOT = Path(os.environ.get("HORSEY_ROOT") or Path(__file__).resolve().parents[1])
DEFAULT_SHARED_REPO = Path("/workspace/claude-handoff-repo")
SHARED_SUBDIR = Path("shared") / "desk-pod" / "p3_etf_pullback"

# Strict sanitizer patterns for shared-repo output (zero PII / secrets / account IDs)
_FORBIDDEN_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("secret_key", re.compile(r"\b(?:APCA_[A-Z_]+|ALPACA_[A-Z_]*(?:KEY|SECRET)[A-Z_]*)\s*[=:]\s*['\"]?[A-Za-z0-9/+_\-]{8,}")),
    ("pk_key", re.compile(r"\b(?:PK|AK|CK)[A-Z0-9]{16,}\b")),
    ("gh_token", re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}")),
    ("account_num", re.compile(r"(?<![\d.])(?:5831|8106)(?![\d.])")),
    ("masked_acct", re.compile(r"(?:•{2,}|\*{3,})\s?\d{2,6}")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("personal_broker", re.compile(r"(?i)\brobinhood\b")),
    ("pii_name", re.compile(r"\b(?:Addie|Neenah)\b")),
    ("uuid", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
)


class PaperOnlyError(RuntimeError):
    """Raised when a non-paper Alpaca host or invalid paper-only parameter is encountered."""


class DataValidationError(RuntimeError):
    """Raised when market bars are missing, stale, insufficient, or contain NaNs."""


class SharedSyncError(RuntimeError):
    """Raised when shared-repo sync fails safety checks (branch, remote, or PII scan)."""


# ---------------------------------------------------------------------------
# Hard paper-only validation & credential loading
# ---------------------------------------------------------------------------
def validate_paper_base_url(base_url: str) -> str:
    """Hard-enforce Alpaca PAPER host ONLY. Rejects live host and any other URL."""
    if not base_url or not isinstance(base_url, str):
        raise PaperOnlyError("Empty or invalid Alpaca base URL; must be https://paper-api.alpaca.markets")
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or parsed.netloc.lower() != ALLOWED_PAPER_NETLOC:
        raise PaperOnlyError(
            f"HARD REFUSAL: Alpaca base URL host '{parsed.netloc or cleaned}' is not "
            f"'{ALLOWED_PAPER_NETLOC}'. Live trading is strictly prohibited."
        )
    return ALPACA_PAPER_HOST


def load_alpaca_env(root: Path = DEFAULT_ROOT) -> Dict[str, str]:
    """Load Alpaca credentials from .env.alpaca (and env fallback). Never prints secrets."""
    env: Dict[str, str] = {}
    env_file = Path(root) / ".env.alpaca"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("APCA_API_BASE_URL", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    base_url = validate_paper_base_url(env.get("APCA_API_BASE_URL", ALPACA_PAPER_HOST))
    env["APCA_API_BASE_URL"] = base_url
    key_id = env.get("APCA_API_KEY_ID") or env.get("ALPACA_API_KEY") or env.get("ALPACA_KEY_ID")
    secret = env.get("APCA_API_SECRET_KEY") or env.get("ALPACA_API_SECRET") or env.get("ALPACA_SECRET_KEY")
    if not key_id or not secret:
        raise PaperOnlyError("Missing Alpaca paper credentials in .env.alpaca or environment")
    return {
        "base_url": base_url,
        "key_id": key_id,
        "secret": secret,
    }


# ---------------------------------------------------------------------------
# Alpaca Paper REST + Market Data Client
# ---------------------------------------------------------------------------
class AlpacaPaperClient:
    """Minimal stdlib REST client strictly bound to paper-api.alpaca.markets + data.alpaca.markets."""

    def __init__(self, key_id: str, secret: str, base_url: str = ALPACA_PAPER_HOST, timeout: int = 20):
        self.base_url = validate_paper_base_url(base_url)
        self.data_url = ALPACA_DATA_HOST
        self.timeout = timeout
        self._headers = {
            "APCA-API-KEY-ID": key_id,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        host: str,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        if host != self.data_url:
            validate_paper_base_url(host)
        url = f"{host.rstrip('/')}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode(params)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(url, data=data, headers=self._headers, method=method.upper())
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            raise RuntimeError(f"Alpaca HTTP {exc.code} on {method} {path}: {err_body}") from exc
        except URLError as exc:
            raise RuntimeError(f"Alpaca network error on {method} {path}: {exc}") from exc

    def paper_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        return self._request(self.base_url, method, path, params=params, body=body)

    def data_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        return self._request(self.data_url, method, path, params=params)

    def get_calendar_entries(self, start: date, end: date) -> List[Dict[str, Any]]:
        rows = self.paper_request(
            "GET",
            "/v2/calendar",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        return sorted([r for r in (rows or []) if isinstance(r, dict) and r.get("date")], key=lambda r: str(r["date"]))

    def get_calendar(self, start: date, end: date) -> List[date]:
        rows = self.get_calendar_entries(start, end)
        return sorted(date.fromisoformat(r["date"]) for r in rows if r.get("date"))

    def get_clock(self) -> Dict[str, Any]:
        return self.paper_request("GET", "/v2/clock")

    def get_daily_bars(
        self,
        symbol: str,
        start: date,
        end: date,
        feed: str = "iex",
    ) -> List[Dict[str, Any]]:
        if symbol not in UNIVERSE:
            raise PaperOnlyError(f"Unsupported symbol '{symbol}'; universe is {UNIVERSE}")
        all_bars: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        for _ in range(25):
            params: Dict[str, Any] = {
                "timeframe": "1Day",
                "start": start.isoformat(),
                "end": (end + timedelta(days=1)).isoformat(),
                "limit": 1000,
                "adjustment": "split",
                "feed": feed,
            }
            if page_token:
                params["page_token"] = page_token
            resp = self.data_request("GET", f"/v2/stocks/{symbol}/bars", params=params)
            bars = resp.get("bars") or []
            all_bars.extend(bars)
            page_token = resp.get("next_page_token")
            if not page_token:
                break
        return all_bars

    def get_snapshots(self, symbols: Sequence[str], feed: str = "iex") -> Dict[str, Any]:
        return self.data_request(
            "GET",
            "/v2/stocks/snapshots",
            params={"symbols": ",".join(symbols), "feed": feed},
        )

    def get_positions(self) -> List[Dict[str, Any]]:
        return self.paper_request("GET", "/v2/positions")

    def get_orders(self, status: str = "all", after: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": status, "limit": limit}
        if after:
            params["after"] = after
        return self.paper_request("GET", "/v2/orders", params=params)

    def submit_market_order(
        self,
        symbol: str,
        qty: int,
        side: str,
        client_order_id: str,
    ) -> Dict[str, Any]:
        validate_paper_base_url(self.base_url)
        if symbol not in UNIVERSE:
            raise PaperOnlyError(f"Refusing order for non-universe symbol: {symbol}")
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
            raise PaperOnlyError(f"Refusing non-integer or non-positive qty: {qty!r}")
        if side not in ("buy", "sell"):
            raise PaperOnlyError(f"Refusing invalid side: {side!r}")
        if not client_order_id or len(client_order_id) > 48:
            raise PaperOnlyError(f"Invalid client_order_id length: {client_order_id!r}")
        body = {
            "symbol": symbol,
            "qty": str(qty),
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        }
        return self.paper_request("POST", "/v2/orders", body=body)


# ---------------------------------------------------------------------------
# Exact P3 Indicators, Signals, Exit Rules, and Causal SW60 Switch
# ---------------------------------------------------------------------------
def wilder_rsi(closes: np.ndarray, period: int = 2) -> np.ndarray:
    """Exact Wilder RSI matching cg_hyp_s2_portfolio.py."""
    c = np.asarray(closes, dtype=float)
    n = len(c)
    r = np.full(n, np.nan)
    if n <= period:
        return r
    d = np.diff(c)
    g = np.where(d > 0, d, 0.0)
    l = np.where(d < 0, -d, 0.0)
    ag = g[:period].mean()
    al = l[:period].mean()
    r[period] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(period + 1, n):
        ag = (ag * (period - 1) + g[i - 1]) / period
        al = (al * (period - 1) + l[i - 1]) / period
        r[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return r


def _month_calendar_map(
    dates: Sequence[date],
    calendar_dates: Optional[Sequence[date]] = None,
) -> Dict[date, Tuple[int, int]]:
    """Return {d: (bday, bleft)} per trading date.

    Uses the official NYSE trading calendar (when provided) so bleft on the current
    incomplete month is exact (e.g. 3rd-to-last trading day of month == bleft 3).
    Falls back to grouping the provided dates if calendar_dates is None.
    """
    source = sorted(set(calendar_dates)) if calendar_dates else sorted(set(dates))
    by_ym: Dict[Tuple[int, int], List[date]] = {}
    for d in source:
        by_ym.setdefault((d.year, d.month), []).append(d)
    out: Dict[date, Tuple[int, int]] = {}
    for ym_dates in by_ym.values():
        total = len(ym_dates)
        for idx, d in enumerate(ym_dates, start=1):
            out[d] = (idx, total - idx + 1)
    if len(out) < len(set(dates)):
        by_ym_fb: Dict[Tuple[int, int], List[date]] = {}
        for d in sorted(set(dates)):
            by_ym_fb.setdefault((d.year, d.month), []).append(d)
        for ym_dates in by_ym_fb.values():
            total = len(ym_dates)
            for idx, d in enumerate(ym_dates, start=1):
                out.setdefault(d, (idx, total - idx + 1))
    return out


def prepare_bars_df(
    raw_bars: Sequence[Dict[str, Any]],
    calendar_dates: Optional[Sequence[date]] = None,
    as_of: Optional[date] = None,
    snapshot_bar: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """Build indicator-enriched DataFrame matching cg_hyp_s2_portfolio.py exactly."""
    rows: Dict[date, Dict[str, Any]] = {}
    for b in raw_bars:
        t_raw = b.get("t") or b.get("date")
        if t_raw is None:
            continue
        d = t_raw if isinstance(t_raw, date) and not isinstance(t_raw, datetime) else date.fromisoformat(str(t_raw)[:10])
        if as_of is not None and d > as_of:
            continue
        rows[d] = {
            "date": d,
            "o": float(b["o"]),
            "h": float(b["h"]),
            "l": float(b["l"]),
            "c": float(b["c"]),
            "v": float(b.get("v", 0.0)),
        }

    # Merge live intraday snapshot dailyBar when run right before close (2:50-2:55 PM CT)
    if snapshot_bar and snapshot_bar.get("t"):
        sd = date.fromisoformat(str(snapshot_bar["t"])[:10])
        today_ct = datetime.now(CT).date()
        if (as_of is None or sd <= as_of) and (sd not in rows or sd == today_ct):
            if all(float(snapshot_bar.get(k) or 0.0) > 0.0 for k in ("o", "h", "l", "c")):
                rows[sd] = {
                    "date": sd,
                    "o": float(snapshot_bar["o"]),
                    "h": float(snapshot_bar["h"]),
                    "l": float(snapshot_bar["l"]),
                    "c": float(snapshot_bar["c"]),
                    "v": float(snapshot_bar.get("v", 0.0)),
                }

    if not rows:
        raise DataValidationError("No bars available")

    df = pd.DataFrame(sorted(rows.values(), key=lambda r: r["date"])).reset_index(drop=True)
    for col in ("o", "h", "l", "c"):
        if df[col].isna().any() or not np.isfinite(df[col].values).all() or (df[col].values <= 0).any():
            raise DataValidationError(f"Invalid/NaN/non-positive values in column '{col}'")

    cal_map = _month_calendar_map(df["date"].tolist(), calendar_dates=calendar_dates)
    df["ym"] = [(d.year, d.month) for d in df["date"]]
    df["dow"] = [d.weekday() for d in df["date"]]
    df["bday"] = [cal_map[d][0] for d in df["date"]]
    df["bleft"] = [cal_map[d][1] for d in df["date"]]

    c = df["c"].values
    h = df["h"].values
    l = df["l"].values
    df["sma5"] = df["c"].rolling(5).mean()
    df["sma20"] = df["c"].rolling(20).mean()
    df["std20"] = df["c"].rolling(20).std(ddof=1)
    df["sma200"] = df["c"].rolling(200).mean()
    df["rsi2"] = wilder_rsi(c, period=2)
    df["ibs"] = (c - l) / np.where(h - l > 1e-9, h - l, np.nan)
    df["ret1"] = df["c"].pct_change()
    df["ret5"] = df["c"].pct_change(5)
    d1 = df["c"] < df["c"].shift(1)
    df["down3"] = d1 & d1.shift(1, fill_value=False) & d1.shift(2, fill_value=False)
    return df


def compute_signal_masks(df: pd.DataFrame) -> Dict[str, np.ndarray]:
    """Exact 6-sleeve entry masks matching cg_hyp_s2_portfolio.py."""
    c = df["c"].values
    g = c > df["sma200"].values
    return {
        "ibs": df["ibs"].values < 0.15,
        "bb": c < (df["sma20"].values - 2.0 * df["std20"].values),
        "tom": (df["bleft"].values == 3) & (df["ret5"].values < 0.0),
        "mon": (df["dow"].values == 0) & (df["ret1"].values < 0.0),
        "down3": df["down3"].values & g,
        "rsi2": (df["rsi2"].values < 10.0) & g,
    }


def shadow_exit_idx(df: pd.DataFrame, i: int, rule: str) -> Optional[int]:
    """Exact exit_idx from cg_hyp_s2_portfolio.py for causal shadow trade series."""
    c = df["c"].values
    h = df["h"].values
    s5 = df["sma5"].values
    n = len(df)
    if rule == "pdh":
        for j in range(i + 1, min(i + 16, n)):
            if c[j] > h[j - 1]:
                return j
        return min(i + 15, n - 1) if (i + 15) < n else None
    if rule == "sma5":
        for j in range(i + 1, min(i + 16, n)):
            if c[j] > s5[j]:
                return j
        return min(i + 15, n - 1) if (i + 15) < n else None
    if rule == "tom":
        ym = df["ym"].values
        b = df["bday"].values
        for j in range(i + 1, min(i + 12, n)):
            if ym[j] != ym[i] and b[j] >= 3:
                return j
        return None
    raise ValueError(f"Unknown exit rule: {rule}")


@dataclass
class ShadowTrade:
    symbol: str
    sleeve: str
    rule: str
    entry_idx: int
    exit_idx: int
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    pnl: float


def compute_shadow_trades(symbol: str, df: pd.DataFrame) -> Dict[str, List[ShadowTrade]]:
    """Generate non-overlapping shadow trades per sleeve starting at bar 200 (zero lookahead)."""
    m = compute_signal_masks(df)
    c = df["c"].values
    dates = df["date"].values
    n = len(df)
    out: Dict[str, List[ShadowTrade]] = {}
    for sid, mk, rule, _ in SLEEVES:
        trades: List[ShadowTrade] = []
        i = 200
        while i < n - 1:
            if not bool(m[mk][i]):
                i += 1
                continue
            e = shadow_exit_idx(df, i, rule)
            if e is None:
                break
            sh = NOTIONAL_PER_SLOT / float(c[i])
            pnl = sh * (float(c[e]) - float(c[i]) - SHADOW_COST_PER_SHARE)
            trades.append(
                ShadowTrade(
                    symbol=symbol,
                    sleeve=sid,
                    rule=rule,
                    entry_idx=i,
                    exit_idx=e,
                    entry_date=dates[i].isoformat(),
                    exit_date=dates[e].isoformat(),
                    entry_price=float(c[i]),
                    exit_price=float(c[e]),
                    pnl=float(pnl),
                )
            )
            i = e + 1  # Session 1 convention: sleeve re-arms the session after exit
        out[sid] = trades
    return out


@dataclass
class SwitchStatus:
    symbol: str
    sleeve: str
    label: str
    rule: str
    active: bool
    reason: str
    prior_completed_total: int
    window_60_count: int
    window_60_avg_pnl: Optional[float]
    window_60_total_pnl: float
    triggered_today: bool
    last_exit_date: Optional[str]


def evaluate_sw60_for_bar(
    symbol: str,
    df: pd.DataFrame,
    eval_idx: Optional[int] = None,
) -> Dict[str, SwitchStatus]:
    """Evaluate causal SW60 switch status for all 6 sleeves of symbol at eval_idx (default: last bar).

    Strictly uses only completed shadow trades with exit_idx < eval_idx (zero lookahead).
    """
    n = len(df)
    ei = (n - 1) if eval_idx is None else eval_idx
    if ei < 200 or ei >= n:
        raise DataValidationError(f"{symbol}: eval_idx={ei} invalid for n={n} bars (need >= 201)")

    shadow = compute_shadow_trades(symbol, df)
    masks = compute_signal_masks(df)
    statuses: Dict[str, SwitchStatus] = {}
    for sid, mk, rule, label in SLEEVES:
        trades = shadow[sid]
        prior = [t for t in trades if t.exit_idx < ei]
        p60 = [t for t in prior if t.exit_idx > ei - SW60_WINDOW_SESSIONS]
        p60_total = float(sum(t.pnl for t in p60))
        p60_avg = (p60_total / len(p60)) if p60 else None

        if len(prior) < SW60_MIN_PRIOR_TRADES:
            active = True
            reason = f"warmup_lt_{SW60_MIN_PRIOR_TRADES}"
        elif len(p60) == 0:
            active = True
            reason = "no_60d_trades_warmup_on"
        else:
            active = p60_avg > 0.0
            reason = "sw60_positive" if active else "sw60_paused_le_zero"

        statuses[sid] = SwitchStatus(
            symbol=symbol,
            sleeve=sid,
            label=label,
            rule=rule,
            active=active,
            reason=reason,
            prior_completed_total=len(prior),
            window_60_count=len(p60),
            window_60_avg_pnl=round(p60_avg, 2) if p60_avg is not None else None,
            window_60_total_pnl=round(p60_total, 2),
            triggered_today=bool(masks[mk][ei]),
            last_exit_date=prior[-1].exit_date if prior else None,
        )
    return statuses


def evaluate_exit_for_position(pos: Dict[str, Any], df: pd.DataFrame) -> Tuple[bool, str]:
    """Check whether an open P3 position should exit at today's close (last bar of df)."""
    if len(df) < 2:
        return False, "insufficient_bars"
    today_row = df.iloc[-1]
    prev_row = df.iloc[-2]
    today_date: date = today_row["date"]
    entry_date = date.fromisoformat(pos["entry_date"])
    if today_date <= entry_date:
        return False, "same_day_entry"

    sessions_held = int((df["date"] > entry_date).sum())
    rule = pos["rule"]
    c_today = float(today_row["c"])
    h_prev = float(prev_row["h"])
    sma5_today = float(today_row["sma5"])

    if rule == "pdh":
        if c_today > h_prev:
            return True, f"pdh_hit (close {c_today:.2f} > prev_high {h_prev:.2f})"
        if sessions_held >= 15:
            return True, f"max_hold_15d (sessions={sessions_held})"
        return False, f"hold_pdh (close {c_today:.2f} <= prev_high {h_prev:.2f}, d={sessions_held}/15)"

    if rule == "sma5":
        if not math.isnan(sma5_today) and c_today > sma5_today:
            return True, f"sma5_hit (close {c_today:.2f} > sma5 {sma5_today:.2f})"
        if sessions_held >= 15:
            return True, f"max_hold_15d (sessions={sessions_held})"
        return False, f"hold_sma5 (close {c_today:.2f} <= sma5 {sma5_today:.2f}, d={sessions_held}/15)"

    if rule == "tom":
        entry_ym = (entry_date.year, entry_date.month)
        today_ym = tuple(today_row["ym"])
        today_bday = int(today_row["bday"])
        if today_ym != entry_ym and today_bday >= 3:
            return True, f"tom_exit (new month bday={today_bday} >= 3)"
        if sessions_held >= 11:
            return True, f"max_hold_11d (sessions={sessions_held})"
        return False, f"hold_tom (ym={today_ym}, bday={today_bday}, d={sessions_held}/11)"

    raise ValueError(f"Unknown position rule: {rule}")


def compute_share_qty(price: float, notional: float = NOTIONAL_PER_SLOT) -> int:
    """Exact integer shares with $10,000 notional cap (floor so notional never exceeds cap)."""
    if price <= 0 or not math.isfinite(price):
        return 0
    return int(math.floor(notional / price))


def make_client_order_id(session_date: date, symbol: str, side: str, attempt: int = 1) -> str:
    """Deterministic idempotent client_order_id (<= 48 chars)."""
    coid = f"horsey-p3-{session_date.strftime('%Y%m%d')}-{symbol}-{side}-{attempt}"
    if len(coid) > 48:
        raise ValueError(f"client_order_id too long: {coid}")
    return coid


# ---------------------------------------------------------------------------
# Portfolio Evaluation (Exits -> Priority-Ranked Entries)
# ---------------------------------------------------------------------------
def evaluate_p3_session(
    bars_by_sym: Dict[str, pd.DataFrame],
    open_positions: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Pure deterministic P3 evaluation for today's close across SPY, QQQ, IWM.

    Matches cg_hyp_s2_portfolio.py portfolio() semantics:
      1. Validate bars (all 3 symbols present, aligned on the same latest session date, >= MIN_REQUIRED_BARS).
      2. Evaluate exits on open_positions first.
      3. Exited symbols remain blocked from re-entry on the same close (matching p[0] >= ei in portfolio()).
      4. Compute causal SW60 status for all 18 (symbol, sleeve) pairs.
      5. Rank triggered signals by PRI[sleeve] then TPRI[symbol]; skip SW60-paused, already-held/exited-today,
         or when occupied slots >= MAX_SLOTS (3).
    """
    for sym in UNIVERSE:
        if sym not in bars_by_sym:
            raise DataValidationError(f"Missing daily bars for {sym}")
        if len(bars_by_sym[sym]) < MIN_REQUIRED_BARS:
            raise DataValidationError(
                f"{sym}: only {len(bars_by_sym[sym])} bars; need >= {MIN_REQUIRED_BARS}"
            )

    last_dates = {sym: bars_by_sym[sym].iloc[-1]["date"] for sym in UNIVERSE}
    unique_dates = set(last_dates.values())
    if len(unique_dates) != 1:
        raise DataValidationError(
            f"Unaligned latest bar dates across universe: { {k: v.isoformat() for k, v in last_dates.items()} }"
        )
    session_date: date = next(iter(unique_dates))

    # 1. Exits
    planned_exits: List[Dict[str, Any]] = []
    held_positions_status: List[Dict[str, Any]] = []
    for sym in UNIVERSE:
        pos = open_positions.get(sym)
        if not pos:
            continue
        df = bars_by_sym[sym]
        should_exit, reason = evaluate_exit_for_position(pos, df)
        close_px = float(df.iloc[-1]["c"])
        qty = int(pos["qty"])
        est_pnl = round(qty * (close_px - float(pos["entry_price"])), 2)
        item = {
            "symbol": sym,
            "sleeve": pos["sleeve"],
            "rule": pos["rule"],
            "qty": qty,
            "entry_date": pos["entry_date"],
            "entry_price": float(pos["entry_price"]),
            "close_price": close_px,
            "est_pnl": est_pnl,
            "should_exit": should_exit,
            "reason": reason,
        }
        held_positions_status.append(item)
        if should_exit:
            planned_exits.append(item)

    # 2. SW60 switch table for all 18 (sym, sleeve)
    sw60_table: List[Dict[str, Any]] = []
    triggered_candidates: List[Dict[str, Any]] = []
    sw60_paused_skips: List[Dict[str, Any]] = []

    for sym in UNIVERSE:
        df = bars_by_sym[sym]
        statuses = evaluate_sw60_for_bar(sym, df)
        close_px = float(df.iloc[-1]["c"])
        for sid, _, _, _ in SLEEVES:
            st = statuses[sid]
            sw60_table.append(asdict(st))
            if st.triggered_today:
                qty = compute_share_qty(close_px, NOTIONAL_PER_SLOT)
                cand = {
                    "symbol": sym,
                    "sleeve": sid,
                    "label": st.label,
                    "rule": st.rule,
                    "close_price": close_px,
                    "qty": qty,
                    "est_notional": round(qty * close_px, 2),
                    "sw60_active": st.active,
                    "sw60_reason": st.reason,
                    "window_60_count": st.window_60_count,
                    "window_60_avg_pnl": st.window_60_avg_pnl,
                    "priority_rank": [PRI[sid], TPRI[sym]],
                }
                if st.active:
                    triggered_candidates.append(cand)
                else:
                    sw60_paused_skips.append(cand)

    # 3. Priority sort: BB20 -> IBS -> TOM -> RedMon -> RSI2 -> Down3, then SPY -> QQQ -> IWM
    triggered_candidates.sort(key=lambda r: tuple(r["priority_rank"]))
    sw60_paused_skips.sort(key=lambda r: tuple(r["priority_rank"]))

    # Slots occupied on this close (including positions exiting on this close, matching portfolio() p[0] >= ei)
    occupied_syms = set(open_positions.keys())
    planned_entries: List[Dict[str, Any]] = []
    entry_skips: List[Dict[str, Any]] = []

    for cand in triggered_candidates:
        sym = cand["symbol"]
        if sym in occupied_syms:
            entry_skips.append({**cand, "skip_reason": "symbol_already_occupied_today"})
            continue
        if len(occupied_syms) >= MAX_SLOTS:
            entry_skips.append({**cand, "skip_reason": "max_3_slots_reached"})
            continue
        if cand["qty"] < 1:
            entry_skips.append({**cand, "skip_reason": "price_exceeds_slot_notional"})
            continue
        occupied_syms.add(sym)
        planned_entries.append(cand)

    bar_summary = {}
    for sym in UNIVERSE:
        r = bars_by_sym[sym].iloc[-1]
        bar_summary[sym] = {
            "date": r["date"].isoformat(),
            "bars_loaded": int(len(bars_by_sym[sym])),
            "open": round(float(r["o"]), 4),
            "high": round(float(r["h"]), 4),
            "low": round(float(r["l"]), 4),
            "close": round(float(r["c"]), 4),
            "sma5": round(float(r["sma5"]), 4) if not math.isnan(float(r["sma5"])) else None,
            "sma20": round(float(r["sma20"]), 4) if not math.isnan(float(r["sma20"])) else None,
            "sma200": round(float(r["sma200"]), 4) if not math.isnan(float(r["sma200"])) else None,
            "rsi2": round(float(r["rsi2"]), 2) if not math.isnan(float(r["rsi2"])) else None,
            "ibs": round(float(r["ibs"]), 4) if not math.isnan(float(r["ibs"])) else None,
            "ret1_pct": round(float(r["ret1"]) * 100.0, 3) if not math.isnan(float(r["ret1"])) else None,
            "ret5_pct": round(float(r["ret5"]) * 100.0, 3) if not math.isnan(float(r["ret5"])) else None,
            "dow": int(r["dow"]),
            "bday": int(r["bday"]),
            "bleft": int(r["bleft"]),
            "down3": bool(r["down3"]),
        }

    return {
        "session_date": session_date.isoformat(),
        "bar_summary": bar_summary,
        "held_positions": held_positions_status,
        "planned_exits": planned_exits,
        "planned_entries": planned_entries,
        "sw60_paused_skips": sw60_paused_skips,
        "entry_skips": entry_skips,
        "sw60_table": sw60_table,
    }


# ---------------------------------------------------------------------------
# State Persistence & Execution Engine
# ---------------------------------------------------------------------------
def default_run_dir(root: Path = DEFAULT_ROOT) -> Path:
    return Path(root) / "pod" / "paper_runs" / "p3_etf_pullback"


def load_state(run_dir: Path) -> Dict[str, Any]:
    path = run_dir / "state.json"
    if not path.exists():
        return {
            "strategy": "G-HYP-02-P3",
            "universe": list(UNIVERSE),
            "notional_per_slot": NOTIONAL_PER_SLOT,
            "max_slots": MAX_SLOTS,
            "positions": {},
            "orders_by_date": {},
            "realized_pnl": 0.0,
            "closed_trades_count": 0,
            "last_run_ct": None,
            "last_session_date": None,
        }
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=False) + "\n")


def _broker_equity_positions(positions: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Extract ONLY SPY/QQQ/IWM equity share positions (ignoring all options)."""
    out: Dict[str, int] = {}
    for p in positions:
        sym = str(p.get("symbol") or "").upper()
        asset_class = str(p.get("asset_class") or "").lower()
        if sym in UNIVERSE and asset_class == "us_equity":
            qty = int(round(float(p.get("qty") or 0)))
            if str(p.get("side") or "").lower() == "short":
                qty = -abs(qty)
            out[sym] = qty
    return out


def _broker_orders_for_date(orders: Iterable[Dict[str, Any]], session_date: date) -> Dict[str, Dict[str, Any]]:
    """Index existing broker orders with our P3 client_order_id prefix for session_date."""
    prefix = f"horsey-p3-{session_date.strftime('%Y%m%d')}-"
    out: Dict[str, Dict[str, Any]] = {}
    for o in orders:
        coid = str(o.get("client_order_id") or "")
        if coid.startswith(prefix):
            out[coid] = o
    return out


def _open_equity_orders_by_sym(orders: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    active_statuses = {"new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding", "held"}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for o in orders:
        sym = str(o.get("symbol") or "").upper()
        asset_class = str(o.get("asset_class") or "us_equity").lower()
        status = str(o.get("status") or "").lower()
        if sym in UNIVERSE and asset_class == "us_equity" and status in active_statuses:
            out.setdefault(sym, []).append(o)
    return out


def execute_p3_session(
    client: AlpacaPaperClient,
    evaluation: Dict[str, Any],
    state: Dict[str, Any],
    run_dir: Path,
    root: Path = DEFAULT_ROOT,
    execute: bool = False,
) -> Dict[str, Any]:
    """Execute planned exits and entries on Alpaca paper (or dry-run with ZERO orders)."""
    now_ct = datetime.now(CT).isoformat(timespec="seconds")
    session_date = date.fromisoformat(evaluation["session_date"])
    date_str = evaluation["session_date"]
    killed = RO.is_killed([run_dir], root=root)

    actions: List[Dict[str, Any]] = []
    orders_submitted = 0

    if not execute:
        return {
            "mode": "dry_run",
            "timestamp_ct": now_ct,
            "session_date": date_str,
            "kill_flag_set": bool(killed),
            "orders_submitted": 0,
            "actions": [
                {"action": "DRY_RUN_EXIT", "symbol": x["symbol"], "qty": x["qty"], "reason": x["reason"]}
                for x in evaluation["planned_exits"]
            ]
            + [
                {
                    "action": "DRY_RUN_ENTRY",
                    "symbol": x["symbol"],
                    "sleeve": x["sleeve"],
                    "qty": x["qty"],
                    "est_notional": x["est_notional"],
                }
                for x in evaluation["planned_entries"]
            ],
            "evaluation": evaluation,
        }

    # --- LIVE PAPER EXECUTION MODE ---
    validate_paper_base_url(client.base_url)

    if killed:
        actions.append({"action": "KILL_FLAG_SET_NO_ORDERS", "flag_path": killed.get("path")})
        return {
            "mode": "execute_blocked_kill",
            "timestamp_ct": now_ct,
            "session_date": date_str,
            "kill_flag_set": True,
            "orders_submitted": 0,
            "actions": actions,
            "evaluation": evaluation,
        }

    broker_positions_raw = client.get_positions()
    broker_eq_pos = _broker_equity_positions(broker_positions_raw)
    after_iso = f"{session_date.isoformat()}T00:00:00Z"
    broker_orders_raw = client.get_orders(status="all", after=after_iso, limit=200)
    existing_p3_orders = _broker_orders_for_date(broker_orders_raw, session_date)
    open_eq_orders = _open_equity_orders_by_sym(broker_orders_raw)

    orders_today = state.setdefault("orders_by_date", {}).setdefault(date_str, {})
    positions = state.setdefault("positions", {})

    # 1. Exits first (reduce-only)
    for ex in evaluation["planned_exits"]:
        sym = ex["symbol"]
        coid = make_client_order_id(session_date, sym, "sell", 1)
        if coid in orders_today or coid in existing_p3_orders:
            actions.append({"action": "EXIT_SKIPPED_IDEMPOTENT", "symbol": sym, "client_order_id": coid})
            continue

        if RO.is_killed([run_dir], root=root):
            actions.append({"action": "EXIT_SKIPPED_KILLED", "symbol": sym})
            continue

        live_qty = broker_eq_pos.get(sym, 0)
        working_sell_qty = sum(
            int(round(float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)))
            for o in open_eq_orders.get(sym, [])
            if str(o.get("side") or "").lower() == "sell"
        )
        sell_qty = min(int(ex["qty"]), max(0, live_qty - working_sell_qty))
        if sell_qty <= 0:
            actions.append(
                {
                    "action": "EXIT_SKIPPED_NOT_LONG",
                    "symbol": sym,
                    "tracked_qty": ex["qty"],
                    "broker_qty": live_qty,
                    "working_sell_qty": working_sell_qty,
                }
            )
            if live_qty <= 0 and sym in positions:
                positions.pop(sym, None)
            continue

        resp = client.submit_market_order(sym, sell_qty, "sell", coid)
        orders_submitted += 1
        orders_today[coid] = {
            "symbol": sym,
            "side": "sell",
            "qty": sell_qty,
            "status": resp.get("status"),
            "submitted_ct": now_ct,
        }
        closed_pos = positions.pop(sym, None) or {}
        est_pnl = round(sell_qty * (float(ex["close_price"]) - float(ex["entry_price"])), 2)
        state["realized_pnl"] = round(float(state.get("realized_pnl", 0.0)) + est_pnl, 2)
        state["closed_trades_count"] = int(state.get("closed_trades_count", 0)) + 1
        trade_rec = {
            "event": "EXIT",
            "timestamp_ct": now_ct,
            "session_date": date_str,
            "symbol": sym,
            "sleeve": ex["sleeve"],
            "rule": ex["rule"],
            "qty": sell_qty,
            "entry_date": closed_pos.get("entry_date", ex["entry_date"]),
            "entry_price": float(ex["entry_price"]),
            "exit_price_est": float(ex["close_price"]),
            "pnl_est": est_pnl,
            "reason": ex["reason"],
            "order_status": resp.get("status"),
        }
        append_jsonl(run_dir / "trades.jsonl", trade_rec)
        actions.append({"action": "EXIT_SUBMITTED", "symbol": sym, "qty": sell_qty, "status": resp.get("status")})

    # 2. Entries (priority-ordered)
    for ent in evaluation["planned_entries"]:
        sym = ent["symbol"]
        qty = int(ent["qty"])
        coid = make_client_order_id(session_date, sym, "buy", 1)
        if coid in orders_today or coid in existing_p3_orders:
            actions.append({"action": "ENTRY_SKIPPED_IDEMPOTENT", "symbol": sym, "client_order_id": coid})
            continue

        if RO.is_killed([run_dir], root=root):
            actions.append({"action": "ENTRY_SKIPPED_KILLED", "symbol": sym})
            continue

        if broker_eq_pos.get(sym, 0) != 0 or open_eq_orders.get(sym):
            actions.append(
                {
                    "action": "ENTRY_SKIPPED_CONFLICTING_EQUITY_POSITION",
                    "symbol": sym,
                    "broker_qty": broker_eq_pos.get(sym, 0),
                    "open_orders": len(open_eq_orders.get(sym, [])),
                }
            )
            continue

        resp = client.submit_market_order(sym, qty, "buy", coid)
        orders_submitted += 1
        orders_today[coid] = {
            "symbol": sym,
            "side": "buy",
            "qty": qty,
            "sleeve": ent["sleeve"],
            "status": resp.get("status"),
            "submitted_ct": now_ct,
        }
        positions[sym] = {
            "symbol": sym,
            "sleeve": ent["sleeve"],
            "label": ent["label"],
            "rule": ent["rule"],
            "qty": qty,
            "entry_date": date_str,
            "entry_price": float(ent["close_price"]),
            "est_notional": float(ent["est_notional"]),
            "order_status": resp.get("status"),
        }
        trade_rec = {
            "event": "ENTRY",
            "timestamp_ct": now_ct,
            "session_date": date_str,
            "symbol": sym,
            "sleeve": ent["sleeve"],
            "rule": ent["rule"],
            "qty": qty,
            "entry_price_est": float(ent["close_price"]),
            "est_notional": float(ent["est_notional"]),
            "order_status": resp.get("status"),
        }
        append_jsonl(run_dir / "trades.jsonl", trade_rec)
        actions.append(
            {
                "action": "ENTRY_SUBMITTED",
                "symbol": sym,
                "sleeve": ent["sleeve"],
                "qty": qty,
                "status": resp.get("status"),
            }
        )

    state["last_run_ct"] = now_ct
    state["last_session_date"] = date_str
    save_json_atomic(run_dir / "state.json", state)

    result = {
        "mode": "execute",
        "timestamp_ct": now_ct,
        "session_date": date_str,
        "kill_flag_set": False,
        "orders_submitted": orders_submitted,
        "actions": actions,
        "evaluation": evaluation,
        "active_positions": state["positions"],
        "realized_pnl": state["realized_pnl"],
        "closed_trades_count": state["closed_trades_count"],
    }
    save_json_atomic(run_dir / "runs" / f"{date_str}.json", result)
    save_json_atomic(run_dir / "latest.json", result)
    return result


# ---------------------------------------------------------------------------
# Sanitized Shared-Repo Sync (brahaymin/horsey-pod-claude main ONLY)
# ---------------------------------------------------------------------------
def scan_for_forbidden_content(text: str) -> List[Tuple[str, str]]:
    """Fail-closed PII/secret scanner for shared-repo artifacts."""
    hits: List[Tuple[str, str]] = []
    for name, rx in _FORBIDDEN_PATTERNS:
        m = rx.search(text)
        if m:
            hits.append((name, m.group(0)[:40]))
    return hits


def build_sanitized_shared_payload(run_result: Dict[str, Any], state: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Build sanitized JSON + human-readable Markdown summary for brahaymin/horsey-pod-claude main."""
    ev = run_result["evaluation"]
    clean_json = {
        "strategy": "G-HYP-02-P3",
        "mode": run_result["mode"],
        "timestamp_ct": run_result["timestamp_ct"],
        "session_date": run_result["session_date"],
        "universe": list(UNIVERSE),
        "notional_per_slot": NOTIONAL_PER_SLOT,
        "max_slots": MAX_SLOTS,
        "orders_submitted": run_result["orders_submitted"],
        "kill_flag_set": run_result["kill_flag_set"],
        "active_positions": state.get("positions", {}),
        "realized_pnl": state.get("realized_pnl", 0.0),
        "closed_trades_count": state.get("closed_trades_count", 0),
        "bar_summary": ev["bar_summary"],
        "planned_exits": ev["planned_exits"],
        "planned_entries": ev["planned_entries"],
        "sw60_paused_skips": ev["sw60_paused_skips"],
        "entry_skips": ev["entry_skips"],
        "actions": run_result["actions"],
        "sw60_table": ev["sw60_table"],
    }

    lines = [
        f"# P3 Three-ETF Pullback Paper Runner - {run_result['session_date']}",
        "",
        f"- **Mode:** {run_result['mode']} | **Run time (CT):** {run_result['timestamp_ct']}",
        (
            f"- **Orders submitted:** {run_result['orders_submitted']} | "
            f"**Active slots:** {len(state.get('positions', {}))}/{MAX_SLOTS} | "
            f"**Cumulative Paper P&L (est):** " + "$" + f"{state.get('realized_pnl', 0.0):,.2f}"
        ),
        "",
        "## Close Summary",
        "| Symbol | Close | Ret 1d | Ret 5d | IBS | RSI(2) | SMA200 | Down3 | bleft |",
        "|---|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for sym in UNIVERSE:
        b = ev["bar_summary"][sym]
        lines.append(
            f"| {sym} | " + "$" + f"{b['close']:.2f} | {b['ret1_pct']:+.2f}% | {b['ret5_pct']:+.2f}% | "
            f"{b['ibs']:.3f} | {b['rsi2']:.1f} | " + "$" + f"{b['sma200']:.2f} | {b['down3']} | {b['bleft']} |"
        )

    lines += [
        "",
        "## SW60 Rolling Switch Table (Causal, 60-Session Window)",
        "| Symbol | Sleeve | Status | Reason | Prior N | 60d N | 60d Avg P&L | Triggered Today |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for row in ev["sw60_table"]:
        avg_s = ("$" + f"{row['window_60_avg_pnl']:+.2f}") if row["window_60_avg_pnl"] is not None else "n/a"
        status_s = "ACTIVE" if row["active"] else "PAUSED"
        lines.append(
            f"| {row['symbol']} | {row['sleeve']} ({row['label']}) | {status_s} | {row['reason']} | "
            f"{row['prior_completed_total']} | {row['window_60_count']} | {avg_s} | {row['triggered_today']} |"
        )

    lines += ["", "## Actions & Skips"]
    if not run_result["actions"] and not ev["sw60_paused_skips"] and not ev["entry_skips"]:
        lines.append("- No entries, exits, or skips for this session.")
    else:
        for a in run_result["actions"]:
            lines.append(f"- {a['action']}: {json.dumps(a)}")
        for s in ev["sw60_paused_skips"]:
            lines.append(
                f"- SW60_PAUSED_SKIP: {s['symbol']} {s['sleeve']} ({s['label']}) "
                + "60d_avg=$" + f"{s['window_60_avg_pnl']:+.2f} (n={s['window_60_count']})"
            )
        for s in ev["entry_skips"]:
            lines.append(f"- ENTRY_SKIP ({s['skip_reason']}): {s['symbol']} {s['sleeve']}")

    md_text = "\n".join(lines) + "\n"
    json_text = json.dumps(clean_json, indent=2) + "\n"

    for label, txt in (("json", json_text), ("markdown", md_text)):
        hits = scan_for_forbidden_content(txt)
        if hits:
            raise SharedSyncError(f"Sanitization check failed on {label}: {hits}")
    return clean_json, md_text


def sync_to_shared_repo(
    run_result: Dict[str, Any],
    state: Dict[str, Any],
    run_dir: Path,
    shared_repo: Path = DEFAULT_SHARED_REPO,
    push: bool = False,
) -> Dict[str, Any]:
    """Write sanitized P3 state/logs to brahaymin/horsey-pod-claude main ONLY."""
    repo = Path(shared_repo)
    if not (repo / ".git").exists():
        raise SharedSyncError(f"Shared repo not found at {repo}")

    remote = subprocess.check_output(
        ["git", "-C", str(repo), "remote", "get-url", "origin"], text=True
    ).strip()
    if "horsey-pod-claude" not in remote:
        raise SharedSyncError(f"Refusing to sync to unexpected remote: {remote}")

    branch = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True
    ).strip()
    if branch != "main":
        raise SharedSyncError(f"Refusing to write to branch '{branch}'; must be on 'main'")

    clean_json, md_text = build_sanitized_shared_payload(run_result, state)
    dest_dir = repo / SHARED_SUBDIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    date_str = run_result["session_date"]

    latest_json_path = dest_dir / "latest.json"
    run_json_path = dest_dir / "runs" / f"{date_str}.json"
    latest_md_path = dest_dir / "README.md"
    save_json_atomic(latest_json_path, clean_json)
    save_json_atomic(run_json_path, clean_json)
    latest_md_path.write_text(md_text, encoding="utf-8")

    trades_src = run_dir / "trades.jsonl"
    trades_dst = dest_dir / "trades.jsonl"
    written_rel = [
        str(SHARED_SUBDIR / "latest.json"),
        str(SHARED_SUBDIR / "runs" / f"{date_str}.json"),
        str(SHARED_SUBDIR / "README.md"),
    ]
    if trades_src.exists():
        trades_txt = trades_src.read_text(encoding="utf-8")
        hits = scan_for_forbidden_content(trades_txt)
        if hits:
            raise SharedSyncError(f"Sanitization check failed on trades.jsonl: {hits}")
        trades_dst.write_text(trades_txt, encoding="utf-8")
        written_rel.append(str(SHARED_SUBDIR / "trades.jsonl"))

    commit_sha = None
    if push:
        subprocess.run(["git", "-C", str(repo), "fetch", "origin", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "--", *written_rel], check=True)
        diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
        if diff.returncode != 0:
            msg = f"p3 paper runner: sync {date_str} ({run_result['mode']}, orders={run_result['orders_submitted']})"
            subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], check=True)
            subprocess.run(["git", "-C", str(repo), "pull", "--rebase", "origin", "main"], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "origin", "main"], check=True)
            commit_sha = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], text=True
            ).strip()

    return {
        "shared_repo": str(repo),
        "branch": branch,
        "written": written_rel,
        "pushed": bool(push and commit_sha),
        "commit_sha": commit_sha,
    }


# ---------------------------------------------------------------------------
# Pretty Terminal Report
# ---------------------------------------------------------------------------
def parse_session_window(
    calendar_entries: Sequence[Dict[str, Any]],
    as_of_date: date,
) -> Optional[Dict[str, Any]]:
    """Parse /v2/calendar open/close for as_of_date (America/New_York -> America/Chicago).
    Returns None when as_of_date is not an NYSE trading day (holiday or weekend)."""
    target = as_of_date.isoformat()
    row = next((r for r in (calendar_entries or []) if str(r.get("date") or "")[:10] == target), None)
    if row is None:
        return None
    open_et_s = str(row.get("open") or "09:30").strip()
    close_et_s = str(row.get("close") or "16:00").strip()
    oh, om = (int(x) for x in open_et_s.split(":")[:2])
    ch, cm = (int(x) for x in close_et_s.split(":")[:2])
    open_dt_ny = datetime(as_of_date.year, as_of_date.month, as_of_date.day, oh, om, tzinfo=NY)
    close_dt_ny = datetime(as_of_date.year, as_of_date.month, as_of_date.day, ch, cm, tzinfo=NY)
    open_dt_ct = open_dt_ny.astimezone(CT)
    close_dt_ct = close_dt_ny.astimezone(CT)
    is_early_close = (ch, cm) < (16, 0)
    return {
        "date": target,
        "open_et": f"{oh:02d}:{om:02d}",
        "close_et": f"{ch:02d}:{cm:02d}",
        "session_open_ct": open_dt_ct.strftime("%H:%M"),
        "session_close_ct": close_dt_ct.strftime("%H:%M"),
        "open_dt_ct": open_dt_ct,
        "close_dt_ct": close_dt_ct,
        "is_early_close": is_early_close,
    }


def _parse_clock_ct(clock: Optional[Dict[str, Any]]) -> Optional[datetime]:
    ts = (clock or {}).get("timestamp")
    if not ts:
        return None
    try:
        s = str(ts).replace("Z", "+00:00")
        return datetime.fromisoformat(s).astimezone(CT)
    except Exception:
        return None


def check_market_session_guard(
    as_of_date: date,
    calendar_entries: Optional[Sequence[Dict[str, Any]]],
    execute: bool,
    now_ct: Optional[datetime] = None,
    clock: Optional[Dict[str, Any]] = None,
    calendar_error: Optional[str] = None,
    clock_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Holiday and early-close safety guard for P3 runner.
    Fail-closed on holidays, closed market, after early-close, or calendar/clock errors on --execute."""
    base = {
        "allowed": False,
        "status": "skipped_market_closed",
        "is_trading_day": False,
        "session_open_ct": None,
        "session_close_ct": None,
        "is_early_close": False,
        "reason": None,
    }
    if calendar_error:
        return dict(base, status="skipped_calendar_error", reason=f"Alpaca /v2/calendar error: {calendar_error}")
    win = parse_session_window(calendar_entries or [], as_of_date)
    if win is None:
        return dict(
            base,
            status="skipped_market_closed_holiday",
            is_trading_day=False,
            reason=f"{as_of_date.isoformat()} is not an NYSE trading day (holiday or weekend)",
        )
    base.update(
        is_trading_day=True,
        session_open_ct=win["session_open_ct"],
        session_close_ct=win["session_close_ct"],
        is_early_close=win["is_early_close"],
    )
    if not execute:
        return dict(base, allowed=True, status="ok", reason="dry_run_trading_day")
    if clock_error:
        return dict(base, status="skipped_clock_error", reason=f"Alpaca /v2/clock error: {clock_error}")
    if not isinstance(clock, dict):
        return dict(base, status="skipped_clock_error", reason="Alpaca /v2/clock returned empty/invalid payload")
    now = now_ct if now_ct is not None else (_parse_clock_ct(clock) or datetime.now(CT))
    if now.tzinfo is None:
        now = now.replace(tzinfo=CT)
    else:
        now = now.astimezone(CT)
    if now.date() != as_of_date:
        return dict(
            base,
            status="skipped_market_closed",
            reason=f"Current date ({now.date().isoformat()}) does not match target session ({as_of_date.isoformat()})",
        )
    if now < win["open_dt_ct"]:
        return dict(
            base,
            status="skipped_before_open",
            reason=f"Current time {now.strftime('%H:%M')} CT is before session open {win['session_open_ct']} CT",
        )
    if now >= win["close_dt_ct"]:
        st = "skipped_after_early_close" if win["is_early_close"] else "skipped_market_closed"
        return dict(
            base,
            status=st,
            reason=(
                f"Current time {now.strftime('%H:%M')} CT is at/after "
                f"{'early ' if win['is_early_close'] else ''}close {win['session_close_ct']} CT"
            ),
        )
    if not bool(clock.get("is_open")):
        return dict(
            base,
            status="skipped_market_closed",
            reason="Alpaca /v2/clock reports market is closed (is_open=false)",
        )
    return dict(base, allowed=True, status="ok", reason="market_open_within_session")


def format_report(run_result: Dict[str, Any]) -> str:
    ev = run_result.get("evaluation")
    open_s = run_result.get("session_open_ct") or "n/a"
    close_s = run_result.get("session_close_ct") or "n/a"
    early_s = " (EARLY CLOSE)" if run_result.get("is_early_close") else ""
    lines = [
        "=== G-HYP-02 (P3) Three-ETF Pullback Paper Runner ===",
        f"Mode: {run_result['mode']} | Status: {run_result.get('status', 'ok')} | Session: {run_result['session_date']} ({open_s}-{close_s} CT{early_s}) | Run CT: {run_result['timestamp_ct']}",
        f"Kill flag set: {run_result['kill_flag_set']} | Orders submitted: {run_result['orders_submitted']}",
    ]
    if ev is None:
        lines.append(f"Skipped: {run_result.get('skip_reason') or run_result.get('status')}")
        return "\n".join(lines)
    lines = [
        "=== G-HYP-02 (P3) Three-ETF Pullback Paper Runner ===",
        f"Mode: {run_result['mode']} | Status: {run_result.get('status', 'ok')} | Session: {run_result['session_date']} ({open_s}-{close_s} CT{early_s}) | Run CT: {run_result['timestamp_ct']}",
        f"Kill flag set: {run_result['kill_flag_set']} | Orders submitted: {run_result['orders_submitted']}",
        "",
        "--- Daily Bars Summary ---",
    ]
    for sym in UNIVERSE:
        b = ev["bar_summary"][sym]
        lines.append(
            f"  {sym}: date={b['date']} n={b['bars_loaded']} C={b['close']:.2f} "
            f"ret1={b['ret1_pct']:+.2f}% ret5={b['ret5_pct']:+.2f}% IBS={b['ibs']:.3f} "
            f"RSI2={b['rsi2']:.1f} SMA5={b['sma5']:.2f} SMA20={b['sma20']:.2f} "
            f"SMA200={b['sma200']:.2f} down3={b['down3']} dow={b['dow']} bday={b['bday']} bleft={b['bleft']}"
        )

    lines.append("")
    lines.append("--- SW60 Rolling Switch Table (Causal, 60-Session Window) ---")
    lines.append(f"  {'SYM':<4} {'SLV':<4} {'STATUS':<7} {'PRIOR':>5} {'60d_N':>5} {'60d_AVG':>10} {'TRIG':<5} {'REASON'}")
    for row in ev["sw60_table"]:
        avg_s = ("$" + f"{row['window_60_avg_pnl']:+.2f}") if row["window_60_avg_pnl"] is not None else "n/a"
        status_s = "ACTIVE" if row["active"] else "PAUSED"
        trig_s = "YES" if row["triggered_today"] else "no"
        lines.append(
            f"  {row['symbol']:<4} {row['sleeve']:<4} {status_s:<7} {row['prior_completed_total']:>5} "
            f"{row['window_60_count']:>5} {avg_s:>10} {trig_s:<5} {row['reason']}"
        )

    lines.append("")
    lines.append(f"--- Planned Exits ({len(ev['planned_exits'])}) ---")
    for x in ev["planned_exits"]:
        lines.append(f"  SELL {x['symbol']} x{x['qty']} ({x['sleeve']}) est_pnl=" + "$" + f"{x['est_pnl']:+.2f} | {x['reason']}")

    lines.append(f"--- Planned Entries ({len(ev['planned_entries'])}) ---")
    for x in ev["planned_entries"]:
        lines.append(
            f"  BUY  {x['symbol']} x{x['qty']} @ ~" + "$" + f"{x['close_price']:.2f} (" + "$" + f"{x['est_notional']:,.2f}) "
            f"sleeve={x['sleeve']} ({x['label']})"
        )

    lines.append(f"--- SW60-Paused Skips ({len(ev['sw60_paused_skips'])}) ---")
    for x in ev["sw60_paused_skips"]:
        lines.append(
            f"  SKIP {x['symbol']} {x['sleeve']} ({x['label']}) | 60d_avg=" + "$" + f"{x['window_60_avg_pnl']:+.2f} (n={x['window_60_count']})"
        )

    lines.append(f"--- Slot/Capacity Skips ({len(ev['entry_skips'])}) ---")
    for x in ev["entry_skips"]:
        lines.append(f"  SKIP {x['symbol']} {x['sleeve']} | {x['skip_reason']}")

    lines.append(f"--- Execution Actions ({len(run_result['actions'])}) ---")
    for a in run_result["actions"]:
        lines.append(f"  {a}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main CLI
# ---------------------------------------------------------------------------
def run_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="G-HYP-02 (P3) Three-ETF Pullback Paper Runner (Alpaca PAPER ONLY)"
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate signals, SW60 switch, and sizing without placing any orders (default).",
    )
    mode_grp.add_argument(
        "--execute",
        action="store_true",
        help="Submit paper market orders on paper-api.alpaca.markets and persist state.",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Optional YYYY-MM-DD evaluation date (defaults to latest available session).",
    )
    parser.add_argument(
        "--feed",
        type=str,
        default="iex",
        choices=("iex", "sip"),
        help="Alpaca market data feed (default: iex).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Horsey repo root (default: HORSEY_ROOT or repo parent).",
    )
    parser.add_argument(
        "--sync-shared",
        action="store_true",
        help="Mirror sanitized state/logs into /workspace/claude-handoff-repo/shared/desk-pod/p3_etf_pullback/ (main only).",
    )
    parser.add_argument(
        "--push-shared",
        action="store_true",
        help="With --sync-shared, commit and push sanitized P3 logs to brahaymin/horsey-pod-claude main.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output in addition to summary.",
    )
    args = parser.parse_args(argv)

    root = Path(args.root)
    run_dir = default_run_dir(root)
    creds = load_alpaca_env(root)
    client = AlpacaPaperClient(creds["key_id"], creds["secret"], base_url=creds["base_url"])

    as_of_date = date.fromisoformat(args.as_of) if args.as_of else datetime.now(CT).date()
    start_date = as_of_date - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    cal_end = date(as_of_date.year + (1 if as_of_date.month == 12 else 0), (as_of_date.month % 12) + 1, 28)

    calendar_entries: Optional[List[Dict[str, Any]]] = None
    calendar_error: Optional[str] = None
    try:
        calendar_entries = client.get_calendar_entries(start_date, cal_end)
    except Exception as exc:
        calendar_error = str(exc)[:200]

    clock_data: Optional[Dict[str, Any]] = None
    clock_error: Optional[str] = None
    if args.execute and calendar_error is None:
        try:
            clock_data = client.get_clock()
        except Exception as exc:
            clock_error = str(exc)[:200]

    guard = check_market_session_guard(
        as_of_date=as_of_date,
        calendar_entries=calendar_entries,
        execute=bool(args.execute),
        now_ct=datetime.now(CT),
        clock=clock_data,
        calendar_error=calendar_error,
        clock_error=clock_error,
    )

    if not guard["allowed"]:
        killed = RO.is_killed([run_dir], root=root)
        result = {
            "status": guard["status"],
            "mode": "execute_skipped" if args.execute else "dry_run_skipped",
            "timestamp_ct": datetime.now(CT).isoformat(timespec="seconds"),
            "session_date": as_of_date.isoformat(),
            "session_open_ct": guard["session_open_ct"],
            "session_close_ct": guard["session_close_ct"],
            "is_early_close": guard["is_early_close"],
            "kill_flag_set": bool(killed),
            "orders_submitted": 0,
            "skip_reason": guard["reason"],
            "actions": [{"action": guard["status"].upper(), "reason": guard["reason"]}],
            "evaluation": None,
        }
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(format_report(result))
        return 0

    calendar_dates = sorted(date.fromisoformat(r["date"]) for r in (calendar_entries or []) if r.get("date"))
    snapshots = client.get_snapshots(UNIVERSE, feed=args.feed)

    bars_by_sym: Dict[str, pd.DataFrame] = {}
    for sym in UNIVERSE:
        raw_bars = client.get_daily_bars(sym, start=start_date, end=as_of_date, feed=args.feed)
        snap_daily = (snapshots.get(sym) or {}).get("dailyBar")
        bars_by_sym[sym] = prepare_bars_df(
            raw_bars,
            calendar_dates=calendar_dates,
            as_of=as_of_date,
            snapshot_bar=snap_daily,
        )

    state = load_state(run_dir)
    evaluation = evaluate_p3_session(bars_by_sym, state.get("positions", {}))
    result = execute_p3_session(
        client=client,
        evaluation=evaluation,
        state=state,
        run_dir=run_dir,
        root=root,
        execute=bool(args.execute),
    )
    result["status"] = guard["status"]
    result["session_open_ct"] = guard["session_open_ct"]
    result["session_close_ct"] = guard["session_close_ct"]
    result["is_early_close"] = guard["is_early_close"]

    if args.sync_shared:
        sync_info = sync_to_shared_repo(
            run_result=result,
            state=state,
            run_dir=run_dir,
            shared_repo=DEFAULT_SHARED_REPO,
            push=bool(args.push_shared),
        )
        result["shared_sync"] = sync_info

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result))
        if result.get("shared_sync"):
            print("\n--- Shared Repo Sync ---")
            print(json.dumps(result["shared_sync"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
