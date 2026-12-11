#!/usr/bin/env python3
"""Ticker gamma monitor: IWM parity with the SPY gamma monitor, plus SPY/IWM OI archive and fixed-time walls.

Data only. No trade ideas, no directional calls, no broker orders (Alpaca is read for IEX bars only).
GEX sign convention is unverified: walls / zero-gamma / net GEX are LEVELS ONLY and never set the regime.

Run with the monitor venv (scipy for the zero-gamma model):
  /workspace/spy_gamma_venv/bin/python scripts/ticker_gamma_monitor.py --mode full  --tickers IWM
  /workspace/spy_gamma_venv/bin/python scripts/ticker_gamma_monitor.py --mode walls --tickers SPY,IWM   # 13:30/14:00/14:30/14:45/15:00 CT
  /workspace/spy_gamma_venv/bin/python scripts/ticker_gamma_monitor.py --mode oi    --tickers SPY,IWM   # after the morning OCC OI update
  /workspace/spy_gamma_venv/bin/python scripts/ticker_gamma_monitor.py --mode auto                      # hook inside each SPY snapshot run

Outputs (all local, under gitignored pod/market_data/):
  gamma/<T>/latest.json            compact display doc (vault + dashboard)
  gamma/<T>/engine_feed.json       engine-facing walls + 5m RVOL curves (same field names as SPY latest.json summary)
  gamma/<T>/timeseries.jsonl       one flat row per run
  gamma/<T>/archive/YYYY/MM/DD/HHMM-ct-<tag>.json.gz   full snapshot incl. strike profile (not in the vault)
  oi_archive/<T>/YYYY/MM/YYYY-MM-DD/HHMM-ct-<tag>.csv.gz   strike x expiry OI, <=45 DTE (not in the vault)
  walls_fixed/YYYY-MM-DD.jsonl     fixed-time SPY + IWM walls with distance in expected moves
  bars/<T>/YYYY-MM-DD_5m_iex.json.gz  Alpaca IEX 5-minute bars (data API only)
  bars/KRE|HYG/YYYY-MM-DD_1m_iex.json.gz  Alpaca IEX 1-minute bars (decoupling monitor input)
  feeds/latest.json, feeds/history.jsonl   RVX, RTY proxy, Russell cash, HYG, KRE, KRE minus SPY, 2-year yield (FRED daily +
                                           ZT=F intraday futures proxy), HY credit spread (FRED)

Free sources only: Cboe delayed quotes/chains, Yahoo Finance (yfinance), FRED (DGS2), Alpaca IEX (paper keys, data API).
RTY proxy choice: Yahoo RTY=F (front-month CME E-mini Russell 2000, ~10 min delayed, includes Globex hours), the same
source the SPY monitor already uses for ES/NQ/RTY; Cboe Russell 2000 cash index is kept beside it as a cross-check.
"""
import argparse, csv, datetime as dt, gzip, io, json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _ticker_gamma_core as core  # noqa: E402

ROOT = HERE.parent
OUT = ROOT / "pod" / "market_data"
RAW = Path("/workspace/ticker_gamma_data")
RATE = 0.04
DIV = {"SPY": 0.012, "IWM": 0.011}


def _m():
    import spy_gamma_monitor as m  # heavy: numpy/pandas/scipy/yfinance (monitor venv)
    return m


def atomic_write(path, text):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8"); os.replace(tmp, path)


def append_jsonl(path, row, dedupe_key=None):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                if dedupe_key and all(r.get(k) == row.get(k) for k in dedupe_key):
                    continue
                rows.append(r)
    rows.append(row)
    atomic_write(path, "".join(json.dumps(r, default=str) + "\n" for r in rows))


def cboe_json(path, errors, cache_name=None):
    m = _m()
    try:
        r = m.cboe_request(m.BASE + path)
        if r.status_code != 200:
            errors.append({"source": "Cboe " + path, "error": "HTTP %s" % r.status_code}); return None
        j = r.json()
        if cache_name:
            RAW.mkdir(parents=True, exist_ok=True); (RAW / cache_name).write_bytes(r.content)
        return j
    except Exception as e:
        errors.append({"source": "Cboe " + path, "error": str(e)[:200]}); return None


