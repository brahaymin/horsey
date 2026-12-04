#!/usr/bin/env python3
"""Cboe fetch headers: cdn-api.cboe.com 403s the default python-requests User-Agent.
Run: /tmp/hz_venv/bin/python scripts/test_cboe_headers.py
"""
import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

MOD_PATH = os.environ.get("MONITOR_MODULE") or str(Path(__file__).resolve().parent / "spy_gamma_monitor.py")
_spec = importlib.util.spec_from_file_location("_sgm_under_test", MOD_PATH)
sgm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sgm)


class CboeHeaders(unittest.TestCase):
    def test_module_constant_has_required_headers(self):
        h = sgm.CBOE_HEADERS
        self.assertIn("Mozilla/5.0", h["User-Agent"])
        self.assertEqual(h["Accept"], "application/json")
        self.assertEqual(h["Origin"], "https://www.cboe.com")
        self.assertEqual(h["Referer"], "https://www.cboe.com/")

    def test_cboe_request_sends_browser_headers(self):
        captured = {}

        class Resp:
            status_code = 200
            content = b"{}"

            def json(self):
                return {}

        def fake_get(url, headers=None, timeout=None, **kwargs):
            captured.update(url=url, headers=dict(headers or {}), timeout=timeout)
            return Resp()

        with mock.patch.object(sgm.requests, "get", fake_get):
            r = sgm.cboe_request("https://cdn.cboe.com/api/global/delayed_quotes/options/SPY.json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(captured["headers"]["Accept"], "application/json")
        self.assertEqual(captured["headers"]["Origin"], "https://www.cboe.com")
        self.assertEqual(captured["headers"]["Referer"], "https://www.cboe.com/")
        self.assertIn("Mozilla/5.0", captured["headers"]["User-Agent"])
        self.assertEqual(captured["headers"], sgm.CBOE_HEADERS)
        self.assertNotIn("python-requests", captured["headers"]["User-Agent"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
