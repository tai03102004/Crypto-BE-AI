"""Tests for the drawdown kill switch and its wiring into the runner and manual orders."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor  # noqa: E402
from kill_switch import DrawdownKillSwitch, entries_allowed, main as ks_main  # noqa: E402


class Clock:
    def __init__(self):
        self.t = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


class KillSwitchLogicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ks.json"
        self.clock = Clock()
        self.alert = mock.Mock()
        self.ks = DrawdownKillSwitch(self.path, max_drawdown_pct=0.15, max_daily_loss_pct=0.05,
                                     alert_fn=self.alert, now_fn=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_allows_normal_equity_and_tracks_peak(self):
        self.assertEqual(self.ks.check(1000.0), (True, "OK"))
        self.assertEqual(self.ks.check(1100.0), (True, "OK"))
        self.assertEqual(self.ks.status()["peak_equity"], 1100.0)
        self.alert.assert_not_called()

    def test_daily_loss_trips_and_latches_across_days_and_restarts(self):
        self.ks.check(1000.0)
        allowed, reason = self.ks.check(949.0)  # -5.1% today
        self.assertFalse(allowed)
        self.assertIn("DAILY_LOSS", reason)
        self.alert.assert_called_once()
        # Next day, equity recovered, new instance: still blocked until manual reset.
        self.clock.t += timedelta(days=1)
        ks2 = DrawdownKillSwitch(self.path, 0.15, 0.05, now_fn=self.clock)
        self.assertFalse(ks2.check(1200.0)[0])
        self.assertTrue(ks2.is_tripped())

    def test_drawdown_from_peak_trips_over_several_days(self):
        self.ks.check(1000.0)
        for equity in (970.0, 940.0, 910.0, 880.0):  # ~3%/day, never hits the daily limit
            self.clock.t += timedelta(days=1)
            self.assertTrue(self.ks.check(equity)[0])
        self.clock.t += timedelta(days=1)
        allowed, reason = self.ks.check(849.0)  # 15.1% below the 1000 peak
        self.assertFalse(allowed)
        self.assertIn("MAX_DRAWDOWN", reason)

    def test_daily_anchor_resets_each_utc_day(self):
        self.ks.check(1000.0)
        self.assertTrue(self.ks.check(960.0)[0])  # -4% today
        self.clock.t += timedelta(days=1)
        self.assertTrue(self.ks.check(960.0)[0])  # new day anchor = 960
        self.assertEqual(self.ks.status()["day_start_equity"], 960.0)

    def test_reset_rearms(self):
        self.ks.check(1000.0)
        self.ks.check(800.0)
        self.assertTrue(self.ks.is_tripped())
        self.ks.reset()
        self.assertFalse(self.ks.is_tripped())
        self.assertTrue(self.ks.check(800.0)[0])  # anchors restart from the current equity

    def test_invalid_or_unreadable_inputs_fail_closed(self):
        self.assertFalse(self.ks.check(0.0)[0])
        self.assertFalse(self.ks.is_tripped())  # missing equity blocks but does not latch
        self.path.write_text("{not json")
        self.assertTrue(self.ks.is_tripped())
        self.assertFalse(self.ks.check(1000.0)[0])

    def test_bad_limits_rejected(self):
        with self.assertRaises(ValueError):
            DrawdownKillSwitch(self.path, max_drawdown_pct=15, max_daily_loss_pct=0.05)

    def test_cli_status_and_reset(self):
        self.ks.check(1000.0)
        self.ks.check(500.0)
        with mock.patch("sys.stdout"):
            self.assertEqual(ks_main(["--status", "--state-file", str(self.path)]), 0)
            self.assertEqual(ks_main(["--reset", "--state-file", str(self.path)]), 0)
        self.assertFalse(json.loads(self.path.read_text())["tripped"])


class EquitySourceTest(unittest.TestCase):
    def test_equity_api_error_blocks_entries(self):
        ex = mock.Mock()
        ex.get_account_equity.side_effect = ConnectionError("HTTP 503")
        with tempfile.TemporaryDirectory() as d:
            allowed, reason = entries_allowed(DrawdownKillSwitch(Path(d) / "ks.json", 0.15, 0.05), ex)
        self.assertFalse(allowed)
        self.assertIn("EQUITY_UNAVAILABLE", reason)

    def test_futures_equity_raises_on_http_error(self):
        ex = BinanceExecutor(mode="DRY_RUN")
        ex.mode, ex.market_type = "TESTNET", "FUTURES"
        ex.session = mock.Mock()
        ex.session.get.return_value = mock.Mock(status_code=401, text="bad key")
        with self.assertRaises(ConnectionError):
            ex.get_account_equity()
        ex.session.get.return_value = mock.Mock(status_code=200, json=lambda: {"totalMarginBalance": "4987.5"})
        self.assertEqual(ex.get_account_equity(), 4987.5)

    def test_dry_run_equity_includes_unrealized(self):
        ex = BinanceExecutor(mode="DRY_RUN", default_dry_run_equity=1000.0)
        ex.mock_positions = {"BTCUSDT": {"unrealized_pnl": -25.0}}
        self.assertEqual(ex.get_account_equity(), 975.0)


class KillSwitchWiringTest(unittest.TestCase):
    def _runner_with_breakout(self, d, trip: bool):
        import pandas as pd
        from live_shadow_runner import LiveShadowRunner
        r = LiveShadowRunner(log_dir=Path(d), intervals=["4h"])
        r.trading_permitted = True
        r.send_telegram_alert = mock.Mock()
        if trip:
            r.kill_switch.check(10000.0)
        ts = pd.date_range("2026-01-01", periods=80, freq="4h", tz="UTC")
        df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0,
                           "close": 100.0, "volume": 1.0})
        df.loc[df.index[-1], ["high", "close"]] = [130.0, 128.0]  # Donchian 55 breakout
        r.candle_cache["BTCUSDT_4h"] = df
        return r

    def test_runner_skips_entries_when_tripped(self):
        with mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "TELEGRAM_BOT_TOKEN": ""}):
            # Control: same data with the switch armed is processed as a signal.
            with tempfile.TemporaryDirectory() as d:
                r = self._runner_with_breakout(d, trip=False)
                with mock.patch.object(r.engine, "evaluate_candidate", wraps=r.engine.evaluate_candidate) as ev:
                    r.scan_for_breakouts()
                ev.assert_called()
                self.assertTrue(r.processed_signals)

            with tempfile.TemporaryDirectory() as d:
                r = self._runner_with_breakout(d, trip=True)
                # DRY_RUN equity is 1000 vs a 10000 peak -> 90% drawdown -> tripped.
                with mock.patch.object(r.engine, "evaluate_candidate") as ev, \
                        mock.patch.object(r.executor, "atomic_market_entry_with_stop") as entry:
                    self.assertEqual(r.scan_for_breakouts(), [])
                ev.assert_not_called()
                entry.assert_not_called()
                self.assertEqual(r.processed_signals, set())
                self.assertTrue(r.kill_switch.is_tripped())
                incidents = (Path(d) / "infrastructure_incidents.jsonl").read_text()
                self.assertIn("ENTRIES_BLOCKED_BY_RISK", incidents)

    def test_manual_entry_blocked_when_tripped(self):
        import manual_order
        with tempfile.TemporaryDirectory() as d:
            state_file = Path(d) / "live_runner_state.json"
            ks = DrawdownKillSwitch(Path(d) / "kill_switch_state.json", 0.15, 0.05)
            ks.check(1000.0)
            ks.check(100.0)
            with mock.patch.object(manual_order, "RUNNER_STATE_FILE", state_file), \
                    mock.patch.object(manual_order, "get_current_price", return_value=50000.0), \
                    mock.patch.object(manual_order, "send_telegram"), \
                    mock.patch.object(manual_order, "load_env"), \
                    mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "MAX_ORDER_USDT": "500"}), \
                    mock.patch.object(BinanceExecutor, "atomic_market_entry_with_stop") as entry:
                self.assertFalse(manual_order.execute_buy("BTCUSDT", 0.002, timeframe="1h"))
            entry.assert_not_called()
            self.assertFalse(state_file.exists())


if __name__ == "__main__":
    unittest.main()