def chain_for(ticker, now, errors):
    j = cboe_json("options/%s.json" % ticker, errors, cache_name="cboe_%s_options.json" % ticker)
    if not j:
        return None
    rows, excl = core.parse_chain(j, now, ticker)
    und = {k: v for k, v in (j.get("data") or {}).items() if k != "options"}
    spot = core._f(und.get("current_price")) or core._f(und.get("close"))
    ts = j.get("timestamp")
    try:
        ts_utc = dt.datetime.fromisoformat(str(ts)).replace(tzinfo=core.UTC)
    except Exception:
        ts_utc = None
    return {"rows": rows, "excluded": excl, "underlying": und, "spot": spot, "chain_timestamp": ts,
            "chain_timestamp_ct": ts_utc.astimezone(core.CT).strftime("%Y-%m-%dT%H:%M:%S%z") if ts_utc else None}


def summaries_for(ch, now, ticker, flip_scopes=("next_session", "second_expiry", "upcoming_45d", "monthly_opex", "upcoming_all"), errors=None):
    m = _m()
    asof = now.astimezone(core.NY).date()
    groups, meta = core.build_groups(ch["rows"], asof)
    spot = ch["spot"]; out = {}
    for k in core.SCOPE_KEYS:
        rows = groups[k]
        if not rows:
            out[k] = None; continue
        zg = None
        if k in flip_scopes:
            try:
                zg = m.flip_model(rows, spot, now, RATE, DIV.get(ticker, 0.012)).get("zero_gamma_level")
            except Exception as e:
                (errors if errors is not None else []).append({"source": "zero-gamma model", "scope": k, "error": str(e)[:200]})
        out[k] = core.scope_summary(rows, spot, zg)
    return out, groups, meta


def yahoo(symbol, errors, intraday=None):
    import yfinance as yf
    try:
        t = yf.Ticker(symbol)
        h = t.history(period="2y", auto_adjust=False, timeout=20)
        meta = dict(t.history_metadata or {})
        intra = t.history(period=intraday[0], interval=intraday[1], prepost=intraday[2], timeout=20) if intraday else None
        return h, meta, intra
    except Exception as e:
        errors.append({"source": "Yahoo " + symbol, "error": str(e)[:200]}); return None, {}, None


def compact_metrics(mt):
    if not isinstance(mt, dict) or not mt.get("close"):
        return None
    keep = {k: mt.get(k) for k in ("session", "close", "previous_close", "open", "high", "low", "volume", "volume_vs_prior_20")}
    keep["returns_pct"] = mt.get("returns_pct")
    keep["sma"] = {n: {"value": v.get("value"), "distance_pct": v.get("distance_pct")} for n, v in (mt.get("sma") or {}).items()}
    return keep


def quote_compact(j, label, source):
    if not j:
        return None
    d = j.get("data") or {}
    return {"label": label, "source": source, "last": core._f(d.get("current_price")), "prev_close": core._f(d.get("prev_day_close")),
            "change": core._f(d.get("price_change")), "change_pct": core._f(d.get("price_change_percent")),
            "high": core._f(d.get("high")), "low": core._f(d.get("low")), "feed_time_utc": j.get("timestamp")}


def fred_series(series, errors, n=30):
    import requests
    try:
        r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            errors.append({"source": "FRED " + series, "error": "HTTP %s" % r.status_code}); return None
        pts = []
        for row in list(csv.reader(io.StringIO(r.text)))[1:]:
            if len(row) >= 2:
                v = core._f(row[1])
                if v is not None:
                    pts.append((row[0], v))
        return pts[-n:]
    except Exception as e:
        errors.append({"source": "FRED " + series, "error": str(e)[:200]}); return None


