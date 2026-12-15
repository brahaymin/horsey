#!/usr/bin/env python3
"""Horsey AES-256-GCM vault builder (CEO password gate).

Subcommands:
  build         Encrypt app (HTML+JS) + market/pod state into vault/*.enc.json
  build-state   Fast rebuild of vault/state.enc.json only
  activate      Copy vault_gate.html → index.html, gitignore plaintext, build vault
                (does NOT git push — caller decides)

Password resolution (never printed):
  1) HORSEY_VAULT_PASSWORD env
  2) /workspace/horsey/.env.vault  (HORSEY_VAULT_PASSWORD=..., mode 0600)

If password missing: build/build-state exit 0 with a skip notice.
"""
from __future__ import annotations

import argparse, base64, gzip, hashlib, json, os, re, shutil, sys, time
from datetime import datetime, timezone
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
except ImportError:
    print("ERROR: cryptography not installed. Run: /workspace/spy_gamma_venv/bin/pip install cryptography", file=sys.stderr)
    sys.exit(2)

ROOT = Path(os.environ.get("HORSEY_ROOT", Path(__file__).resolve().parents[1]))
VAULT_DIR = ROOT / "vault"
META_PATH = VAULT_DIR / "vault_meta.json"
APP_ENC = VAULT_DIR / "app.enc.json"
STATE_ENC = VAULT_DIR / "state.enc.json"
MANIFEST_PATH = VAULT_DIR / "manifest.json"
UNLOCKED = ROOT / "app_unlocked.html"
GATE_SRC = ROOT / "vault_gate.html"
ENV_VAULT = ROOT / ".env.vault"
ITERATIONS = 600_000
SALT_LEN = 16
IV_LEN = 12


# --- shared repo lock (git/vault hygiene) -------------------------------------------------
# Self-contained (no import-path fragility). Reentrant across child processes via env flag:
# a holder exports HORSEY_REPO_LOCK_HELD=<pid> so subprocesses (vault_crypto, pod_engine) skip re-locking.
import contextlib as _ctxlib, fcntl as _fcntl, time as _time
REPO_SYNC_LOCK = "/tmp/horsey_repo_sync.lock"


