#!/usr/bin/env python3
"""Vault strict-JSON tests (synthetic data only, temp HORSEY_ROOT, synthetic password).

The vault build must write NaN / Infinity / -Infinity as null, and verify must fail on any
decrypted payload that a browser's JSON.parse would reject (regression for the Dec 15, 2026
unlock failure).
Run: PYTHONPATH=/workspace/spy_gamma_venv/lib/python3.13/site-packages python3 -m unittest scripts/test_vault_strict_json.py
"""
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
VC_PATH = Path(os.environ.get("VC_MODULE", HERE / "vault_crypto.py"))
PW = "synthetic-test-password-not-a-secret"


def load(root):
    os.environ["HORSEY_ROOT"] = str(root)
    spec = importlib.util.spec_from_file_location("vc_strict_t", VC_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def make_root():
    root = Path(tempfile.mkdtemp(prefix="vault_strict_"))
    (root / "app_unlocked.html").write_text("<!DOCTYPE html><html><head><title>t</title></head><body>synthetic</body></html>")
    pod = root / "pod" / "research"
    pod.mkdir(parents=True)
    (pod / "nan_source.json").write_text('{"a": NaN, "b": [1.5, Infinity, {"c": -Infinity}], "s": "NaN stays text", "ok": 2}')
    snap = root / "snapshots" / "2030" / "01" / "2030-01-02"
    snap.mkdir(parents=True)
    (snap / "0900-ct-pre-open.json").write_text('{"x": NaN, "y": 3}')
    (snap / "0900-ct-pre-open.md").write_text("# synthetic\n")
    return root


def strict(text):
    return json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))


class StrictJson(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.vc = load(self.root)
        self._pw_env = os.environ.get("HORSEY_VAULT_PASSWORD")
        os.environ["HORSEY_VAULT_PASSWORD"] = PW
        os.environ["HORSEY_REPO_LOCK_HELD"] = str(os.getpid())

    def tearDown(self):
        if self._pw_env is None:
            os.environ.pop("HORSEY_VAULT_PASSWORD", None)
        else:
            os.environ["HORSEY_VAULT_PASSWORD"] = self._pw_env
        shutil.rmtree(self.root, ignore_errors=True)

    def decrypt(self, path):
        return self.vc.decrypt_blob(PW, json.loads(Path(path).read_text())).decode("utf-8")

    def cli(self, *args):
        env = dict(os.environ, HORSEY_ROOT=str(self.root), HORSEY_VAULT_PASSWORD=PW)
        return subprocess.run([sys.executable, str(VC_PATH), *args], capture_output=True, text=True, env=env, cwd=self.root)

    # --- build writes non-finite numbers as null -------------------------------------------
    def test_sanitize_replaces_nonfinite_everywhere(self):
        src = {"a": float("nan"), "b": [float("inf"), (1, float("-inf"))], "c": {"d": 1.25}, "s": "NaN", "n": None, "i": 3}
        out = self.vc.sanitize_nonfinite(src)
        self.assertEqual(out, {"a": None, "b": [None, [1, None]], "c": {"d": 1.25}, "s": "NaN", "n": None, "i": 3})
        self.assertTrue(math.isnan(src["a"]))  # input not mutated

    def test_dumps_strict_never_emits_constants(self):
        txt = self.vc.dumps_strict({"a": float("nan"), "b": float("inf")})
        self.assertEqual(strict(txt), {"a": None, "b": None})

    def test_build_state_writes_null_for_nan_source(self):
        r = self.cli("build")
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        st = strict(self.decrypt(self.vc.STATE_ENC))
        got = st["files"]["pod/research/nan_source.json"]
        self.assertEqual(got, {"a": None, "b": [1.5, None, {"c": None}], "s": "NaN stays text", "ok": 2})
        strict(self.decrypt(self.vc.APP_ENC))
        # local source file is not modified
        self.assertIn("NaN", (self.root / "pod" / "research" / "nan_source.json").read_text())

    def test_build_state_subcommand_writes_null(self):
        self.assertEqual(self.cli("build").returncode, 0)
        self.assertEqual(self.cli("build-state").returncode, 0)
        strict(self.decrypt(self.vc.STATE_ENC))

    def test_snapshot_json_written_strict(self):
        self.assertEqual(self.cli("build").returncode, 0)
        enc = list((self.vc.VAULT_DIR / "snapshots").rglob("*.json.enc.json"))
        self.assertEqual(len(enc), 1)
        self.assertEqual(strict(self.decrypt(enc[0])), {"x": None, "y": 3})

    # --- verify fails on non-strict JSON ---------------------------------------------------
    def test_loads_strict_rejects_constants(self):
        for bad in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
            with self.assertRaises(ValueError):
                self.vc.loads_strict(bad)
        self.assertEqual(self.vc.loads_strict('{"a": null, "s": "NaN"}'), {"a": None, "s": "NaN"})

    def _inject(self, path, payload_text):
        meta = json.loads(self.vc.META_PATH.read_text())
        env = self.vc.encrypt_blob(PW, payload_text.encode("utf-8"), meta)
        Path(path).write_text(json.dumps(env))

    def test_verify_passes_on_clean_build(self):
        self.assertEqual(self.cli("build").returncode, 0)
        r = self.cli("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout)["ok"])

    def test_verify_fails_on_nan_in_state(self):
        self.assertEqual(self.cli("build").returncode, 0)
        self._inject(self.vc.STATE_ENC, '{"files": {"x": {"shutdown_p": NaN}}, "aliases": {}}')
        r = self.cli("verify")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(json.loads(r.stdout)["ok"])

    def test_verify_fails_on_infinity_in_app(self):
        self.assertEqual(self.cli("build").returncode, 0)
        self._inject(self.vc.APP_ENC, '{"html": "<p>x</p>", "files": {}, "n": Infinity}')
        self.assertNotEqual(self.cli("verify").returncode, 0)

    def test_verify_fails_on_nan_in_snapshot(self):
        self.assertEqual(self.cli("build").returncode, 0)
        enc = list((self.vc.VAULT_DIR / "snapshots").rglob("*.json.enc.json"))[0]
        self._inject(enc, '{"x": -Infinity}')
        self.assertNotEqual(self.cli("verify").returncode, 0)


if __name__ == "__main__":
    unittest.main()