def build_feeds(now, errors, iwm_metrics=None):
    m = _m()
    asof = now.astimezone(core.NY).date()
    feeds = {"generated_at_utc": now.isoformat(), "timestamp_ct": now.astimezone(core.CT).strftime("%Y-%m-%dT%H:%M:%S%z")}
    feeds["rvx"] = quote_compact(cboe_json("quotes/_RVX.json", errors), "Russell 2000 volatility index (RVX)", "Cboe delayed quote")
    feeds["russell_cash"] = quote_compact(cboe_json("quotes/_RUT.json", errors), "Russell 2000 index (cash)", "Cboe delayed quote")
    for sym, lab in (("HYG", "High-yield corporate bond ETF (HYG)"), ("KRE", "Regional bank ETF (KRE)")):
        q = quote_compact(cboe_json("quotes/%s.json" % sym, errors), lab, "Cboe delayed quote")
        h, _, _ = yahoo(sym, errors)
        mt = m.metrics(h, asof) if h is not None else None
        if q is not None:
            q["returns_pct"] = (mt or {}).get("returns_pct")
            if iwm_metrics and (mt or {}).get("returns_pct") and iwm_metrics.get("returns_pct"):
                q["vs_iwm_pp"] = {n: (mt["returns_pct"][n] - iwm_metrics["returns_pct"][n])
                                  for n in ("1", "5", "20") if mt["returns_pct"].get(n) is not None and iwm_metrics["returns_pct"].get(n) is not None}
        feeds[sym.lower()] = q
    # RTY proxy: Yahoo RTY=F (front-month E-mini Russell 2000, ~10 min delayed, Globex hours included)
    h, meta, intra = yahoo("RTY=F", errors, intraday=("5d", "5m", True))
    rty = {"label": "Russell 2000 futures (E-mini, front month)", "source": "Yahoo Finance RTY=F, about 10 min delayed",
           "last": core._f(meta.get("regularMarketPrice")), "quote_time": str(meta.get("regularMarketTime"))}
    try:
        mt = m.metrics(h, asof) if h is not None else {}
        rty["prior_daily_close"] = mt.get("previous_close") if mt.get("session") == asof.isoformat() else mt.get("close")
        if rty["last"] and rty["prior_daily_close"]:
            rty["change_pct"] = (rty["last"] / rty["prior_daily_close"] - 1) * 100
        if intra is not None and not intra.empty:
            idx = intra.index.tz_convert(core.CT); loc = now.astimezone(core.CT)
            start = dt.datetime.combine(loc.date(), dt.time(17), core.CT)
            if loc.hour < 17:
                start -= dt.timedelta(days=1)
            bars = intra[(idx >= start) & (idx <= loc)]
            if not bars.empty:
                rty["session_high"] = float(bars.High.max()); rty["session_low"] = float(bars.Low.min())
                rty["session_start_ct"] = start.strftime("%Y-%m-%dT%H:%M:%S%z")
    except Exception as e:
        errors.append({"source": "RTY proxy", "error": str(e)[:200]})
    feeds["rty_futures"] = rty
    # 2-year intraday proxy: CBOT 2-year T-note futures price (moves opposite to the yield)
    h2, meta2, _ = yahoo("ZT=F", errors)
    try:
        mt2 = m.metrics(h2, asof) if h2 is not None else {}
        last2 = core._f(meta2.get("regularMarketPrice"))
        ref2 = mt2.get("previous_close") if mt2.get("session") == asof.isoformat() else mt2.get("close")
        feeds["zt_futures"] = {"label": "2-year Treasury note futures (price, moves opposite to the yield)", "source": "Yahoo Finance ZT=F, delayed",
                               "last": last2, "prior_daily_close": ref2, "change_pct": (last2 / ref2 - 1) * 100 if last2 and ref2 else None,
                               "quote_time": str(meta2.get("regularMarketTime"))}
    except Exception as e:
        errors.append({"source": "2-year futures", "error": str(e)[:200]})
    # KRE vs SPY decoupling read (same-day, Cboe delayed quotes)
    spyq = quote_compact(cboe_json("quotes/SPY.json", errors), "SPY", "Cboe delayed quote")
    if spyq and feeds.get("kre") and spyq.get("change_pct") is not None and feeds["kre"].get("change_pct") is not None:
        feeds["kre_minus_spy_pct"] = feeds["kre"]["change_pct"] - spyq["change_pct"]
    hy = fred_series("BAMLH0A0HYM2", errors)
    if hy:
        feeds["hy_oas"] = {"label": "High-yield credit spread (ICE BofA HY OAS)", "source": "FRED BAMLH0A0HYM2 (daily, about a 1-day lag)",
                           "date": hy[-1][0], "value_pct": hy[-1][1], "change_1d_bp": round((hy[-1][1] - hy[-2][1]) * 100, 1) if len(hy) > 1 else None,
                           "change_5d_bp": round((hy[-1][1] - hy[-6][1]) * 100, 1) if len(hy) > 5 else None}
    pts = fred_series("DGS2", errors)
    if pts:
        last = pts[-1]
        def bp(k):
            return round((last[1] - pts[-1 - k][1]) * 100, 1) if len(pts) > k else None
        feeds["us2y"] = {"label": "2-year Treasury yield", "source": "FRED DGS2 (daily, published with about a 1-day lag)",
                         "date": last[0], "value_pct": last[1], "change_1d_bp": bp(1), "change_5d_bp": bp(5)}
    else:
        feeds["us2y"] = None
    return feeds