@_ctxlib.contextmanager
def repo_sync_lock(lock_path=REPO_SYNC_LOCK, timeout_sec=120, label=""):
    if os.environ.get("HORSEY_REPO_LOCK_HELD"):
        yield True
        return
    fd = open(lock_path, "a+")
    t0 = _time.time(); warned = False
    while True:
        try:
            _fcntl.flock(fd.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if _time.time() - t0 > timeout_sec:
                fd.close()
                raise TimeoutError(f"repo_sync_lock timeout after {timeout_sec}s ({label})")
            if not warned:
                print(f"repo_sync_lock: waiting for {lock_path} ({label})", file=sys.stderr); warned = True
            _time.sleep(1)
    os.environ["HORSEY_REPO_LOCK_HELD"] = str(os.getpid())
    try:
        yield True
    finally:
        os.environ.pop("HORSEY_REPO_LOCK_HELD", None)
        try:
            _fcntl.flock(fd.fileno(), _fcntl.LOCK_UN)
        finally:
            fd.close()
# -------------------------------------------------------------------------------------------


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def b64d(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"))


def load_password() -> str | None:
    pw = (os.environ.get("HORSEY_VAULT_PASSWORD") or "").strip()
    if pw:
        return pw
    if ENV_VAULT.exists():
        for line in ENV_VAULT.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "HORSEY_VAULT_PASSWORD":
                return v.strip().strip('"').strip("'") or None
    return None


def ensure_meta() -> dict:
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    if META_PATH.exists():
        return json.loads(META_PATH.read_text())
    salt = os.urandom(SALT_LEN)
    meta = {
        "v": 1,
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": ITERATIONS,
        "salt": b64e(salt),
        "created_epoch": int(time.time()),
    }
    META_PATH.write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def derive_key(password: str, salt: bytes, iterations: int = ITERATIONS) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password.encode("utf-8"))


def encrypt_blob(password: str, plaintext: bytes, meta: dict | None = None) -> dict:
    meta = meta or ensure_meta()
    salt = b64d(meta["salt"])
    key = derive_key(password, salt, int(meta.get("iter") or ITERATIONS))
    iv = os.urandom(IV_LEN)
    # Gzip plaintext BEFORE AES-GCM (comp:"gzip"); tag still authenticates compressed bytes
    compressed = gzip.compress(plaintext, compresslevel=9)
    ct = AESGCM(key).encrypt(iv, compressed, None)
    return {
        "v": 2,
        "comp": "gzip",
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": int(meta.get("iter") or ITERATIONS),
        "salt": meta["salt"],
        "iv": b64e(iv),
        "ct": b64e(ct),
        "updated_epoch": int(time.time()),
    }


def decrypt_blob(password: str, envelope: dict) -> bytes:
    salt = b64d(envelope["salt"])
    key = derive_key(password, salt, int(envelope.get("iter") or ITERATIONS))
    iv = b64d(envelope["iv"])
    ct = b64d(envelope["ct"])
    plain = AESGCM(key).decrypt(iv, ct, None)
    if envelope.get("comp") == "gzip":
        plain = gzip.decompress(plain)
    return plain



# --- strict JSON (browser JSON.parse compatibility) --------------------------------------
# Python's json writes and reads bare NaN / Infinity / -Infinity, which a browser's JSON.parse
# rejects. A single such token in the decrypted state stops the dashboard from unlocking
# (seen Dec 15, 2026). Builds therefore write non-finite numbers as null, and verify fails on
# any payload a browser would reject.
import math as _math


def sanitize_nonfinite(val, counter=None):
    """Return a copy of val with NaN / Infinity / -Infinity (floats) replaced by None."""
    if isinstance(val, float) and not _math.isfinite(val):
        if counter is not None:
            counter[0] += 1
        return None
    if isinstance(val, dict):
        return {k: sanitize_nonfinite(v, counter) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [sanitize_nonfinite(v, counter) for v in val]
    # numpy scalars etc.: convert non-finite numbers without importing numpy
    if not isinstance(val, (str, bytes, int, bool)) and val is not None and hasattr(val, "item"):
        try:
            item = val.item()
        except Exception:
            return val
        if isinstance(item, float) and not _math.isfinite(item):
            if counter is not None:
                counter[0] += 1
            return None
    return val


def dumps_strict(payload, **kw) -> str:
    """json.dumps after replacing non-finite numbers with null; never emits NaN/Infinity."""
    counter = [0]
    clean = sanitize_nonfinite(payload, counter)
    if counter[0]:
        print(f"vault build: wrote {counter[0]} non-finite number(s) as null", file=sys.stderr)
    return json.dumps(clean, allow_nan=False, **kw)


def _reject_constant(name):
    raise ValueError(f"non-strict JSON constant {name} (browser JSON.parse would reject it)")


def loads_strict(text):
    """json.loads that raises ValueError on NaN / Infinity / -Infinity, like JSON.parse."""
    return json.loads(text, parse_constant=_reject_constant)


def strict_json_problems() -> list:
    """Decrypted vault payloads (app, state, encrypted .json snapshots) that are not strict JSON."""
    pw = load_password()
    problems = []
    targets = [("vault/app.enc.json", APP_ENC), ("vault/state.enc.json", STATE_ENC)]
    if SNAP_ENC_DIR.exists():
        for p in sorted(SNAP_ENC_DIR.rglob("*.json.enc.json")):
            targets.append((str(p.relative_to(ROOT)).replace(os.sep, "/"), p))
    for rel, path in targets:
        if not path.exists():
            problems.append(f"{rel}: missing")
            continue
        try:
            loads_strict(decrypt_blob(pw, json.loads(path.read_text())).decode("utf-8"))
        except Exception as e:
            problems.append(f"{rel}: {e}")
    return problems

def inline_local_scripts(html: str) -> str:
    """Inline same-origin script src tags so document.write unlock works without network script loads."""
    def repl(m):
        src = m.group(1)
        if src.startswith("http://") or src.startswith("https://") or src.startswith("//"):
            return m.group(0)
        path = (ROOT / src.lstrip("./")).resolve()
        if not str(path).startswith(str(ROOT.resolve())) or not path.exists():
            return m.group(0)
        body = path.read_text(encoding="utf-8")
        return f"<script>\n/* inlined from {src} */\n{body}\n</script>"

    return re.sub(
        r'<script\s+src=["\']([^"\']+)["\']\s*>\s*</script>',
        repl,
        html,
        flags=re.I,
    )


INLINE_SNAPSHOTS = 2
SNAP_ENC_DIR = VAULT_DIR / "snapshots"


def all_snapshot_files() -> list:
    """Every snapshots/YYYY/MM/YYYY-MM-DD/*.json|*.md (excludes snapshots/index.json)."""
    root = ROOT / "snapshots"
    if not root.exists():
        return []
    out = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix in (".json", ".md") and p.parent != root:
            out.append(p)
    return out


def newest_snapshot_jsons(n: int) -> list:
    """Newest n snapshot json rel paths: prefer snapshots/index.json order, else path sort."""
    idx = ROOT / "snapshots" / "index.json"
    rels = []
    try:
        for s in json.loads(idx.read_text()).get("snapshots") or []:
            jp = s.get("json_path")
            if jp and (ROOT / jp).exists() and jp not in rels:
                rels.append(jp)
    except Exception:
        rels = []
    if not rels:
        rels = [str(p.relative_to(ROOT)).replace(os.sep, "/") for p in all_snapshot_files() if p.suffix == ".json"]
        rels.sort(reverse=True)  # YYYY/MM/YYYY-MM-DD/HHMM sorts chronologically
    return rels[:n]


def sync_encrypted_snapshots(password: str, meta: dict) -> dict:
    """Incremental, idempotent per-snapshot encryption into vault/snapshots/<rel>.enc.json.

    Skip when dest exists, dest salt == current vault salt, and dest src_sha256 matches source
    (sha256 of plaintext source; reveals nothing beyond content-identity). Re-encrypt on salt
    rotation or source change. Existing files stay byte-identical otherwise.
    """
    created = updated = skipped = 0
    for src in all_snapshot_files():
        rel = str(src.relative_to(ROOT)).replace(os.sep, "/")  # snapshots/...
        dest = VAULT_DIR / (rel + ".enc.json")
        raw = src.read_bytes()
        if src.suffix == ".json":
            # Strict JSON for the browser: non-finite numbers become null (source file untouched).
            try:
                _obj = json.loads(raw)
                _cnt = [0]
                _clean = sanitize_nonfinite(_obj, _cnt)
                if _cnt[0]:
                    raw = json.dumps(_clean, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except Exception:
                pass
        sha = hashlib.sha256(raw).hexdigest()
        if dest.exists():
            try:
                env = json.loads(dest.read_text())
                if env.get("salt") == meta["salt"] and env.get("src_sha256") == sha:
                    skipped += 1
                    continue
            except Exception:
                pass
            updated += 1
        else:
            created += 1
        env = encrypt_blob(password, raw, meta)
        env["src_sha256"] = sha
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(env, separators=(",", ":")) + "\n")
    total = len(list(SNAP_ENC_DIR.rglob("*.enc.json"))) if SNAP_ENC_DIR.exists() else 0
    return {"created": created, "updated": updated, "skipped": skipped, "total_encrypted": total}



# ---------------------------------------------------------------- memo publication guard (Nov 11 2026)
# Income Sleeve memos publish ONLY when the CEO lists the filename in the local (gitignored)
# approval file pod/income_sleeve/approved_memos.json  -> {"approved": ["<file>.md", ...]}
# Missing / unreadable / malformed file => nothing in pod/income_sleeve is approved (fail closed).
# Every publish path (vault build/build-state, pod_engine build-memos-index / index-memos, the
# hourly sync and the RTH tick flow, which shell out to those) goes through memo_publishable().
MEMO_APPROVAL_REL = "pod/income_sleeve/approved_memos.json"
GUARDED_MEMO_PREFIXES = ("pod/income_sleeve/",)
GUARDED_ALWAYS_PUBLISH = frozenset({"pod/income_sleeve/holdings_snapshot.json"})


def load_approved_memos(root=None) -> frozenset:
    """Approved income-sleeve memo filenames. Any problem => empty set (fail closed)."""
    try:
        base = Path(root) if root is not None else ROOT
        raw = json.loads((base / MEMO_APPROVAL_REL).read_text(encoding="utf-8"))
        items = raw.get("approved") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return frozenset()
        return frozenset(os.path.basename(str(x).strip()) for x in items
                         if isinstance(x, str) and x.strip().endswith(".md"))
    except Exception:
        return frozenset()


def memo_publishable(rel, root=None, approved=None) -> bool:
    """True unless `rel` is under a guarded memo dir and not explicitly approved."""
    r = str(rel or "").replace(os.sep, "/").lstrip("./")
    if not r.startswith(GUARDED_MEMO_PREFIXES):
        return True
    if r in GUARDED_ALWAYS_PUBLISH:
        return True
    rest = r.split("/", 2)[-1]
    if "/" in rest or not rest.endswith(".md"):
        return False  # subdirs, the approval file itself, unknown file types: never publish
    ok = approved if approved is not None else load_approved_memos(root)
    return rest in ok


def filter_memos_index(idx, root=None, approved=None):
    """Return a copy of a memos_index dict with unapproved memos removed everywhere."""
    if not isinstance(idx, dict):
        return idx
    ok = approved if approved is not None else load_approved_memos(root)
    memos = [m for m in (idx.get("memos") or []) if not isinstance(m, dict) or memo_publishable(m.get("path"), approved=ok)]
    keep_ids = {m.get("id") for m in memos if isinstance(m, dict)}
    dropped = {m.get("id") for m in (idx.get("memos") or []) if isinstance(m, dict)} - keep_ids
    out = dict(idx)
    out["memos"] = memos
    if "count" in out:
        out["count"] = len(memos)
    if isinstance(idx.get("by_role"), dict):
        out["by_role"] = {k: [i for i in (v or []) if i not in dropped] for k, v in idx["by_role"].items()}
    if isinstance(idx.get("roles"), list) and isinstance(out.get("by_role"), dict):
        out["roles"] = [dict(r, count=len(out["by_role"].get(r.get("role"), []))) if isinstance(r, dict) and "count" in r else r
                        for r in idx["roles"]]
    if isinstance(idx.get("by_run"), list):
        runs = []
        for run in idx["by_run"]:
            if not isinstance(run, dict):
                runs.append(run); continue
            mm = {k: v for k, v in (run.get("memos") or {}).items() if v not in dropped}
            if mm:
                runs.append(dict(run, memos=mm))
        out["by_run"] = runs
    lcb = out.get("latest_cio_briefing")
    if lcb and not memo_publishable(lcb, approved=ok):
        out["latest_cio_briefing"] = None
    return out


def collect_state_files() -> dict:
    """Build virtual file map for vault/state.enc.json."""
    files: dict = {}
    approved = load_approved_memos()

    def add_text(rel: str, path: Path):
        if not memo_publishable(rel, approved=approved):
            return
        if not path.exists() or not path.is_file():
            return
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except Exception:
            pass

    def add_json(rel: str, path: Path):
        if not memo_publishable(rel, approved=approved):
            return
        if not path.exists() or not path.is_file():
            return
        try:
            files[rel] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            add_text(rel, path)

    # Market core
    add_json("latest.json", ROOT / "latest.json")
    add_text("latest.md", ROOT / "latest.md")
    # docs (manuals & playbooks — private inside encrypted vault)
    docs_dir = ROOT / "docs"
    if docs_dir.exists():
        for p in sorted(docs_dir.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(ROOT)).replace(os.sep, "/")
                if p.suffix == ".json":
                    add_json(rel, p)
                else:
                    add_text(rel, p)
    # history (tiny)
    hist = ROOT / "history"
    if hist.exists():
        for p in sorted(hist.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(ROOT)).replace(os.sep, "/")
                if p.suffix == ".json":
                    add_json(rel, p)
                else:
                    add_text(rel, p)
    # snapshots: index + only the INLINE_SNAPSHOTS newest (json+md) inline; older ones are
    # served on demand from vault/snapshots/<path>.enc.json (see sync_encrypted_snapshots)
    snap_root = ROOT / "snapshots"
    if snap_root.exists():
        add_json("snapshots/index.json", snap_root / "index.json")
        for jp in newest_snapshot_jsons(INLINE_SNAPSHOTS):
            p = ROOT / jp
            add_json(jp, p)
            md = p.with_suffix(".md")
            if md.exists() and md.stat().st_size < 200_000:
                add_text(str(md.relative_to(ROOT)).replace(os.sep, "/"), md)

    # Pod — everything briefings/pod need
    pod = ROOT / "pod"
    must = [
        "pod/memos_index.json",
        "pod/ceo_questions.json",
        "pod/ceo_decisions/latest_decisions.json",
        "pod/scorecard.json",
        "pod/roster.json",
        "pod/signals/latest_pod_state.json",
        "pod/ledger/paper_blotter.jsonl",
        "pod/ledger/signals_log.jsonl",
        "pod/ledger/signals.jsonl",
        "pod/paper_account_state.json",
        "pod/paper_execution_events.json",
        "pod/reviews/reviews_index.json",
        "pod/risk/limits.json",
        "pod/risk/portfolio_snapshot.json",
        "pod/track_record/weekly_summary.json",
        "pod/track_record/armed_rules_queue.json",
        "pod/track_record/rules_registry.json",
        "pod/alpaca_last_dry_run.json",
        "pod/income_sleeve/holdings_snapshot.json",
        "pod/state.json",  # optional alias some UIs expect
    ]
    for rel in must:
        p = ROOT / rel
        if rel.endswith(".json"):
            add_json(rel, p)
        else:
            add_text(rel, p)

    # Paper scorecard (data-collection mode): recomputed at build time so the week rolls over on its own.
    # Pure function over the local trades log; never fatal, never reads or writes anything else.
    try:
        import importlib.util as _ilu
        from zoneinfo import ZoneInfo as _ZI
        _sp = _ilu.spec_from_file_location("_paper_mode", str(Path(__file__).resolve().parent / "_paper_mode.py"))
        _pm = _ilu.module_from_spec(_sp); _sp.loader.exec_module(_pm)
        _tp = ROOT / "pod" / "track_record" / "trades.jsonl"
        _rows = []
        if _tp.exists():
            for _ln in _tp.read_text(encoding="utf-8").splitlines():
                if _ln.strip():
                    try:
                        _rows.append(json.loads(_ln))
                    except Exception:
                        pass
        files["pod/track_record/paper_scorecard.json"] = _pm.build_scorecard(
            _rows, datetime.now(_ZI("America/Chicago")), _pm.load_flag(ROOT / "pod" / "risk" / "limits.json"))
    except Exception as _e:
        print(f"paper scorecard skipped: {_e}", file=sys.stderr)

    # Alias pod/state.json ← latest_pod_state if missing
    if "pod/state.json" not in files and "pod/signals/latest_pod_state.json" in files:
        files["pod/state.json"] = files["pod/signals/latest_pod_state.json"]

    # All memos referenced by index + all cio/specialist md/json under pod/
    mi = files.get("pod/memos_index.json")
    if isinstance(mi, dict):
        mi = filter_memos_index(mi, approved=approved)
        files["pod/memos_index.json"] = mi
        for m in mi.get("memos") or []:
            path = m.get("path")
            if path and str(path).startswith("snapshots/"):
                continue  # older snapshot reports load on demand from vault/snapshots/
            if path and memo_publishable(path, approved=approved):
                add_text(path, ROOT / path) if str(path).endswith(".md") else add_json(path, ROOT / path)
        # latest_cio_briefing
        lcb = mi.get("latest_cio_briefing")
        if lcb and not str(lcb).startswith("snapshots/"):
            add_text(lcb, ROOT / lcb)

    if pod.exists():
        for p in pod.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix not in (".md", ".json", ".jsonl"):
                continue
            rel = str(p.relative_to(ROOT)).replace(os.sep, "/")
            if rel.startswith("pod/paper_runs/"):
                continue  # raw runner folders stay local; the Pod Desk summary (pod_desk_today) carries what the UI shows
            if rel in files or not memo_publishable(rel, approved=approved):
                continue
            if p.suffix == ".json":
                add_json(rel, p)
            else:
                add_text(rel, p)

    # Pod Desk (display-only): regenerate today's paper-runner panel data on every vault build.
    # Read-only over pod/exec_1211 and today's ticket files; never fatal.
    try:
        import importlib.util as _ilu2
        _dp = Path(__file__).resolve().parent / "pod_desk_display.py"
        if _dp.exists():
            _sp2 = _ilu2.spec_from_file_location("_pod_desk_display", str(_dp))
            _pd = _ilu2.module_from_spec(_sp2); _sp2.loader.exec_module(_pd)
            _desk = _pd.build()
            files["pod/pod_desk_today.json"] = _desk
            # Also carry it inside the paper execution events the Pod Desk already loads,
            # so the panel needs no extra request (no 404 noise when the file is absent).
            _ev = files.get("pod/paper_execution_events.json")
            if isinstance(_ev, dict) and isinstance(_desk, dict):
                _ev = dict(_ev); _ev["pod_desk_today"] = _desk
                files["pod/paper_execution_events.json"] = _ev
    except Exception as _e2:
        print(f"pod desk display skipped: {_e2}", file=sys.stderr)

    for k in [k for k in files if not memo_publishable(k, approved=approved)]:
        files.pop(k, None)
    return files


def _content_fingerprint(val) -> str:
    if isinstance(val, (dict, list)):
        blob = json.dumps(val, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    else:
        blob = str(val)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def dedupe_files(files: dict) -> tuple[dict, dict]:
    """Keep one copy of identical payloads; return (canonical_files, aliases).

    aliases maps duplicate_path -> canonical_path. Prefer latest.* and shorter paths.
    """
    def score(path: str) -> tuple:
        prefer = 0
        if path in ("latest.json", "latest.md"):
            prefer -= 200
        if "/latest_" in path or path.endswith("/latest.json") or path.endswith("/latest.md"):
            prefer -= 50
        if path.startswith("pod/signals/latest"):
            prefer -= 40
        return (prefer, len(path), path)

    by_fp: dict[str, str] = {}
    out: dict = {}
    aliases: dict = {}
    for path, val in sorted(files.items(), key=lambda kv: score(kv[0])):
        fp = _content_fingerprint(val)
        if fp in by_fp:
            aliases[path] = by_fp[fp]
        else:
            by_fp[fp] = path
            out[path] = val
    return out, aliases


def write_manifest() -> dict:
    """Public cache-busting hashes only — zero sensitive payload."""
    def short(path: Path) -> str:
        if not path.exists():
            return ""
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]

    man = {
        "app_v": short(APP_ENC),
        "state_v": short(STATE_ENC),
        "updated_epoch": int(time.time()),
    }
    MANIFEST_PATH.write_text(json.dumps(man, indent=2) + "\n")
    return man


def build_app(password: str, meta: dict) -> dict:
    if not UNLOCKED.exists():
        # fallback to current index if unlock source missing
        src = ROOT / "index.html"
        if not src.exists():
            raise SystemExit("ERROR: app_unlocked.html (and index.html) missing")
        html = src.read_text(encoding="utf-8")
    else:
        html = UNLOCKED.read_text(encoding="utf-8")
    html = inline_local_scripts(html)
    # Inject lock button marker hook (gate also injects; this is a backup id slot)
    if 'id="vaultLockBtn"' not in html:
        html = html.replace(
            '<button class="bellbtn" id="bellBtn"',
            '<button type="button" class="bellbtn" id="vaultLockBtn" title="Lock vault" aria-label="Lock">🔒</button>\n <button class="bellbtn" id="bellBtn"',
            1,
        )
    feed = ""
    fa = ROOT / "js" / "feed-adapter.js"
    if fa.exists():
        feed = fa.read_text(encoding="utf-8")
    payload = {
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "html": html,
        "files": {"js/feed-adapter.js": feed},
    }
    raw = dumps_strict(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    env = encrypt_blob(password, raw, meta)
    APP_ENC.write_text(json.dumps(env, separators=(",", ":")) + "\n")
    return {"path": str(APP_ENC), "plain_bytes": len(raw), "enc_bytes": APP_ENC.stat().st_size}


def build_state(password: str, meta: dict) -> dict:
    files = collect_state_files()
    canonical, aliases = dedupe_files(files)
    payload = {
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": canonical,
        "aliases": aliases,
    }
    raw = dumps_strict(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    env = encrypt_blob(password, raw, meta)
    STATE_ENC.write_text(json.dumps(env, separators=(",", ":")) + "\n")
    return {
        "path": str(STATE_ENC),
        "file_count": len(files),
        "canonical_count": len(canonical),
        "alias_count": len(aliases),
        "plain_bytes": len(raw),
        "enc_bytes": STATE_ENC.stat().st_size,
        "sample_keys": sorted(canonical.keys())[:12],
    }


def cmd_build(args):
    pw = load_password()
    if not pw:
        print("Vault password not configured yet; skipping vault encryption")
        return 0
    meta = ensure_meta()
    app = build_app(pw, meta)
    st = build_state(pw, meta)
    snaps = sync_encrypted_snapshots(pw, meta)
    man = write_manifest()
    print(json.dumps({"ok": True, "app": app, "state": st, "snapshots": snaps, "manifest": man, "meta": {"salt": meta["salt"][:8] + "…", "iter": meta["iter"]}}, indent=2))
    return 0


def cmd_build_state(args):
    pw = load_password()
    if not pw:
        print("Vault password not configured yet; skipping vault encryption")
        return 0
    meta = ensure_meta()
    st = build_state(pw, meta)
    snaps = sync_encrypted_snapshots(pw, meta)
    man = write_manifest()
    print(json.dumps({"ok": True, "state": st, "snapshots": snaps, "manifest": man}, indent=2))
    return 0


GITIGNORE_EXTRA = """
# Vault plaintext sources (public archive serves encrypted vault/ + gate only)
app_unlocked.html
vault_gate.html
.env.vault
/js/
latest.json
latest.md
/history/
/snapshots/
/docs/
README.md
"""


def cmd_activate(args):
    """Prepare public surface: gate as index.html, ignore plaintext, build vault. No git push."""
    pw = load_password()
    if not pw:
        # Optionally persist from env if provided this invocation
        print("ERROR: set HORSEY_VAULT_PASSWORD (or .env.vault) before activate", file=sys.stderr)
        return 2
    # Write .env.vault 0600 if activating from env
    if not ENV_VAULT.exists() or args.write_env:
        ENV_VAULT.write_text(f"HORSEY_VAULT_PASSWORD={pw}\n")
        os.chmod(ENV_VAULT, 0o600)
        print("wrote .env.vault (0600)")
    if not GATE_SRC.exists():
        print("ERROR: vault_gate.html missing", file=sys.stderr)
        return 2
    if not UNLOCKED.exists():
        # ensure master copy exists
        shutil.copy2(ROOT / "index.html", UNLOCKED)
        print("copied index.html → app_unlocked.html")
    # Gate becomes public index
    shutil.copy2(GATE_SRC, ROOT / "index.html")
    print("copied vault_gate.html → index.html")

    # Extend gitignore (idempotent)
    gi = ROOT / ".gitignore"
    cur = gi.read_text() if gi.exists() else ""
    for line in GITIGNORE_EXTRA.strip().splitlines():
        if line and line not in cur:
            cur += ("\n" if cur and not cur.endswith("\n") else "") + line + "\n"
    # Always keep vault/ tracked (do not ignore vault/)
    if "vault/" in cur.splitlines():
        # remove accidental vault/ ignore
        cur = "\n".join(ln for ln in cur.splitlines() if ln.strip() != "vault/") + "\n"
    gi.write_text(cur)
    print("updated .gitignore")

    # git rm --cached plaintext (keep working tree!)
    import subprocess
    patterns = [
        "app_unlocked.html", "vault_gate.html", "js", "latest.json", "latest.md",
        "history", "snapshots", "docs", "README.md",
    ]
    for pat in patterns:
        subprocess.run(
            ["git", "rm", "-r", "--cached", "--ignore-unmatch", "--", pat],
            cwd=str(ROOT), check=False, capture_output=True, text=True,
        )
    # Ensure vault + gate index are addable
    subprocess.run(["git", "add", "-f", "--", "index.html", "vault/app.enc.json", "vault/state.enc.json", "vault/vault_meta.json", "vault/manifest.json", ".gitignore", ".nojekyll"], cwd=str(ROOT), check=False)
    if SNAP_ENC_DIR.exists():
        subprocess.run(["git", "add", "--", "vault/snapshots"], cwd=str(ROOT), check=False)

    meta = ensure_meta()
    app = build_app(pw, meta)
    st = build_state(pw, meta)
    snaps = sync_encrypted_snapshots(pw, meta)
    man = write_manifest()
    # Verify working tree intact
    intact = all((ROOT / x).exists() for x in ["app_unlocked.html", "js/feed-adapter.js", "latest.json", "pod/memos_index.json"])
    print(json.dumps({
        "ok": True,
        "working_tree_intact": intact,
        "app": app,
        "state": st,
        "snapshots": snaps,
        "manifest": man,
        "note": "Ready to commit+push when you choose. No push performed by activate.",
    }, indent=2))
    return 0 if intact else 1


def cmd_verify(args):
    """Decrypt round-trip check (local only)."""
    pw = load_password()
    if not pw:
        print("Vault password not configured yet; skipping")
        return 0
    if not APP_ENC.exists() or not STATE_ENC.exists():
        print("ERROR: encrypted vault missing — run build first", file=sys.stderr)
        return 2
    problems = strict_json_problems()
    try:
        app = loads_strict(decrypt_blob(pw, json.loads(APP_ENC.read_text())).decode("utf-8"))
        st = loads_strict(decrypt_blob(pw, json.loads(STATE_ENC.read_text())).decode("utf-8"))
    except Exception as e:
        if not problems:
            problems = [f"decrypt/parse failed: {e}"]
        app, st = {}, {}
    if problems:
        print(json.dumps({"ok": False, "error": "non-strict JSON in decrypted vault payload", "problems": problems}, indent=2))
        return 1
    print(json.dumps({
        "ok": True,
        "html_len": len(app.get("html") or ""),
        "app_files": list((app.get("files") or {}).keys()),
        "state_files": len(st.get("files") or {}),
        "state_aliases": len(st.get("aliases") or {}),
        "has_latest": "latest.json" in (st.get("files") or {}),
        "has_memos": "pod/memos_index.json" in (st.get("files") or {}),
        "has_blotter": "pod/ledger/paper_blotter.jsonl" in (st.get("files") or {}),
    }, indent=2))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("build")
    sp.add_parser("build-state")
    sp.add_parser("verify")
    act = sp.add_parser("activate")
    act.add_argument("--write-env", action="store_true", help="Force rewrite .env.vault from env password")
    a = ap.parse_args(argv)
    if a.cmd in ("build", "build-state", "activate"):
        with repo_sync_lock(label="vault_crypto " + a.cmd, timeout_sec=300):
            return _dispatch(a)
    return _dispatch(a)


def _dispatch(a):
    if a.cmd == "build":
        return cmd_build(a)
    if a.cmd == "build-state":
        return cmd_build_state(a)
    if a.cmd == "activate":
        return cmd_activate(a)
    if a.cmd == "verify":
        return cmd_verify(a)
    return 2


if __name__ == "__main__":
    sys.exit(main())
