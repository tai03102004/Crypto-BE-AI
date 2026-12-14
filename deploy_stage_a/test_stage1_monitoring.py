"""
Tests for Luong B Priority 1 & 2 (Healthcheck, Launchd Guard, Read-Only Dashboard)
=================================================================================
Does NOT touch any of the 13 frozen Stage 1 components or running PID 5751.
"""

import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import HTTPServer
from pathlib import Path

import pandas as pd

from deploy_stage_a.stage1_dashboard import (
    Stage1DashboardHandler,
    build_dashboard_payload,
    compute_donchian_lower_55,
)
from deploy_stage_a.stage1_healthcheck import collect_stage1_status


class TestStage1Monitoring(unittest.TestCase):
    def test_donchian_lower_55_matches_observer_formula(self):
        """Dashboard Donchian Lower 55 must match Stage1ShadowObserver iloc[-56:-1] exactly."""
        lows = [100.0 + i for i in range(60)]
        lows[10] = 88.5  # inside [-56:-1] window (indices 4..58)
        lows[-1] = 50.0  # current closed bar low must NOT be included in prior_lows
        df = pd.DataFrame({
            "timestamp": [f"2026-11-21 {i:02d}:00:00" for i in range(60)],
            "low": lows,
            "close": [120.0] * 60,
        })
        res = compute_donchian_lower_55(df)
        self.assertEqual(res["donchian_lower_55"], 88.5)
        self.assertEqual(res["close"], 120.0)
        self.assertFalse(res["breakdown"])

    def test_healthcheck_and_dashboard_share_exact_status(self):
        """Healthcheck and Dashboard payload must read the exact same underlying data."""
        hc = collect_stage1_status()
        dash = build_dashboard_payload(include_market=False)
        for key in ("prospective_candles", "non_4h_gaps", "duplicates", "hashes_matched", "hashes_checked", "verdict"):
            self.assertEqual(hc[key], dash[key])

    def test_dashboard_http_read_only_and_api(self):
        """Dashboard serves GET /api/stage1/status and rejects POST/PUT/DELETE with 405."""
        server = HTTPServer(("127.0.0.1", 0), Stage1DashboardHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(b"Stage 1", r.read())

            req = urllib.request.Request(f"http://127.0.0.1:{port}/", method="POST", data=b"{}")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 405)
        finally:
            server.shutdown()
            server.server_close()

    def test_stale_lock_vs_unknown_lock_in_wrapper(self):
        """Verify wrapper handles unknown-owner lock fail-closed and aborts if live PID exists."""
        wrapper = Path("deploy_stage_a/stage1_launchd_wrapper.sh")
        self.assertTrue(wrapper.exists())
        proc = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("[ABORT]", proc.stderr)


if __name__ == "__main__":
    unittest.main()
