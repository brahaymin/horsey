#!/usr/bin/env python3
"""Tests for the shared post-push live unlock hook (scripts/_vault_unlock_hook.py) and its wiring
into the vault-push paths (_alpaca_rth.vault_sync_after_tick, sync_github_archive).
Temp git repos, fake checkers and mocked processes only: no network, no Playwright, no secrets.
Run: python3 scripts/test_vault_unlock_hook.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REAL_POPEN = subprocess.Popen
hook = load("_vault_unlock_hook_t", HERE / "_vault_unlock_hook.py")
rth = load("_alpaca_rth_t", HERE / "_alpaca_rth.py")
sga = load("_sga_t", HERE / "sync_github_archive.py")


def g(cwd, *a):
    return subprocess.run(["git", *a], cwd=str(cwd), capture_output=True, text=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="unlock_hook_test_"))
        self._env = dict(os.environ)
        os.environ.update({"HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
                           "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                           "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        os.environ["HORSEY_LIVE_UNLOCK_LOG"] = str(self.tmp / "unlock.log")
        os.environ["HORSEY_LIVE_UNLOCK_LOCK"] = str(self.tmp / "hook.lock")
        os.environ["HORSEY_LIVE_UNLOCK_STATE"] = str(self.tmp / "hook_state.json")
        for k in ("HORSEY_UNLOCK_HOOK_TEST_RECORD", "HORSEY_UNLOCK_HOOK_TEST_RAISE", "HORSEY_LIVE_UNLOCK_HOOK"):
            os.environ.pop(k, None)
        hook.LOG_PATH = str(self.tmp / "unlock.log")
        hook.LOCK_PATH = str(self.tmp / "hook.lock")
        hook.STATE_PATH = str(self.tmp / "hook_state.json")
        hook.RERUN_PATH = hook.LOCK_PATH + ".rerun"
        self.record = self.tmp / "record.jsonl"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def records(self):
        if not self.record.exists():
            return []
        return [json.loads(l) for l in self.record.read_text().splitlines() if l.strip()]

    def make_repo(self, origin_url=None, reject=False):
        origin = self.tmp / "origin.git"
        g(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        seed = self.tmp / "seed"
        g(self.tmp, "clone", "-q", str(origin), str(seed))
        (seed / "vault").mkdir(); (seed / "scripts").mkdir()
        (seed / "vault" / "state.enc.json").write_text(json.dumps({"data": "d0", "ts": 0}) + "\n")
        (seed / "vault" / "manifest.json").write_text(json.dumps({"ts": 0}) + "\n")
        (seed / "index.html").write_text("<html>gate</html>\n")
        (seed / ".gitignore").write_text("pod/\n")
        g(seed, "add", "-A"); g(seed, "commit", "-q", "-m", "seed"); g(seed, "push", "-q", "origin", "HEAD:main")
        a = self.tmp / "a"
        g(self.tmp, "clone", "-q", str(origin), str(a))
        if origin_url:
            g(a, "remote", "set-url", "origin", origin_url)
            # pushes still go to the local bare origin
            g(a, "remote", "set-url", "--push", "origin", str(origin))
        if reject:
            h = origin / "hooks" / "pre-receive"
            h.write_text("#!/bin/sh\nexit 1\n"); h.chmod(0o755)
        return a, origin


class _FakePE:
    def __init__(self, root):
        self.root = root
        self.data = "d0"

    def maybe_rebuild_vault_state(self):
        p = self.root / "vault" / "state.enc.json"
        p.write_text(json.dumps({"data": self.data, "ts": time.time()}) + "\n")

    def repo_sync_lock(self, label="", timeout_sec=0):
        import contextlib
        return contextlib.nullcontext()


def _fp(root, rev):
    if rev:
        return json.loads(g(root, "show", f"{rev}:vault/state.enc.json").stdout)["data"]
    return json.loads((Path(root) / "vault" / "state.enc.json").read_text())["data"]


class EngineVaultSyncPath(Base):
    def sync(self, a):
        last = int(g(a, "log", "-1", "--format=%ct").stdout.strip())
        return rth.vault_sync_after_tick(_pe, _pe.data != "d0", True, root=a, fingerprint=_fp, now_epoch=last + 60, heartbeat_sec=300)

    def test_successful_push_invokes_hook(self):
        global _pe
        a, origin = self.make_repo()
        _pe = _FakePE(a); _pe.data = "d1"
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        out = self.sync(a)
        self.assertTrue(out["pushed"], out)
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(Path(recs[0]["repo"]).resolve(), a.resolve())
        self.assertIn("alpaca_rth", recs[0]["source"])

    def test_failed_push_does_not_invoke_hook(self):
        global _pe
        a, origin = self.make_repo(reject=True)
        _pe = _FakePE(a); _pe.data = "d1"
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        out = self.sync(a)
        self.assertFalse(out["pushed"], out)
        self.assertEqual(self.records(), [])

    def test_no_change_does_not_invoke_hook(self):
        global _pe
        a, origin = self.make_repo()
        _pe = _FakePE(a)
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        out = self.sync(a)
        self.assertFalse(out["pushed"])
        self.assertEqual(self.records(), [])

    def test_hook_exception_does_not_propagate(self):
        global _pe
        a, origin = self.make_repo()
        _pe = _FakePE(a); _pe.data = "d1"
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RAISE"] = "1"
        out = self.sync(a)
        self.assertTrue(out["pushed"], out)
        self.assertTrue(out["tree_clean"])
        self.assertNotIn("vault_error", out)

    def test_missing_hook_module_does_not_propagate(self):
        global _pe
        a, origin = self.make_repo()
        _pe = _FakePE(a); _pe.data = "d1"
        with mock.patch.object(rth, "__file__", str(self.tmp / "nowhere" / "_alpaca_rth.py")):
            out = self.sync(a)
        self.assertTrue(out["pushed"], out)


_pe = None


class ArchiveSyncPath(Base):
    def test_delegates_to_shared_helper(self):
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        old = sga.REPO_DIR
        try:
            sga.REPO_DIR = str(self.tmp)
            sga.live_unlock_check_after_push()
        finally:
            sga.REPO_DIR = old
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["source"], "sync_github_archive")

    def test_helper_exception_does_not_propagate(self):
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RAISE"] = "1"
        sga.live_unlock_check_after_push()  # must not raise

    # --- Dec 24 2026: standalone copy /workspace/sync_github_archive.py has no sibling hook file ---
    def _standalone_copy(self, with_sibling_hook=False):
        d = self.tmp / "standalone_ws"
        d.mkdir()
        shutil.copyfile(HERE / "sync_github_archive.py", d / "sync_github_archive.py")
        if with_sibling_hook:
            shutil.copyfile(HERE / "_vault_unlock_hook.py", d / "_vault_unlock_hook.py")
        self.assertFalse((d / "_vault_unlock_hook.py").exists() and not with_sibling_hook)
        return load("_sga_standalone_t", d / "sync_github_archive.py")

    def _repo_with_hook(self):
        repo = self.tmp / "fake_repo"
        (repo / "scripts").mkdir(parents=True)
        shutil.copyfile(HERE / "_vault_unlock_hook.py", repo / "scripts" / "_vault_unlock_hook.py")
        return repo

    def _run_loader(self, mod, repo):
        import io, contextlib
        os.environ["HORSEY_UNLOCK_HOOK_TEST_RECORD"] = str(self.record)
        old = mod.REPO_DIR
        buf = io.StringIO()
        try:
            mod.REPO_DIR = str(repo)
            with contextlib.redirect_stdout(buf):
                mod.live_unlock_check_after_push()
        finally:
            mod.REPO_DIR = old
        return buf.getvalue()

    def test_standalone_copy_falls_back_to_repo_hook(self):
        mod = self._standalone_copy()
        repo = self._repo_with_hook()
        out = self._run_loader(mod, repo)
        self.assertNotIn("LIVE_UNLOCK_CHECK_FAILED_TO_START", out)
        self.assertIn("test record", out)
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["source"], "sync_github_archive")
        self.assertEqual(recs[0]["repo"], str(repo))

    def test_standalone_copy_old_behaviour_reproduced_without_fallback(self):
        # Guard: the standalone dir really has no sibling hook, so the pre-fix loader would fail.
        mod = self._standalone_copy()
        sibling = Path(mod.__file__).resolve().parent / "_vault_unlock_hook.py"
        self.assertFalse(sibling.exists())

    def test_sibling_hook_preferred_over_repo_copy(self):
        mod = self._standalone_copy(with_sibling_hook=True)
        repo = self.tmp / "repo_without_hook"
        repo.mkdir()
        out = self._run_loader(mod, repo)
        self.assertNotIn("LIVE_UNLOCK_CHECK_FAILED_TO_START", out)
        self.assertEqual(len(self.records()), 1)

    def test_missing_everywhere_does_not_propagate(self):
        mod = self._standalone_copy()
        repo = self.tmp / "empty_repo"
        repo.mkdir()
        out = self._run_loader(mod, repo)
        self.assertIn("LIVE_UNLOCK_CHECK_FAILED_TO_START: FileNotFoundError", out)
        self.assertEqual(self.records(), [])

    def test_repo_scripts_copy_still_uses_sibling_hook(self):
        out = self._run_loader(sga, self._repo_with_hook())
        self.assertNotIn("LIVE_UNLOCK_CHECK_FAILED_TO_START", out)
        self.assertEqual(len(self.records()), 1)

    def test_called_only_after_successful_push(self):
        src = (HERE / "sync_github_archive.py").read_text()
        i = src.index("pushed = push_archive(ok_to_publish)")
        tail = src[i:i + 200]
        self.assertIn("if pushed:\n        live_unlock_check_after_push()", tail)


def selective_popen(real, target):
    """Patch subprocess.Popen but let git's own Popen calls through."""
    def f(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            return real(cmd, *a, **kw)
        return target(cmd, *a, **kw)
    return f


class Schedule(Base):
    def test_starts_detached_supervisor_for_horsey_origin(self):
        a, _ = self.make_repo(origin_url="https://github.com/brahaymin/horsey.git")
        with mock.patch.object(hook.subprocess, "Popen") as po:
            po.side_effect = selective_popen(REAL_POPEN, mock.Mock(pid=4242))
            res = hook.schedule_after_push(a, "unit")
        self.assertTrue(res["started"])
        args, kw = [c for c in po.call_args_list if c.args[0][0] != "git"][0]
        self.assertIn("--supervise", args[0])
        self.assertTrue(kw.get("start_new_session"))
        self.assertIs(kw.get("stdout"), subprocess.DEVNULL)

    def test_skips_non_horsey_origin(self):
        a, _ = self.make_repo()
        with mock.patch.object(hook.subprocess, "Popen") as po:
            po.side_effect = selective_popen(REAL_POPEN, mock.Mock(pid=1))
            res = hook.schedule_after_push(a, "unit")
        self.assertFalse(res["started"])
        self.assertFalse([c for c in po.call_args_list if c.args[0][0] != "git"])

    def test_disabled_by_env(self):
        a, _ = self.make_repo(origin_url="https://github.com/brahaymin/horsey.git")
        os.environ["HORSEY_LIVE_UNLOCK_HOOK"] = "0"
        with mock.patch.object(hook.subprocess, "Popen") as po:
            res = hook.schedule_after_push(a, "unit")
        self.assertFalse(res["started"])
        po.assert_not_called()

    def test_popen_failure_does_not_raise(self):
        a, _ = self.make_repo(origin_url="https://github.com/brahaymin/horsey.git")
        with mock.patch.object(hook.subprocess, "Popen", side_effect=OSError("boom")):
            res = hook.schedule_after_push(a, "unit")
        self.assertFalse(res["started"])

    def test_returns_immediately_without_waiting(self):
        a, _ = self.make_repo(origin_url="https://github.com/brahaymin/horsey.git")
        with mock.patch.object(hook.subprocess, "Popen") as po, \
                mock.patch.object(hook.subprocess, "run", wraps=subprocess.run) as run:
            po.side_effect = selective_popen(REAL_POPEN, mock.Mock(pid=1))
            t0 = time.time()
            hook.schedule_after_push(a, "unit")
        self.assertLess(time.time() - t0, 5)
        for c in run.call_args_list:  # only quick local git queries, no network
            self.assertNotIn("fetch", c.args[0])


class Supervisor(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "scripts" / "vault_live_unlock_check.py").write_text("# fake checker (never executed)\n")
        (self.repo / "pod" / "runner_control").mkdir(parents=True)
        self.alert = self.repo / "pod" / "runner_control" / "live_unlock_alert.json"
        self.alerts_log = self.repo / "pod" / "runner_control" / "live_unlock_alerts.jsonl"
        hook.REMOTE_WAIT_SEC = 0
        self._wait = mock.patch.object(hook, "_wait_on_remote", return_value=True)
        self._wait.start()

    def tearDown(self):
        self._wait.stop()
        super().tearDown()

    def fake_checker(self, rc=0, out="LIVE UNLOCK PASS\n", timeout=False, exc=None):
        calls = []

        class P:
            pid = 999999
            returncode = rc

            def communicate(self, timeout=None):
                if timeout_ and timeout is not None:
                    raise subprocess.TimeoutExpired("checker", timeout)
                return out, None

        timeout_ = timeout

        def popen(cmd, **kw):
            calls.append((cmd, kw))
            if exc:
                raise exc
            return P()
        return popen, calls

    def run_sup(self, popen, source="unit"):
        with mock.patch.object(hook.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(hook.os, "killpg"):
            return hook.supervise(self.repo, source, "abc1234")

    def test_pass_writes_no_alert(self):
        popen, calls = self.fake_checker(0)
        self.run_sup(popen)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.alert.exists())
        self.assertIn("result=PASS", Path(hook.LOG_PATH).read_text())

    def test_fail_writes_alert(self):
        popen, _ = self.fake_checker(1, "LIVE UNLOCK FAIL\n")
        self.run_sup(popen)
        rec = json.loads(self.alert.read_text())
        self.assertEqual(rec["event"], "live_unlock_check_failed")
        self.assertEqual(rec["result"], "FAIL")
        self.assertFalse(rec["is_ceo_decision"])

    def test_timeout_alerts_and_does_not_raise(self):
        popen, _ = self.fake_checker(timeout=True)
        rc = self.run_sup(popen)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(self.alert.read_text())["result"], "TIMEOUT")

    def test_checker_crash_does_not_raise(self):
        popen, _ = self.fake_checker(exc=OSError("nope"))
        self.assertEqual(self.run_sup(popen), 0)
        self.assertEqual(json.loads(self.alert.read_text())["result"], "ERROR")

    def test_alert_debounce(self):
        popen, _ = self.fake_checker(1, "LIVE UNLOCK FAIL\n")
        self.run_sup(popen)
        self.run_sup(popen)
        self.run_sup(popen)
        self.assertEqual(len(self.alerts_log.read_text().splitlines()), 1)
        # after recovery, a new failure alerts again
        ok, _ = self.fake_checker(0)
        self.run_sup(ok)
        self.run_sup(popen)
        self.assertEqual(len(self.alerts_log.read_text().splitlines()), 2)

    def test_debounce_expires(self):
        popen, _ = self.fake_checker(1)
        self.run_sup(popen)
        st = json.loads(Path(hook.STATE_PATH).read_text())
        st["last_alert_epoch"] = time.time() - hook.ALERT_DEBOUNCE_SEC - 1
        Path(hook.STATE_PATH).write_text(json.dumps(st))
        self.run_sup(popen)
        self.assertEqual(len(self.alerts_log.read_text().splitlines()), 2)

    def test_secret_never_logged_or_alerted(self):
        secret = "fake-vault-secret-XYZ123"
        (self.repo / ".env.vault").write_text("HORSEY_VAULT_PASSWORD=" + secret + "\n")
        popen, _ = self.fake_checker(1, "oops " + secret + " LIVE UNLOCK FAIL\n")
        self.run_sup(popen)
        self.assertNotIn(secret, Path(hook.LOG_PATH).read_text())
        self.assertNotIn(secret, self.alert.read_text())

    def test_concurrent_supervisor_queues_rerun(self):
        import fcntl
        lf = open(hook.LOCK_PATH, "a+")
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            popen, calls = self.fake_checker(0)
            self.run_sup(popen)
            self.assertEqual(calls, [])
            self.assertTrue(os.path.exists(hook.RERUN_PATH))
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def test_does_not_touch_cio_wake_or_kill(self):
        wake = self.repo / "pod" / "runner_control" / "cio_wake_request.json"
        wake.write_text('{"event": "x"}')
        kill = self.repo / "pod" / "runner_control" / "KILL"
        kill.write_text("1")
        popen, _ = self.fake_checker(1)
        self.run_sup(popen)
        self.assertEqual(wake.read_text(), '{"event": "x"}')
        self.assertTrue(kill.exists())


class NoOtherPushPaths(unittest.TestCase):
    def test_runner_and_pod_engine_do_not_push(self):
        for name in ("daily_paper_runner.py", "run_daily_paper.py", "pod_engine.py", "vault_crypto.py"):
            src = (HERE / name).read_text()
            self.assertNotRegex(src, r'\"git\",\s*\"push\"', name)
            self.assertNotRegex(src, r'_git\([^)]*\"push\"', name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
