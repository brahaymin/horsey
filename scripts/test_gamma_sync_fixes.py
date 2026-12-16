#!/usr/bin/env python3
"""Tests for the Dec 16 2026 gamma sync fixes: end-of-run push confirmation, pre-open gap preserved by the
post-close tracker upsert, and the split store backup. Temp dirs only; no network, no real store.
Run: python3 scripts/test_gamma_sync_fixes.py
"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
MOD = os.environ.get("SYNC_MODULE") or str(HERE / "sync_github_archive.py")
spec = importlib.util.spec_from_file_location("_sync_fixes", MOD)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def g(cwd, *a):
    return subprocess.run(["git", *a], cwd=str(cwd), capture_output=True, text=True)


class ConfirmPush(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="confirm_"))
        self._env = dict(os.environ)
        os.environ.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": str(self.tmp)})
        self.origin = self.tmp / "origin.git"
        g(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = self.tmp / "repo"
        g(self.tmp, "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / "f").write_text("1")
        g(self.repo, "add", "f"); g(self.repo, "commit", "-q", "-m", "c1"); g(self.repo, "push", "-q", "origin", "HEAD:main")
        self.old = sync.REPO_DIR
        self.oldcwd = os.getcwd()

    def tearDown(self):
        sync.REPO_DIR = self.old
        os.chdir(self.oldcwd)
        os.environ.clear(); os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def confirm(self, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            res = sync.confirm_push_landed(True, attempts=kw.pop("attempts", 3), delay=0, sleep_fn=lambda s: None, **kw)
        return res, buf.getvalue()

    def test_ok_from_other_cwd(self):
        sync.REPO_DIR = str(self.repo)
        os.chdir("/tmp")  # absolute repo path: caller's cwd must not matter
        res, out = self.confirm()
        self.assertEqual(res["status"], "SYNC_CONFIRM_OK")
        self.assertIn("SYNC_CONFIRM_OK: HEAD=", out)
        self.assertNotIn("?", out)

    def test_mismatch_when_not_pushed(self):
        sync.REPO_DIR = str(self.repo)
        (self.repo / "f").write_text("2")
        g(self.repo, "commit", "-q", "-am", "c2")
        res, out = self.confirm()
        self.assertEqual(res["status"], "SYNC_CONFIRM_MISMATCH")

    def test_unreadable_reports_question_marks_after_retries(self):
        sync.REPO_DIR = str(self.tmp / "not_a_repo")
        res, out = self.confirm()
        self.assertEqual(res["status"], "SYNC_CONFIRM_UNREADABLE")
        self.assertIn("HEAD=? origin/main=?", out)

    def test_retries_until_readable(self):
        sync.REPO_DIR = str(self.repo)
        calls = {"n": 0}
        real = sync._git_out

        def flaky(args, timeout=60):
            if args[:1] == ["rev-parse"] and args[1] == "HEAD":
                calls["n"] += 1
                if calls["n"] < 3:
                    return ""
            return real(args, timeout)
        with mock.patch.object(sync, "_git_out", side_effect=flaky):
            res, out = self.confirm(attempts=5)
        self.assertEqual(res["status"], "SYNC_CONFIRM_OK")
        self.assertEqual(calls["n"], 3)

    def test_main_confirms_after_push_and_line_buffers(self):
        src = Path(MOD).read_text()
        i = src.index("pushed = push_archive(ok_to_publish)")
        self.assertIn("confirm_push_landed(pushed)", src[i:i + 300])
        self.assertIn("line_buffering=True", src)


def snap_with_gap(day, gap):
    return {"gamma_tracker": {"tracker_date": day, "is_nyse_session": True,
                              "tracker_row": {"date": day, "premarket_gap_pct": gap}}}


class PostCloseGap(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gap_", dir=str(HERE.parent)))
        self.hist = self.tmp / "history"; self.hist.mkdir()
        self.snaps = self.tmp / "snapshots"
        self.day = "2026-12-16"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_rows(self, rows):
        (self.hist / "daily_tracker.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def rows(self):
        return sync.load_daily_tracker(str(self.hist))

    def post_close(self, gap):
        from datetime import datetime
        now = datetime(2026, 12, 16, 15, 16, tzinfo=sync.CT)
        return sync.upsert_daily_tracker(snap_with_gap(self.day, gap), "post-close", [], str(self.hist),
                                         "2026-12-16T15:16:00-0600", now_ct=now, fetch_close=lambda d: 696.15)

    def test_post_close_keeps_preopen_gap(self):
        self.write_rows([{"date": self.day, "premarket_gap_pct": 0.508, "pre_open_written_ct": "2026-12-16T08:01:40-0600"}])
        self.post_close(0.190)
        self.assertEqual(self.rows()[self.day]["premarket_gap_pct"], 0.508)
        csv_text = (self.hist / "daily_tracker.csv").read_text()
        self.assertIn("0.508", csv_text)
        self.assertNotIn("0.19,", csv_text)

    def test_post_close_fills_missing_gap_from_preopen_snapshot(self):
        self.write_rows([{"date": self.day, "premarket_gap_pct": None}])
        d = self.snaps / "2026" / "12" / self.day; d.mkdir(parents=True)
        (d / "0801-ct-pre-open.json").write_text(json.dumps(snap_with_gap(self.day, 0.5081234)))
        with mock.patch.object(sync, "REPO_DIR", str(self.tmp)):
            self.post_close(0.190)
        self.assertEqual(self.rows()[self.day]["premarket_gap_pct"], 0.508)

    def test_post_close_missing_gap_without_snapshot_stays_missing(self):
        self.write_rows([{"date": self.day, "premarket_gap_pct": None}])
        with mock.patch.object(sync, "REPO_DIR", str(self.tmp)):
            self.post_close(0.190)
        self.assertTrue(sync._gap_missing(self.rows()[self.day].get("premarket_gap_pct")))

    def test_preopen_still_writes_gap(self):
        self.write_rows([])
        sync.upsert_daily_tracker(snap_with_gap(self.day, 0.508), "pre-open", [], str(self.hist), "2026-12-16T08:01:40-0600")
        self.assertEqual(self.rows()[self.day]["premarket_gap_pct"], 0.508)


class StoreBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="store_"))
        self.ws = self.tmp / "ws"; (self.ws / "horsey").mkdir(parents=True)
        (self.ws / "horsey" / "a.txt").write_text("hello" * 5000)
        (self.ws / "horsey" / "b.bin").write_bytes(os.urandom(20000))
        self.store = self.tmp / "store"; self.store.mkdir()
        self.patches = [mock.patch.object(sync, "STORE_ROOT", str(self.store)),
                        mock.patch.object(sync, "STORE_PART_BYTES", 4096)]
        for p in self.patches:
            p.start()
        self.real_run = subprocess.run

        def fake_run(cmd, *a, **kw):
            cmd = list(cmd)
            if cmd[:2] == ["tar", "-czf"] and len(cmd) > 4 and cmd[4] == "/workspace":
                cmd[4] = str(self.ws)
            return self.real_run(cmd, *a, **kw)
        self.rp = mock.patch.object(sync.subprocess, "run", side_effect=fake_run)
        self.rp.start()

    def tearDown(self):
        self.rp.stop()
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_split_backup_parts_under_limit_and_restorable(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = sync.backup_repo_to_store()
        self.assertTrue(ok, buf.getvalue())
        parts_dir = self.store / sync.STORE_PARTS_DIRNAME
        man = json.loads((parts_dir / "manifest.json").read_text())
        self.assertGreater(len(man["parts"]), 1)
        for name in man["parts"]:
            self.assertLessEqual((parts_dir / name).stat().st_size, 4096)
        joined = b"".join((parts_dir / n).read_bytes() for n in man["parts"])
        self.assertEqual(hashlib.sha256(joined).hexdigest(), man["sha256"])
        out = self.tmp / "restore"; out.mkdir()
        self.assertEqual(sync.restore_repo_backup_from_store(str(out)), "parts")
        self.assertEqual((out / "horsey" / "a.txt").read_text(), "hello" * 5000)
        self.assertFalse((self.store / "horsey_repo_backup.tar.gz").exists())

    def test_store_rejecting_large_files_is_handled(self):
        # Simulate the store's 100 MiB limit: any single file written over the limit fails.
        real_open = open

        def guarded_open(path, mode="r", *a, **kw):
            f = real_open(path, mode, *a, **kw)
            if "w" in mode and str(path).startswith(str(self.store)) and str(path).endswith(".tar.gz"):
                raise OSError(22, "Invalid argument")
            return f
        with mock.patch("builtins.open", side_effect=guarded_open), redirect_stdout(io.StringIO()):
            self.assertTrue(sync.backup_repo_to_store())

    def test_failed_backup_keeps_previous_parts(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(sync.backup_repo_to_store())
        parts_dir = self.store / sync.STORE_PARTS_DIRNAME
        before = (parts_dir / "manifest.json").read_text()
        with mock.patch.object(sync.shutil, "copyfileobj", side_effect=OSError("boom")), redirect_stdout(io.StringIO()):
            pass
        with mock.patch.object(sync, "_sha256", side_effect=OSError("boom")), redirect_stdout(io.StringIO()) as buf:
            self.assertFalse(sync.backup_repo_to_store())
        self.assertIn("continuing to push", buf.getvalue())
        self.assertEqual((parts_dir / "manifest.json").read_text(), before)

    def test_restore_detects_corruption(self):
        with redirect_stdout(io.StringIO()):
            sync.backup_repo_to_store()
        parts_dir = self.store / sync.STORE_PARTS_DIRNAME
        man = json.loads((parts_dir / "manifest.json").read_text())
        (parts_dir / man["parts"][0]).write_bytes(b"corrupt")
        with self.assertRaises(RuntimeError):
            sync.restore_repo_backup_from_store(str(self.tmp / "r2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
