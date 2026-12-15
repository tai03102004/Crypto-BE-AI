"""
Regression tests for the execution-safety fixes:
  1. Executor fails closed when TESTNET/LIVE credentials are missing.
  2. Reconciliation locks trading when a missing stop cannot be re-placed.
  3. Breakeven stop move never leaves a position without a stop.
  4. Manual orders go through atomic entry + native stop and respect the notional cap.
  5. Dashboard order endpoint requires a token and binds to loopback by default.
  6. state_io: atomic writes and re-entrant cross-process lock.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor  # noqa: E402
from reconciliation_engine import ReconciliationEngine  # noqa: E402
import state_io  # noqa: E402


class ExecutorFailClosedTest(unittest.TestCase):
    def test_missing_credentials_raise_instead_of_silent_dry_run(self):
        for mode in ("TESTNET", "LIVE"):
            with self.assertRaises(ValueError):
                BinanceExecutor(api_key="", api_secret="", mode=mode)

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ValueError):
            BinanceExecutor(mode="PAPERX")

    def test_position_query_error_raises_instead_of_empty(self):
        # An empty map would make reconciliation retire live trades and cancel their stops.
        with mock.patch.object(BinanceExecutor, "_load_exchange_filters"):
            ex = BinanceExecutor(api_key="k", api_secret="s", mode="TESTNET")
        ex.session.get = mock.Mock(return_value=mock.Mock(status_code=401, text='{"code":-2015}'))
        with self.assertRaises(ConnectionError):
            ex.get_exchange_positions()

    def test_credentials_prefer_futures_testnet_keys(self):
        from binance_executor import credentials_from_env
        env = {"BINANCE_API_KEY": "live", "BINANCE_API_SECRET": "lsec",
               "FUTURES_TESTNET_API_KEY": "ft", "FUTURES_TESTNET_API_SECRET": "fsec"}
        self.assertEqual(credentials_from_env("TESTNET", "FUTURES", env), ("ft", "fsec"))
        self.assertEqual(credentials_from_env("LIVE", "FUTURES", env), ("live", "lsec"))
        self.assertEqual(credentials_from_env("TESTNET", "SPOT", env), ("live", "lsec"))
        env.pop("FUTURES_TESTNET_API_KEY")
        self.assertEqual(credentials_from_env("TESTNET", "FUTURES", env), ("live", "lsec"))


class ReconciliationApiErrorTest(unittest.TestCase):
    def test_position_api_error_trips_circuit_breaker_and_keeps_stops(self):
        ex = BinanceExecutor(mode="DRY_RUN")
        ex.get_exchange_positions = mock.Mock(side_effect=ConnectionError("HTTP 429"))
        ex.cancel_order = mock.Mock()
        with tempfile.TemporaryDirectory() as d:
            sf = Path(d) / "s.json"
            sf.write_text(json.dumps({"active_trades": {"BTCUSDT_4h": {
                "asset": "BTCUSDT", "side": "LONG", "size": 0.01, "entry_price": 1.0}}}))
            report = ReconciliationEngine(executor=ex, state_file=sf).reconcile()
            self.assertFalse(report.trading_permitted)
            ex.cancel_order.assert_not_called()
            self.assertIn("BTCUSDT_4h", json.loads(sf.read_text())["active_trades"])


class ReconciliationFailClosedTest(unittest.TestCase):
    def _engine_with_naked_position(self, tmp: Path, heal_status: str):
        ex = BinanceExecutor(mode="DRY_RUN")
        ex.place_market_buy("BTCUSDT", 0.01)  # open position, no stop
        state_file = tmp / "live_runner_state.json"
        state_file.write_text(json.dumps({
            "processed_signals": [],
            "active_trades": {"BTCUSDT_4h": {
                "asset": "BTCUSDT", "side": "LONG", "size": 0.01,
                "entry_price": 50000.0, "stop_loss": 48000.0,
            }},
        }))
        ex.place_native_stop_loss = mock.Mock(return_value={"status": heal_status, "orderId": "S1"})
        return ReconciliationEngine(executor=ex, state_file=state_file)

    def test_failed_stop_heal_locks_trading(self):
        with tempfile.TemporaryDirectory() as d:
            report = self._engine_with_naked_position(Path(d), "FAILED").reconcile()
        self.assertFalse(report.trading_permitted)
        self.assertEqual(report.status, "UNSAFE_TRADING_LOCKED")

    def test_successful_stop_heal_permits_trading(self):
        with tempfile.TemporaryDirectory() as d:
            report = self._engine_with_naked_position(Path(d), "NEW").reconcile()
        self.assertTrue(report.trading_permitted)
        self.assertEqual(report.status, "ISSUES_HEALED")


class BreakevenStopMoveTest(unittest.TestCase):
    def _runner(self, place_results, verify=True):
        from live_shadow_runner import LiveShadowRunner
        calls = []
        ex = mock.Mock()
        ex.get_position_mode.return_value = "ONE_WAY"
        ex.place_native_stop_loss.side_effect = lambda **kw: (calls.append(("place", kw["stop_price"])), place_results.pop(0))[1]
        ex.cancel_order.side_effect = lambda sym, oid: calls.append(("cancel", oid))
        ex.verify_order_status.return_value = verify
        ex.close_position_market.side_effect = lambda *a: calls.append(("panic",)) or {"status": "FILLED"}
        fake = SimpleNamespace(executor=ex, log_incident=mock.Mock(), send_telegram_alert=mock.Mock())
        move = lambda trade: LiveShadowRunner._move_stop_to_breakeven(fake, "BTCUSDT", trade, "LONG", 100.0)
        return move, calls

    def _trade(self):
        return {"size": 1.0, "sl_order_id": "OLD", "stop_loss": 95.0}

    def test_new_stop_placed_before_old_cancelled(self):
        move, calls = self._runner([{"status": "NEW", "orderId": "NEW1"}])
        trade = self._trade()
        self.assertTrue(move(trade))
        self.assertEqual(calls, [("place", 100.0), ("cancel", "OLD")])
        self.assertEqual(trade["sl_order_id"], "NEW1")

    def test_rejected_second_stop_swaps_then_restores_old(self):
        move, calls = self._runner([
            {"status": "FAILED", "error": {"code": -4130}},
            {"status": "FAILED"},
            {"status": "NEW", "orderId": "RESTORED"},
        ])
        trade = self._trade()
        self.assertFalse(move(trade))
        self.assertEqual(calls, [("place", 100.0), ("cancel", "OLD"), ("place", 100.0), ("place", 95.0)])
        self.assertEqual(trade["sl_order_id"], "RESTORED")
        self.assertNotIn("emergency_closed", trade)

    def test_total_failure_emergency_closes(self):
        move, calls = self._runner([{"status": "FAILED"}] * 3)
        trade = self._trade()
        self.assertFalse(move(trade))
        self.assertEqual(calls[-1], ("panic",))
        self.assertTrue(trade["emergency_closed"])


class AdoptedOrphanExitTest(unittest.TestCase):
    def test_orphan_without_initial_risk_exits_cleanly(self):
        import pandas as pd
        from live_shadow_runner import LiveShadowRunner
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "TELEGRAM_BOT_TOKEN": ""}):
            r = LiveShadowRunner(log_dir=Path(d), intervals=["4h"])
            r.send_telegram_alert = mock.Mock()
            ts = pd.date_range("2026-01-01", periods=30, freq="4h", tz="UTC")
            df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0,
                               "close": 100.0, "volume": 1.0})
            df.loc[df.index[-1], ["low", "close"]] = [80.0, 85.0]  # last bar breaks the stop
            r.candle_cache["BTCUSDT_4h"] = df
            # Shape written by ReconciliationEngine for an adopted orphan (no initial_dollar_risk).
            r.active_trades = {"BTCUSDT_adopted_1": {
                "breakout_id": "BTCUSDT_adopted_1", "asset": "BTCUSDT", "side": "LONG",
                "timeframe": "4h", "entry_time": "2026-01-01 00:00:00 UTC", "entry_price": 100.0,
                "stop_loss": 97.0, "initial_stop_loss": 97.0, "size": 0.01,
                "sl_order_id": None, "ai_decision": "PASS", "is_adopted_orphan": True,
            }}
            exited = r.check_active_trade_exits()
        self.assertEqual(len(exited), 1)
        self.assertAlmostEqual(exited[0]["eventual_realized_r"], (97.0 - 100.0) / 3.0)
        self.assertNotIn("BTCUSDT_adopted_1", r.active_trades)


class ShortSignalScanTest(unittest.TestCase):
    def test_short_signals_do_not_abort_the_scan(self):
        """SHORT has no AI threshold (None); formatting it used to raise TypeError mid-scan."""
        import pandas as pd
        from live_shadow_runner import LiveShadowRunner
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "TELEGRAM_BOT_TOKEN": ""}):
            r = LiveShadowRunner(log_dir=Path(d), symbols=["BTCUSDT", "ETHUSDT"], intervals=["4h"])
            r.trading_permitted = True
            r.send_telegram_alert = mock.Mock()
            ts = pd.date_range("2026-01-01", periods=80, freq="4h", tz="UTC")
            for sym, px in (("BTCUSDT", 100.0), ("ETHUSDT", 50.0)):
                df = pd.DataFrame({"timestamp": ts, "open": px, "high": px * 1.01, "low": px * 0.99,
                                   "close": px, "volume": 1.0})
                df.loc[df.index[-1], ["low", "close"]] = [px * 0.80, px * 0.82]  # Donchian 55 breakdown
                r.candle_cache[f"{sym}_4h"] = df
            r.now_fn = lambda: ts[-1] + pd.Timedelta("4h") + pd.Timedelta("1min")
            detections = r.scan_for_breakouts()
            self.assertEqual(sorted(x["side"] for x in detections), ["SHORT", "SHORT"])
            self.assertEqual(sorted(t["asset"] for t in r.active_trades.values()), ["BTCUSDT", "ETHUSDT"])
            self.assertTrue(all(t["sl_order_id"] for t in r.active_trades.values()))
            msgs = " ".join(c.args[0] for c in r.send_telegram_alert.call_args_list)
            self.assertIn("N/A (SHORT baseline)", msgs)


class ManualOrderTest(unittest.TestCase):
    def setUp(self):
        import manual_order
        self.mo = manual_order
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmp.name) / "live_runner_state.json"
        self.patches = [
            mock.patch.object(manual_order, "RUNNER_STATE_FILE", self.state_file),
            mock.patch.object(manual_order, "get_current_price", return_value=50000.0),
            mock.patch.object(manual_order, "send_telegram"),
            mock.patch.object(manual_order, "DualPaperPortfolio"),
            mock.patch.object(manual_order, "load_env"),
            mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "MAX_ORDER_USDT": "500"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_buy_uses_atomic_entry_and_records_stop(self):
        with mock.patch.object(BinanceExecutor, "atomic_market_entry_with_stop",
                               autospec=True, wraps=BinanceExecutor.atomic_market_entry_with_stop) as atomic:
            self.assertTrue(self.mo.execute_buy("BTCUSDT", 0.002, timeframe="1h"))
        atomic.assert_called_once()
        trade = json.loads(self.state_file.read_text())["active_trades"]["BTCUSDT_1h"]
        self.assertTrue(trade["sl_order_id"])
        self.assertAlmostEqual(trade["stop_loss"], 49000.0)

    def test_short_stop_is_above_entry(self):
        self.assertTrue(self.mo.execute_short("BTCUSDT", 0.002, timeframe="4h"))
        trade = json.loads(self.state_file.read_text())["active_trades"]["BTCUSDT_4h"]
        self.assertEqual(trade["side"], "SHORT")
        self.assertGreater(trade["stop_loss"], trade["entry_price"])
        self.assertTrue(trade["sl_order_id"])

    def test_notional_cap_enforced(self):
        self.assertFalse(self.mo.execute_buy("BTCUSDT", 1.0, timeframe="1h"))  # $50k > $500
        self.assertFalse(self.state_file.exists())

    def test_failed_stop_does_not_record_trade(self):
        with mock.patch.object(BinanceExecutor, "atomic_market_entry_with_stop",
                               return_value={"success": False, "error": "x", "emergency_closed": True}):
            self.assertFalse(self.mo.execute_buy("BTCUSDT", 0.002))
        self.assertFalse(self.state_file.exists())


class DashboardAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import dashboard_server
        cls.ds = dashboard_server
        cls.server = HTTPServer(("127.0.0.1", 0), dashboard_server.DashboardHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _post(self, headers):
        body = json.dumps({"action": "buy", "symbol": "BTCUSDT"}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/order", data=body, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_default_bind_is_loopback(self):
        if "DASHBOARD_HOST" not in os.environ:
            self.assertEqual(self.ds.HOST, "127.0.0.1")

    def test_order_without_token_forbidden(self):
        self.assertEqual(self._post({}), 403)

    def test_order_with_wrong_token_forbidden(self):
        self.assertEqual(self._post({"X-Dashboard-Token": "nope"}), 403)

    def test_cross_origin_request_forbidden(self):
        self.assertEqual(self._post({"X-Dashboard-Token": self.ds.DASHBOARD_TOKEN,
                                     "Origin": "http://evil.example"}), 403)

    def test_order_with_token_accepted(self):
        import manual_order
        with mock.patch.object(manual_order, "execute_buy", return_value=True) as buy:
            self.assertEqual(self._post({"X-Dashboard-Token": self.ds.DASHBOARD_TOKEN}), 200)
        buy.assert_called_once()

    def test_html_embeds_token(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r:
            html = r.read().decode()
        self.assertIn(self.ds.DASHBOARD_TOKEN, html)
        self.assertNotIn("__DASHBOARD_TOKEN__", html)


class StateIOTest(unittest.TestCase):
    def test_atomic_write_and_reentrant_lock(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            with state_io.state_lock(p):
                with state_io.state_lock(p):  # must not self-deadlock
                    state_io.atomic_write_json(p, {"a": 1})
            self.assertEqual(json.loads(p.read_text()), {"a": 1})
            self.assertEqual([f.name for f in Path(d).iterdir() if f.suffix == ".tmp"], [])


if __name__ == "__main__":
    unittest.main()