def alpaca_bars_today(ticker, now, errors, timeframe="5Min"):
    """Alpaca IEX 5-minute bars for today's session (data API, read-only)."""
    try:
        import importlib.util as ilu
        spec = ilu.spec_from_file_location("_pe_data", str(HERE / "pod_engine.py"))
        pe = ilu.module_from_spec(spec); spec.loader.exec_module(pe)
        d = now.astimezone(core.NY).date()
        start = dt.datetime.combine(d, dt.time(9, 30), core.NY).astimezone(core.UTC)
        if now < start:
            return None
        data = pe.alpaca_request("GET", pe.ALPACA_DATA_HOST, "/v2/stocks/%s/bars" % ticker,
                                 params={"timeframe": timeframe, "feed": "iex", "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                         "limit": 10000, "adjustment": "raw", "sort": "asc"}, timeout=25)
        bars = [{"t": b.get("t"), "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b.get("v", 0)} for b in (data or {}).get("bars") or []]
        return {"source": "Alpaca IEX (data API, paper keys)", "session": d.isoformat(), "bars": bars}
    except Exception as e:
        errors.append({"source": "Alpaca IEX bars " + ticker, "error": str(e)[:200]}); return None


def day_dir(base, now_ct):
    return Path(base) / now_ct.strftime("%Y") / now_ct.strftime("%m") / now_ct.strftime("%Y-%m-%d")


def write_oi_archive(ticker, ch, now, tag):
    now_ct = now.astimezone(core.CT)
    rows = core.oi_rows(ch["rows"])
    p = day_dir(OUT / "oi_archive" / ticker, now_ct) / ("%s-ct-%s.csv.gz" % (now_ct.strftime("%H%M"), tag))
    p.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO(); w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()) if rows else ["expiry"]); w.writeheader()
    for r in rows:
        w.writerow(r)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(buf.getvalue())
    fp = core.oi_fingerprint([r for r in ch["rows"] if r["dte"] <= 45])
    idx = OUT / "oi_archive" / "index.jsonl"
    prev = None
    if idx.exists():
        for ln in idx.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("ticker") == ticker and r.get("date") != now_ct.date().isoformat():
                prev = r
    row = {"ticker": ticker, "date": now_ct.date().isoformat(), "time_ct": now_ct.strftime("%H:%M"), "tag": tag,
           "rows": len(rows), "total_oi_45d": fp, "chain_timestamp_ct": ch.get("chain_timestamp_ct"),
           "oi_changed_vs_prior_day": (None if prev is None else fp != prev.get("total_oi_45d"))}
    append_jsonl(idx, row, dedupe_key=("ticker", "date", "tag"))
    return row


def oi_archived(ticker, now_ct, tag):
    idx = OUT / "oi_archive" / "index.jsonl"
    if not idx.exists():
        return False
    d = now_ct.date().isoformat()
    for ln in idx.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(ln)
        except Exception:
            continue
        if r.get("ticker") == ticker and r.get("date") == d and r.get("tag") == tag:
            return True
    return False


def fixed_walls(tickers, now, slot, chains, errors):
    now_ct = now.astimezone(core.CT); out = []
    for t in tickers:
        ch = chains.get(t) or chain_for(t, now, errors)
        if not ch or not ch["rows"]:
            continue
        chains[t] = ch
        sm, groups, meta = summaries_for(ch, now, t, flip_scopes=("next_session", "upcoming_45d"), errors=errors)
        em = core.atm_straddle_em(groups["next_session"], ch["spot"])
        row = {"ticker": t, "date": now_ct.date().isoformat(), "slot_ct": slot or now_ct.strftime("%H:%M"),
               "captured_ct": now_ct.strftime("%Y-%m-%dT%H:%M:%S%z"), "chain_timestamp_ct": ch["chain_timestamp_ct"],
               "spot": ch["spot"], "em_1sigma": (em or {}).get("em_1sigma"),
               "walls": core.wall_levels({k: sm.get(k) for k in ("next_session", "second_expiry", "upcoming_45d", "monthly_opex")}, ch["spot"], (em or {}).get("em_1sigma")),
               "note": core.LEVELS_ONLY_NOTE}
        append_jsonl(OUT / "walls_fixed" / (now_ct.date().isoformat() + ".jsonl"), row, dedupe_key=("ticker", "slot_ct"))
        out.append(row)
    return out


def full_snapshot(ticker, now, errors, tag=None, chains=None):
    m = _m()
    now_ct = now.astimezone(core.CT)
    tag = tag or core.run_tag(now_ct)
    ch = (chains or {}).get(ticker) or chain_for(ticker, now, errors)
    if not ch or not ch["rows"]:
        raise RuntimeError("%s option chain unavailable" % ticker)
    if chains is not None:
        chains[ticker] = ch
    sm, groups, meta = summaries_for(ch, now, ticker, errors=errors)
    spot = ch["spot"]
    em = core.atm_straddle_em(groups["next_session"], spot)
    emv = (em or {}).get("em_1sigma")
    asof = now.astimezone(core.NY).date()
    h, ymeta, intra5 = yahoo(ticker, errors, intraday=("60d", "5m", False))
    mt = m.metrics(h, asof) if h is not None else {}
    if mt.get("session") and mt.get("session") != asof.isoformat():
        asof_used = dt.date.fromisoformat(mt["session"])
    else:
        asof_used = asof
    try:
        rv = m.spy_5m_feed(intra5, now) if intra5 is not None else {"status": "unavailable_no_5m_bars"}
    except Exception as e:
        rv = {"status": "error"}; errors.append({"source": "RVOL", "error": str(e)[:200]})
    hs, _, _ = yahoo("SPY", errors)
    spy_mt = m.metrics(hs, asof_used) if hs is not None else {}
    def chg_today(x):
        return (x["close"] / x["open"] - 1) * 100 if x.get("close") and x.get("open") and x.get("session") == asof.isoformat() else None
    gbs = {}
    for k in ("next_session", "upcoming_45d"):
        try:
            gbs[k] = m.gex_by_spot(groups[k], spot, now, RATE, DIV.get(ticker, 0.012), center=spot, live_spot=spot, step=0.5)
        except Exception as e:
            errors.append({"source": "net GEX by spot", "scope": k, "error": str(e)[:200]})
    today_iso = asof.isoformat()
    ts_ct = now_ct.strftime("%Y-%m-%dT%H:%M:%S%z")
    scopes = {}
    for k, s in sm.items():
        if s is None:
            scopes[k] = None; continue
        c = {kk: vv for kk, vv in s.items() if kk != "profile"}
        c["totals"] = {kk: s["totals"].get(kk) for kk in ("net_gex", "call_gex", "put_gex", "call_oi", "put_oi", "put_call_oi_ratio", "put_call_volume_ratio", "call_gamma_share")}
        c["call_wall_em"] = core.dist_em(s.get("call_wall"), spot, emv)
        c["put_wall_em"] = core.dist_em(s.get("put_wall"), spot, emv)
        c["zero_gamma_em"] = core.dist_em(s.get("zero_gamma"), spot, emv)
        scopes[k] = c
    e30 = core.nearest_dte_expiry(ch["rows"], 30)
    skew = {"next": core.skew(groups["next_session"], spot), "d30": core.skew([r for r in ch["rows"] if r["expiry"] == e30], spot) if e30 else None,
            "label": "25-delta put and call IV vs at-the-money IV, from the Cboe chain's own IVs"}
    opex = sm.get("monthly_opex")
    tags = []
    if opex and (opex["totals"].get("call_gamma_share") or 0) >= 0.75:
        tags.append("Call-heavy monthly expiry (call share of expiring gamma at least 75%)")
    pin = core.pin_candidate(groups["next_session"], spot, emv, today_iso)
    if pin:
        tags.append("Pin candidate near %g (logged test only)" % pin["strike"])
    doc = {"ticker": ticker, "generated_at_utc": now.isoformat(), "timestamp_ct": ts_ct, "run_tag": tag,
           "chain_timestamp_ct": ch["chain_timestamp_ct"], "spot": spot, "underlying_quote": {k: ch["underlying"].get(k) for k in ("current_price", "close", "prev_day_close", "price_change_percent", "open", "high", "low", "volume", "iv30")},
           "price": compact_metrics(mt), "expected_move": em, "skew": skew, "scopes": scopes, "expiries": meta,
           "profile_45d": core.profile_window(sm["upcoming_45d"]["profile"], spot) if sm.get("upcoming_45d") else [],
           "profile_next": core.profile_window(sm["next_session"]["profile"], spot) if sm.get("next_session") else [],
           "gex_by_spot": {k: {"grid": v.get("grid"), "net_gex_at_live_spot": v.get("net_gex_at_live_spot")} for k, v in gbs.items()},
           "rvol": {kk: rv.get(kk) for kk in ("status", "tod_rvol", "bar_rvol", "last_completed_bar_ct", "cum_volume_today", "avg_cum_volume_same_slot")} | {"sessions": len(rv.get("sessions_used") or [])},
           "breadth_proxy": {"label": "SPY / IWM direction since the open", "value": core.direction_agreement(chg_today(spy_mt or {}), chg_today(mt or {})),
                             "spy_since_open_pct": chg_today(spy_mt or {}), "iwm_since_open_pct": chg_today(mt or {})} if ticker == "IWM" else None,
           "tags": tags, "levels_only_note": core.LEVELS_ONLY_NOTE,
           "sources": ["Cboe delayed option chain and quotes", "Yahoo Finance daily and 5-minute bars", "Alpaca IEX 5-minute bars"],
           "errors": errors[-20:]}
    if ticker == "IWM":
        try:
            doc["feeds"] = build_feeds(now, errors, iwm_metrics=mt)
            atomic_write(OUT / "feeds" / "latest.json", json.dumps(doc["feeds"], indent=1, default=str))
            f = doc["feeds"]
            append_jsonl(OUT / "feeds" / "history.jsonl", {"timestamp_ct": ts_ct, "rvx": (f.get("rvx") or {}).get("last"),
                         "russell_cash": (f.get("russell_cash") or {}).get("last"), "rty_futures": (f.get("rty_futures") or {}).get("last"),
                         "hyg": (f.get("hyg") or {}).get("last"), "kre": (f.get("kre") or {}).get("last"),
                         "us2y_pct": (f.get("us2y") or {}).get("value_pct"), "us2y_date": (f.get("us2y") or {}).get("date"),
                         "zt_futures": (f.get("zt_futures") or {}).get("last"), "hy_oas_pct": (f.get("hy_oas") or {}).get("value_pct"),
                         "kre_minus_spy_pct": f.get("kre_minus_spy_pct")}, dedupe_key=("timestamp_ct",))
        except Exception as e:
            errors.append({"source": "add-on feeds", "error": str(e)[:200]})
    if ticker == "IWM":
        for sym in ("KRE", "HYG"):
            b1 = alpaca_bars_today(sym, now, errors, timeframe="1Min")
            if b1:
                p1 = OUT / "bars" / sym / ("%s_1m_iex.json.gz" % b1["session"]); p1.parent.mkdir(parents=True, exist_ok=True)
                with gzip.open(p1, "wt", encoding="utf-8") as f:
                    json.dump(b1, f)
    bars = alpaca_bars_today(ticker, now, errors)
    if bars:
        bp = OUT / "bars" / ticker / ("%s_5m_iex.json.gz" % bars["session"]); bp.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(bp, "wt", encoding="utf-8") as f:
            json.dump(bars, f)
        doc["iex_bars_today"] = len(bars["bars"])
    tdir = OUT / "gamma" / ticker
    atomic_write(tdir / "latest.json", json.dumps(doc, indent=1, default=str))
    s0, s45 = sm.get("next_session") or {}, sm.get("upcoming_45d") or {}
    engine = {"ticker": ticker, "timestamp_ct": ts_ct,
              "summary": {"timestamp_ct": ts_ct, "price": spot, "call_wall_0dte": s0.get("call_wall"), "put_wall_0dte": s0.get("put_wall"),
                          "call_wall_45d": s45.get("call_wall"), "put_wall_45d": s45.get("put_wall"),
                          "zero_gamma_0dte": s0.get("zero_gamma"), "zero_gamma_45d": s45.get("zero_gamma")},
              "intraday_feed": {"bars_5m": {kk: rv.get(kk) for kk in ("status", "label", "sessions_used", "slot_curves", "tod_rvol", "bar_rvol", "last_completed_bar_ct")}},
              "note": "Engine-facing " + ticker + " feed; field names mirror SPY latest.json summary. " + core.LEVELS_ONLY_NOTE}
    atomic_write(tdir / "engine_feed.json", json.dumps(engine, default=str))
    full = dict(doc, scopes_full={k: (dict(v, profile=v["profile"]) if v else None) for k, v in sm.items()})
    ap = day_dir(tdir / "archive", now_ct) / ("%s-ct-%s.json.gz" % (now_ct.strftime("%H%M"), tag))
    ap.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(ap, "wt", encoding="utf-8") as f:
        json.dump(full, f, default=str)
    append_jsonl(tdir / "timeseries.jsonl", core.flat_row(doc), dedupe_key=("timestamp_ct",))
    return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ticker gamma monitor (data only)")
    ap.add_argument("--mode", choices=("full", "walls", "oi", "auto"), default="full")
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--tag", default=None)
    a = ap.parse_args(argv)
    now = dt.datetime.now(core.UTC); now_ct = now.astimezone(core.CT)
    errors, chains, report = [], {}, {}
    if a.mode == "full":
        for t in (a.tickers or "IWM").split(","):
            d = full_snapshot(t.strip().upper(), now, errors, tag=a.tag, chains=chains)
            report[t] = core.flat_row(d)
    elif a.mode == "walls":
        report["walls"] = fixed_walls([t.strip().upper() for t in (a.tickers or "SPY,IWM").split(",")], now, a.tag or core.fixed_slot(now_ct), chains, errors)
    elif a.mode == "oi":
        for t in (a.tickers or "SPY,IWM").split(","):
            t = t.strip().upper(); ch = chain_for(t, now, errors)
            if ch and ch["rows"]:
                chains[t] = ch; report["oi_" + t] = write_oi_archive(t, ch, now, a.tag or ("am" if now_ct.hour < 12 else "pm"))
    else:  # auto: called from each SPY snapshot run; every step is fail-safe
        try:
            report["IWM"] = core.flat_row(full_snapshot("IWM", now, errors, chains=chains))
        except Exception as e:
            errors.append({"source": "IWM snapshot", "error": str(e)[:200]})
        hm = now_ct.hour * 60 + now_ct.minute
        if now_ct.weekday() < 5:
            tag = "am" if 450 <= hm < 720 else ("pm" if 840 <= hm < 900 else None)  # 07:30-12:00 and 14:00-15:00 CT
            if tag:
                for t in ("SPY", "IWM"):
                    try:
                        if not oi_archived(t, now_ct, tag):
                            ch = chains.get(t) or chain_for(t, now, errors)
                            if ch and ch["rows"]:
                                chains[t] = ch; report["oi_" + t] = write_oi_archive(t, ch, now, tag)
                    except Exception as e:
                        errors.append({"source": "OI archive " + t, "error": str(e)[:200]})
            slot = core.fixed_slot(now_ct)
            if slot:
                try:
                    report["walls"] = fixed_walls(["SPY", "IWM"], now, slot, chains, errors)
                except Exception as e:
                    errors.append({"source": "fixed walls", "error": str(e)[:200]})
    print(json.dumps({"ok": True, "report": report, "errors": errors[-10:]}, default=str)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
