"""Tests for the read-only process watchdog (alerts on transitions, reminders, recovery)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

import process_watchdog as wd  # noqa: E402


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.hb = d / "hb.json"
        self.hb.write_text("{}")
        self.state = d / "wd.json"
        self.watches = [{"name": "S", "pattern": "x", "heartbeat": self.hb, "max_age_s": 600}]
        self.alert = mock.Mock()
        self.alive = True
        self.t0 = self.hb.stat().st_mtime

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, now, boot=None):
        # boot=None: boot time unknown, so no boot grace (CI runners may have just booted).
        with mock.patch("sys.stdout"):
            return wd.run(self.state, self.watches, self.alert, now=now, alive_fn=lambda p: self.alive,
                          boot_time_fn=lambda: boot)

    def test_healthy_sends_nothing(self):
        self.assertTrue(self._run(self.t0 + 60)["S"]["ok"])
        self.alert.assert_not_called()

    def test_dead_process_alerts_once_then_reminds_then_recovers(self):
        self.alive = False
        self._run(self.t0 + 60)
        self.assertEqual(self.alert.call_count, 1)
        self.assertIn("DOWN", self.alert.call_args[0][0])
        self._run(self.t0 + 360)  # 5 min later: no spam
        self.assertEqual(self.alert.call_count, 1)
        self._run(self.t0 + 60 + wd.REMIND_HOURS * 3600)  # reminder
        self.assertEqual(self.alert.call_count, 2)
        self.assertIn("still DOWN", self.alert.call_args[0][0])
        self.alive = True
        os.utime(self.hb, (self.t0 + 7 * 3600, self.t0 + 7 * 3600))
        self._run(self.t0 + 7 * 3600 + 30)
        self.assertEqual(self.alert.call_count, 3)
        self.assertIn("RECOVERED", self.alert.call_args[0][0])

    def test_stale_heartbeat_is_down_even_if_process_alive(self):
        state = self._run(self.t0 + 3600)
        self.assertFalse(state["S"]["ok"])
        self.assertIn("stale", state["S"]["problems"][0])

    def test_missing_heartbeat_is_down(self):
        self.hb.unlink()
        self.assertFalse(self._run(self.t0)["S"]["ok"])

    def test_status_mode_writes_nothing(self):
        self.alive = False
        with mock.patch("sys.stdout"):
            wd.run(self.state, self.watches, self.alert, now=self.t0, alive_fn=lambda p: False, notify=False,
                   boot_time_fn=lambda: None)
        self.alert.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_boot_grace_does_not_judge_pre_reboot_heartbeats(self):
        now = self.t0 + 3600                      # heartbeat 1h old: written before the reboot
        state = self._run(now, boot=now - 120)    # booted 2 min ago
        self.alert.assert_not_called()
        self.assertNotIn("S", state)
        state = self._run(now + wd.BOOT_GRACE_S, boot=now - 120)  # grace over: judged
        self.assertFalse(state["S"]["ok"])
        self.assertEqual(self.alert.call_count, 1)

    def test_failed_alert_is_retried_next_run(self):
        self.alive = False
        self.alert.return_value = False           # e.g. no network yet
        state = self._run(self.t0 + 60)
        self.assertIn("DOWN", state["S"]["unsent_alert"])
        self.assertIsNone(state["S"]["last_alert"])
        self.alert.return_value = True
        state = self._run(self.t0 + 360)
        self.assertEqual(self.alert.call_count, 2)
        self.assertIn("DOWN", self.alert.call_args[0][0])
        self.assertNotIn("unsent_alert", state["S"])
        self._run(self.t0 + 660)                   # delivered: no more retries
        self.assertEqual(self.alert.call_count, 2)

    def test_unconfigured_telegram_is_not_retried(self):
        self.alive = False
        self.alert.return_value = None
        state = self._run(self.t0 + 60)
        self.assertNotIn("unsent_alert", state["S"])

    def test_degraded_heartbeat_is_a_problem(self):
        self.watches[0]["max_cycle_errors"] = 10
        self.hb.write_text(json.dumps({"consecutive_cycle_errors": 3, "last_cycle_error": "TimeoutError"}))
        self.assertTrue(self._run(self.t0 + 60)["S"]["ok"])
        self.hb.write_text(json.dumps({"consecutive_cycle_errors": 12, "last_cycle_error": "TimeoutError: x"}))
        state = self._run(self.hb.stat().st_mtime + 60)
        self.assertFalse(state["S"]["ok"])
        self.assertIn("DEGRADED", state["S"]["problems"][0])

    def test_real_boot_time_parses(self):
        bt = wd.system_boot_time()
        if bt is not None:
            self.assertLess(bt, wd.time.time())


if __name__ == "__main__":
    unittest.main()
