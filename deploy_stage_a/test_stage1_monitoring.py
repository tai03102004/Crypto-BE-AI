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

    # ------------------------------------------------------------------
    # Launchd wrapper: always exercised on a SANDBOXED copy. The real wrapper
    # (and the real observer) must never be started by a test: the previous
    # version of this test ran the real wrapper and only passed because the
    # live Stage 1 was running; without it, it would have launched Stage 1.
    # ------------------------------------------------------------------
    def _sandbox_wrapper(self, root: Path, token: str) -> Path:
        src = Path("deploy_stage_a/stage1_launchd_wrapper.sh").read_text()
        fake_py = root / "fake_python.sh"
        fake_py.write_text("#!/bin/bash\necho \"FAKE_OBSERVER_STARTED $*\" >> \"$(dirname \"$0\")/started.log\"\n")
        fake_py.chmod(0o755)
        sbx = (src.replace('REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"', f'REPO_ROOT="{root}"')
                  .replace('PYTHON_BIN="${REPO_ROOT}/.venv/bin/python3"', f'PYTHON_BIN="{fake_py}"')
                  .replace("exec /usr/bin/caffeinate -dimsu ", "exec ")
                  .replace("stage1_shadow_observer", token))
        self.assertNotIn("/Users/macbookpro14m1pro", sbx)
        exec_lines = [l for l in sbx.splitlines() if l.startswith("exec ")]
        self.assertEqual(exec_lines, [f'exec "${{PYTHON_BIN}}" -m deploy_stage_a.{token} --interval 60'])
        self.assertNotIn("stage1_shadow_observer", sbx)
        w = root / "wrapper.sh"
        w.write_text(sbx)
        (root / "deploy_stage_a" / "logs").mkdir(parents=True)
        return w

    def test_wrapper_unknown_owner_lock_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            w = self._sandbox_wrapper(root, f"sbx_obs_{os.getpid()}_a")
            (root / "deploy_stage_a" / "logs" / "stage1_observer.lock").mkdir()   # lock without owner.pid
            proc = subprocess.run(["bash", str(w)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("unknown owner", proc.stderr)
            self.assertFalse((root / "started.log").exists())

    def test_wrapper_aborts_when_observer_already_running(self):
        token = f"sbx_obs_{os.getpid()}_b"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            w = self._sandbox_wrapper(root, token)
            live = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", f"deploy_stage_a.{token}"])
            try:
                proc = subprocess.run(["bash", str(w)], capture_output=True, text=True, timeout=30)
            finally:
                live.kill()
                live.wait()
            self.assertEqual(proc.returncode, 0)
            self.assertIn("[ABORT]", proc.stderr)
            self.assertFalse((root / "started.log").exists())

    def test_wrapper_recovers_stale_lock_and_starts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            w = self._sandbox_wrapper(root, f"sbx_obs_{os.getpid()}_c")
            lock = root / "deploy_stage_a" / "logs" / "stage1_observer.lock"
            lock.mkdir()
            (lock / "owner.pid").write_text("999999")                        # dead owner
            proc = subprocess.run(["bash", str(w)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("FAKE_OBSERVER_STARTED", (root / "started.log").read_text())
            self.assertIn("RECOVER_STALE_LOCK", (root / "deploy_stage_a" / "logs" / "stage1_launchd_lifecycle.log").read_text())


if __name__ == "__main__":
    unittest.main()
