"""
Execution hardening (2026-12-15):
  1. Exits close on the exchange first, confirm against the position, then cancel the stop;
     a failed close keeps the trade and its stop and is retried (alerts throttled).
  2. Reconciliation ignores AI-VETO shadow trades (no exchange position) and does not let
     them mask an orphan position.
  3. The daemon reconciles periodically while trading is unlocked.
  4. Real entries are skipped when sizing is unreliable (balance unreadable / min-order risk).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor  # noqa: E402
from reconciliation_engine import ReconciliationEngine  # noqa: E402

ENV = {"BINANCE_MODE": "DRY_RUN", "TELEGRAM_BOT_TOKEN": "", "PERIODIC_RECONCILE_SECONDS": "900"}


def make_runner(d):
    from live_shadow_runner import LiveShadowRunner
    r = LiveShadowRunner(log_dir=Path(d), intervals=["4h"])
    r.send_telegram_alert = mock.Mock()
    return r


def stop_hit_candles(r):
    import pandas as pd
    ts = pd.date_range("2026-01-01", periods=30, freq="4h", tz="UTC")
    df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0})
    df.loc[df.index[-1], ["low", "close"]] = [80.0, 85.0]
    r.candle_cache["BTCUSDT_4h"] = df


def long_trade(decision="PASS"):
    return {"breakout_id": "B1", "asset": "BTCUSDT", "side": "LONG", "timeframe": "4h",
            "entry_time": "2026-01-01 00:00:00", "entry_price": 100.0, "stop_loss": 97.0,
            "initial_stop_loss": 97.0, "initial_dollar_risk": 0.03, "size": 0.01,
            "sl_order_id": "SL1", "ai_decision": decision}


class ExitPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, ENV)
        self.env.start()
        self.r = make_runner(self.tmp.name)
        stop_hit_candles(self.r)
        self.r.active_trades = {"BTCUSDT_4h": long_trade()}
        self.calls = mock.Mock()
        ex = self.r.executor
        ex.close_position_market = self.calls.close
        ex.cancel_order = self.calls.cancel
        self.calls.close.return_value = {"status": "FILLED"}

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_close_confirmed_then_stop_cancelled(self):
        self.r.executor._position_amount = mock.Mock(side_effect=[0.01, 0.0])
        exited = self.r.check_active_trade_exits()
        self.assertEqual(len(exited), 1)
        self.assertEqual([c[0] for c in self.calls.mock_calls], ["close", "cancel"])
        self.calls.cancel.assert_called_once_with("BTCUSDT", "SL1")
        self.assertNotIn("BTCUSDT_4h", self.r.active_trades)

    def test_failed_close_keeps_trade_and_stop_and_throttles_alerts(self):
        self.r.executor._position_amount = mock.Mock(return_value=0.01)  # never decreases
        self.calls.close.return_value = {"status": "FAILED", "error": "-2019 margin"}
        for _ in range(3):
            self.assertEqual(self.r.check_active_trade_exits(), [])
        self.calls.cancel.assert_not_called()
        self.assertIn("BTCUSDT_4h", self.r.active_trades)
        self.assertEqual(self.r.active_trades["BTCUSDT_4h"]["exit_close_failures"], 3)
        self.assertEqual(self.r.send_telegram_alert.call_count, 1)
        incidents = (Path(self.tmp.name) / "infrastructure_incidents.jsonl").read_text()
        self.assertEqual(incidents.count("EXIT_CLOSE_FAILED"), 1)

    def test_already_flat_sends_no_close(self):
        self.r.executor._position_amount = mock.Mock(return_value=0.0)  # exchange stop filled
        self.assertEqual(len(self.r.check_active_trade_exits()), 1)
        self.calls.close.assert_not_called()
        self.calls.cancel.assert_called_once_with("BTCUSDT", "SL1")

    def test_unreadable_position_retries_later(self):
        self.r.executor._position_amount = mock.Mock(return_value=None)
        self.assertEqual(self.r.check_active_trade_exits(), [])
        self.calls.close.assert_not_called()
        self.assertIn("BTCUSDT_4h", self.r.active_trades)

    def test_veto_trade_exits_without_exchange_close(self):
        self.r.active_trades = {"BTCUSDT_4h": {**long_trade("VETO"), "sl_order_id": None}}
        self.assertEqual(len(self.r.check_active_trade_exits()), 1)
        self.calls.close.assert_not_called()


class ReconciliationShadowTradeTest(unittest.TestCase):
    def _engine(self, d, trades, positions, orders=()):
        ex = mock.Mock()
        ex.get_exchange_positions.return_value = positions
        ex.get_open_orders.return_value = list(orders)
        ex.get_position_mode.return_value = "ONE_WAY"
        ex.place_native_stop_loss.return_value = {"status": "NEW", "orderId": "NEWSL"}
        ex.verify_order_status.return_value = True
        state = Path(d) / "state.json"
        state.write_text(json.dumps({"processed_signals": [], "active_trades": trades}))
        return ReconciliationEngine(executor=ex, state_file=state), ex, state

    def test_veto_shadow_trade_is_not_retired(self):
        with tempfile.TemporaryDirectory() as d:
            eng, ex, state = self._engine(d, {"BTCUSDT_4h": long_trade("VETO")}, {})
            report = eng.reconcile()
            self.assertEqual(report.status, "CLEAN_SYNCHRONIZED")
            self.assertIn("BTCUSDT_4h", json.loads(state.read_text())["active_trades"])
            ex.cancel_order.assert_not_called()

    def test_veto_trade_does_not_mask_orphan_position(self):
        with tempfile.TemporaryDirectory() as d:
            pos = {"BTCUSDT": {"symbol": "BTCUSDT", "side": "LONG", "amount": 0.02, "entry_price": 100.0}}
            eng, ex, state = self._engine(d, {"BTCUSDT_4h": long_trade("VETO")}, pos)
            report = eng.reconcile()
            self.assertTrue(any("Orphan" in i for i in report.issues_detected), report.issues_detected)
            ex.place_native_stop_loss.assert_called()  # orphan gets a protective stop

    def test_pass_trade_still_retired_when_flat(self):
        with tempfile.TemporaryDirectory() as d:
            eng, ex, state = self._engine(d, {"BTCUSDT_4h": long_trade("PASS")}, {})
            eng.reconcile()
            self.assertNotIn("BTCUSDT_4h", json.loads(state.read_text())["active_trades"])


class PeriodicReconciliationTest(unittest.TestCase):
    def test_daemon_reconciles_periodically_while_unlocked(self):
        import live_shadow_runner as lsr

        class FakeRunner:
            symbols, intervals, candle_cache, trading_permitted = ["BTCUSDT"], ["4h"], {}, True

            def __init__(self):
                self.state_file = Path(tmp.name) / "s.json"
                self.recon_contexts = []

            def run_startup_reconciliation(self, context="STARTUP"):
                self.recon_contexts.append(context)

            def update_data(self): pass
            def _load_state(self): pass
            def _save_state(self): pass
            def check_active_trade_exits(self): return []
            def scan_for_breakouts(self): return []
            def log_incident(self, *a, **k): pass
            def write_heartbeat(self, *a, **k): pass

        tmp = tempfile.TemporaryDirectory()
        fake = FakeRunner()
        clock = iter(range(0, 100000, 400))  # each time.time() call advances 400s
        sleeps = {"n": 0}

        def fake_sleep(_):
            sleeps["n"] += 1
            if sleeps["n"] >= 6:
                raise KeyboardInterrupt

        with mock.patch.dict(os.environ, {"PERIODIC_RECONCILE_SECONDS": "900"}), \
                mock.patch.object(lsr, "LiveShadowRunner", return_value=fake), \
                mock.patch.object(lsr.time, "time", side_effect=lambda: next(clock)), \
                mock.patch.object(lsr.time, "sleep", side_effect=fake_sleep), \
                mock.patch("builtins.print"):
            lsr.run_live_daemon(poll_interval_seconds=60)
        tmp.cleanup()
        self.assertGreaterEqual(fake.recon_contexts.count("PERIODIC"), 1)

    def test_periodic_failure_logs_periodic_incident(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            r.reconciliation_engine.reconcile = mock.Mock(
                return_value=mock.Mock(trading_permitted=False, status="UNSAFE_TRADING_LOCKED"))
            r.run_startup_reconciliation(context="PERIODIC")
            self.assertFalse(r.trading_permitted)
            self.assertIn("PERIODIC_RECONCILIATION_FAILED", (Path(d) / "infrastructure_incidents.jsonl").read_text())


class SizingGuardTest(unittest.TestCase):
    def _ex(self, balance, mode="TESTNET"):
        ex = BinanceExecutor(mode="DRY_RUN")
        ex.mode = mode
        ex.get_usdt_balance = mock.Mock(return_value=balance)
        ex.symbol_filters["BTCUSDT"] = {"step_size": 0.001, "min_qty": 0.001, "min_notional": 100.0, "tick_size": 0.1}
        return ex

    def test_normal_size_allowed(self):
        ex = self._ex(5000.0)
        ex.calculate_position_size("BTCUSDT", 50000.0, atr=750.0)
        self.assertIsNone(ex.sizing_block_reason())

    def test_unreadable_balance_blocks_real_entries(self):
        ex = self._ex(0.0)
        ex.calculate_position_size("BTCUSDT", 50000.0, atr=750.0)
        self.assertEqual(ex.sizing_block_reason(), "BALANCE_UNAVAILABLE")

    def test_min_order_risk_overshoot_blocks(self):
        ex = self._ex(50.0)  # $0.50 risk budget, exchange minimum forces ~$105 notional
        ex.calculate_position_size("BTCUSDT", 50000.0, atr=750.0)
        self.assertIn("MIN_ORDER_RISK_TOO_HIGH", ex.sizing_block_reason())

    def test_runner_skips_blocked_pass_entry(self):
        import pandas as pd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            r.trading_permitted = True
            ts = pd.date_range("2026-01-01", periods=80, freq="4h", tz="UTC")
            df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0})
            df.loc[df.index[-1], ["low", "close"]] = [80.0, 82.0]  # SHORT breakdown -> always PASS
            r.candle_cache["BTCUSDT_4h"] = df
            r.now_fn = lambda: ts[-1] + pd.Timedelta("4h") + pd.Timedelta("1min")
            with mock.patch.object(r.executor, "sizing_block_reason", return_value="BALANCE_UNAVAILABLE"), \
                    mock.patch.object(r.executor, "atomic_market_entry_with_stop") as entry:
                r.scan_for_breakouts()
            entry.assert_not_called()
            self.assertEqual(r.active_trades, {})
            self.assertIn("ENTRY_SKIPPED_SIZING", (Path(d) / "infrastructure_incidents.jsonl").read_text())


class OneLiveTradePerSymbolTest(unittest.TestCase):
    def test_second_timeframe_on_same_symbol_is_not_executed(self):
        import pandas as pd
        from live_shadow_runner import LiveShadowRunner
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = LiveShadowRunner(log_dir=Path(d), symbols=["BTCUSDT"], intervals=["15m", "1h"])
            r.send_telegram_alert = mock.Mock()
            r.trading_permitted = True
            for iv, freq in (("15m", "15min"), ("1h", "1h")):
                ts = pd.date_range("2026-01-01", periods=80, freq=freq, tz="UTC")
                df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0})
                df.loc[df.index[-1], ["low", "close"]] = [80.0, 82.0]  # SHORT breakdown on both
                r.candle_cache[f"BTCUSDT_{iv}"] = df
                if iv == "15m":
                    # Fresh relative to the 15m close; the 1h bar then lies in the future (not stale).
                    r.now_fn = (lambda close: (lambda: close))(ts[-1] + pd.Timedelta("16min"))
            with mock.patch.object(r.executor, "atomic_market_entry_with_stop",
                                   wraps=r.executor.atomic_market_entry_with_stop) as entry:
                r.scan_for_breakouts()
            self.assertEqual(entry.call_count, 1)
            self.assertEqual(list(r.active_trades), ["BTCUSDT_15m"])
            self.assertIn("ENTRY_SKIPPED_SYMBOL_BUSY", (Path(d) / "infrastructure_incidents.jsonl").read_text())


class ManualEntrySymbolBusyTest(unittest.TestCase):
    def test_manual_entry_refused_when_symbol_has_position(self):
        import manual_order
        with tempfile.TemporaryDirectory() as d:
            state_file = Path(d) / "live_runner_state.json"
            with mock.patch.object(manual_order, "RUNNER_STATE_FILE", state_file), \
                    mock.patch.object(manual_order, "get_current_price", return_value=50000.0), \
                    mock.patch.object(manual_order, "send_telegram"), \
                    mock.patch.object(manual_order, "load_env"), \
                    mock.patch.dict(os.environ, {"BINANCE_MODE": "DRY_RUN", "MAX_ORDER_USDT": "500"}), \
                    mock.patch.object(BinanceExecutor, "atomic_market_entry_with_stop") as entry:
                with mock.patch.object(BinanceExecutor, "_position_amount", return_value=0.01):
                    self.assertFalse(manual_order.execute_short("BTCUSDT", 0.002, timeframe="1h"))
                with mock.patch.object(BinanceExecutor, "_position_amount", return_value=None):
                    self.assertFalse(manual_order.execute_buy("BTCUSDT", 0.002, timeframe="1h"))
            entry.assert_not_called()


class StaleSignalEntryTest(unittest.TestCase):
    """A signal whose candle closed long ago must not be entered at today's price."""

    def _runner_with_breakdown(self, d):
        import pandas as pd
        r = make_runner(d)
        r.trading_permitted = True
        ts = pd.date_range("2026-01-01", periods=80, freq="4h", tz="UTC")
        df = pd.DataFrame({"timestamp": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0})
        df.loc[df.index[-1], ["low", "close"]] = [80.0, 82.0]  # SHORT breakdown -> PASS
        r.candle_cache["BTCUSDT_4h"] = df
        return r, ts[-1] + pd.Timedelta("4h")

    def test_late_signal_is_skipped(self):
        import pandas as pd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r, close = self._runner_with_breakdown(d)
            r.now_fn = lambda: close + pd.Timedelta("3h")  # e.g. restarted mid-way through the next candle
            with mock.patch.object(r.executor, "atomic_market_entry_with_stop") as entry:
                r.scan_for_breakouts()
            entry.assert_not_called()
            self.assertEqual(r.active_trades, {})
            self.assertIn("ENTRY_SKIPPED_STALE_SIGNAL", (Path(d) / "infrastructure_incidents.jsonl").read_text())
            # The signal is consumed: a later scan must not enter it either.
            with mock.patch.object(r.executor, "atomic_market_entry_with_stop") as entry:
                r.scan_for_breakouts()
            entry.assert_not_called()

    def test_fresh_signal_is_entered(self):
        import pandas as pd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r, close = self._runner_with_breakdown(d)
            r.now_fn = lambda: close + pd.Timedelta("2min")
            r.scan_for_breakouts()
            self.assertEqual(list(r.active_trades), ["BTCUSDT_4h"])

    def test_lag_limits_per_interval(self):
        import pandas as pd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            bar = pd.Timestamp("2026-01-01 00:00:00")  # tz-naive, as produced by fetch_recent_klines
            r.now_fn = lambda: pd.Timestamp("2026-01-01 00:15:00", tz="UTC") + pd.Timedelta("220s")
            self.assertIsNone(r.signal_lag_block_reason(str(bar), "15m"))       # 15m: max(180s, 25% = 225s)
            r.now_fn = lambda: pd.Timestamp("2026-01-01 00:15:00", tz="UTC") + pd.Timedelta("230s")
            self.assertIsNotNone(r.signal_lag_block_reason(str(bar), "15m"))
            r.now_fn = lambda: pd.Timestamp("2026-01-01 04:00:00", tz="UTC") + pd.Timedelta("59min")
            self.assertIsNone(r.signal_lag_block_reason(str(bar), "4h"))        # 25% of 4h = 1h
            r.now_fn = lambda: pd.Timestamp("2026-01-01 04:00:00", tz="UTC") + pd.Timedelta("61min")
            self.assertIsNotNone(r.signal_lag_block_reason(str(bar), "4h"))


class KlinesRetryTest(unittest.TestCase):
    def _resp(self, payload):
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
        return resp

    def _kline(self, i):
        return [1767225600000 + i * 14400000, "1", "2", "0.5", "1.5", "10"]

    def test_transient_timeout_is_retried(self):
        import live_shadow_runner as lsr
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            ok = self._resp([self._kline(i) for i in range(5)])
            with mock.patch.object(lsr.requests, "get", side_effect=[TimeoutError("handshake"), ok]) as get, \
                    mock.patch.object(lsr.time, "sleep") as sleep:
                df = r.fetch_recent_klines("BTCUSDT", "4h", limit=5)
            self.assertEqual(get.call_count, 2)
            sleep.assert_called_once()
            self.assertEqual(len(df), 4)  # last (unclosed) candle dropped

    def test_gives_up_after_attempts(self):
        import live_shadow_runner as lsr
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            with mock.patch.object(lsr.requests, "get", side_effect=TimeoutError("down")) as get, \
                    mock.patch.object(lsr.time, "sleep"):
                df = r.fetch_recent_klines("BTCUSDT", "4h")
            self.assertEqual(get.call_count, r.KLINES_FETCH_ATTEMPTS)
            self.assertTrue(df.empty)

    def test_unexpected_payload_returns_empty(self):
        import live_shadow_runner as lsr
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            with mock.patch.object(lsr.requests, "get", return_value=self._resp({"code": -1121})):
                self.assertTrue(r.fetch_recent_klines("BTCUSDT", "4h").empty)


class SoakIsolationTest(unittest.TestCase):
    def test_telegram_alerts_can_be_disabled(self):
        import live_shadow_runner as lsr
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = lsr.LiveShadowRunner(log_dir=Path(d), intervals=["4h"])
            with mock.patch.dict(os.environ, {"TELEGRAM_ALERTS": "off", "TELEGRAM_BOT_TOKEN": "t",
                                              "TELEGRAM_CHAT_ID": "c"}), \
                    mock.patch.object(lsr.requests, "post") as post:
                self.assertFalse(r.send_telegram_alert("x"))
            post.assert_not_called()

    def test_daemon_honours_log_dir(self):
        import live_shadow_runner as lsr
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, dict(ENV, LIVE_RUNNER_LOG_DIR=d)), \
                mock.patch.object(lsr, "LiveShadowRunner", side_effect=RuntimeError("stop")) as ctor:
            with self.assertRaises(RuntimeError):
                lsr.run_live_daemon(1)
            self.assertEqual(ctor.call_args.kwargs["log_dir"], Path(d))


class QuantityRoundingTest(unittest.TestCase):
    """floor(0.58 / 0.01) == 57 in floating point; quantities used to lose a whole lot step."""

    def _ex(self):
        ex = BinanceExecutor(api_key="", api_secret="", mode="DRY_RUN", market_type="FUTURES")
        ex.symbol_filters["BNBUSDT"] = {"step_size": 0.01, "min_qty": 0.01, "tick_size": 0.01}
        ex.symbol_filters["BTCUSDT"] = {"step_size": 0.001, "min_qty": 0.001, "tick_size": 0.1}
        return ex

    def test_exact_multiples_are_kept(self):
        ex = self._ex()
        for q in (0.58, 0.57, 0.29, 1.15, 2.01, 3.7):
            self.assertEqual(ex.format_quantity("BNBUSDT", q), q)
        self.assertEqual(ex.format_quantity("BTCUSDT", 0.007), 0.007)
        self.assertEqual(ex.format_price("BNBUSDT", 425.98), 425.98)
        self.assertEqual(ex.format_price("BTCUSDT", 45322.9), 45322.9)

    def test_still_floors_partial_steps(self):
        ex = self._ex()
        self.assertEqual(ex.format_quantity("BNBUSDT", 0.589), 0.58)
        self.assertEqual(ex.format_quantity("BNBUSDT", 0.0099), 0.0)

    def test_dry_run_entry_then_close_leaves_no_dust(self):
        ex = self._ex()
        ex.place_market_short("BNBUSDT", 0.58)
        self.assertEqual(ex._position_amount("BNBUSDT"), -0.58)
        ex.close_position_market("BNBUSDT", "SHORT", 0.58)
        self.assertEqual(ex._position_amount("BNBUSDT"), 0.0)


class SubStepRemainderExitTest(unittest.TestCase):
    def test_substep_remainder_is_treated_as_flat(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            r.executor.symbol_filters["BNBUSDT"] = {"step_size": 0.01, "min_qty": 0.01, "tick_size": 0.01}
            trade = {"asset": "BNBUSDT", "side": "SHORT", "size": 0.57, "sl_order_id": "SL9", "ai_decision": "PASS"}
            with mock.patch.object(r.executor, "_position_amount", return_value=-0.004), \
                    mock.patch.object(r.executor, "close_position_market") as close, \
                    mock.patch.object(r.executor, "cancel_order") as cancel:
                closed, _ = r._close_position_on_exchange("BNBUSDT", trade, "SHORT", 0.57, "STOP_LOSS")
            self.assertTrue(closed)
            close.assert_not_called()
            cancel.assert_called_once_with("BNBUSDT", "SL9")
            self.assertIn("EXIT_SUBSTEP_REMAINDER", (Path(d) / "infrastructure_incidents.jsonl").read_text())


class HeartbeatTest(unittest.TestCase):
    def test_heartbeat_reports_mode_and_live_trades(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, ENV):
            r = make_runner(d)
            r.trading_permitted = True
            r.active_trades = {"A": long_trade("PASS"), "B": long_trade("VETO")}
            r.write_heartbeat()
            hb = json.loads((Path(d) / "live_runner_heartbeat.json").read_text())
            self.assertEqual(hb["mode"], "DRY_RUN")
            self.assertEqual((hb["active_trades"], hb["live_trades"]), (2, 1))
            self.assertTrue(hb["trading_permitted"])
            self.assertFalse(hb["kill_switch_tripped"])
            r.write_heartbeat(status="LOOP_ERROR", error="boom")
            hb = json.loads((Path(d) / "live_runner_heartbeat.json").read_text())
            self.assertEqual((hb["status"], hb["last_error"]), ("LOOP_ERROR", "boom"))

    def test_watchdog_watches_soak_heartbeat(self):
        import process_watchdog
        soak = [w for w in process_watchdog.WATCHES if "DRY_RUN" in w["name"]]
        self.assertEqual(len(soak), 1)
        self.assertEqual(soak[0]["heartbeat"].name, "live_runner_heartbeat.json")


class StopVerificationReadFailureTest(unittest.TestCase):
    """A failed read after placing a stop must not be treated as 'stop absent'."""

    def _ex(self):
        ex = BinanceExecutor(mode="DRY_RUN")
        ex.mode, ex.market_type = "TESTNET", "FUTURES"
        ex.base_url, ex.api_secret = "https://testnet.example", "s"
        ex.session = mock.Mock()
        # The standard order endpoint does not know algo ids: HTTP 400.
        ex.session.get.return_value = mock.Mock(status_code=400, json=lambda: {"code": -2013})
        return ex

    def test_transient_listing_error_is_retried(self):
        ex = self._ex()
        listing = [ConnectionError("timeout"), [{"orderId": "77", "status": "NEW"}]]
        with mock.patch.object(ex, "_get_open_algo_orders", side_effect=listing), \
                mock.patch("binance_executor.time.sleep"):
            self.assertTrue(ex.verify_order_status("BTCUSDT", "77"))

    def test_unreadable_exchange_falls_back_to_placement_result(self):
        ex = self._ex()
        with mock.patch.object(ex, "_get_open_algo_orders", side_effect=ConnectionError("down")), \
                mock.patch("binance_executor.time.sleep"):
            self.assertTrue(ex.verify_order_status("BTCUSDT", "77", placed_ok=True))
            self.assertFalse(ex.verify_order_status("BTCUSDT", "77", placed_ok=False))

    def test_readable_but_missing_stop_is_not_live(self):
        ex = self._ex()
        with mock.patch.object(ex, "_get_open_algo_orders", return_value=[{"orderId": "1", "status": "NEW"}]):
            self.assertFalse(ex.verify_order_status("BTCUSDT", "77", placed_ok=True))

    def test_entry_not_panic_closed_when_verification_read_fails(self):
        ex = self._ex()
        ex.symbol_filters["BTCUSDT"] = {"step_size": 0.001, "min_qty": 0.001, "min_notional": 100.0, "tick_size": 0.1}
        ex.get_position_mode = mock.Mock(return_value="ONE_WAY")
        ex._position_amount = mock.Mock(return_value=0.0)
        ex.place_market_buy = mock.Mock(return_value={"status": "FILLED", "orderId": "1", "executedQty": "0.002"})
        ex.place_native_stop_loss = mock.Mock(return_value={"status": "NEW", "orderId": "77"})
        ex.close_position_market = mock.Mock()
        with mock.patch.object(ex, "_get_open_algo_orders", side_effect=ConnectionError("down")), \
                mock.patch("binance_executor.time.sleep"):
            res = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.002, 95000.0)
        self.assertTrue(res["success"], res)
        ex.close_position_market.assert_not_called()


class OrphanStopDirectionTest(unittest.TestCase):
    def test_opposite_side_leftover_stop_is_not_adopted(self):
        with tempfile.TemporaryDirectory() as d:
            ex = mock.Mock()
            ex.get_exchange_positions.return_value = {
                "BTCUSDT": {"symbol": "BTCUSDT", "side": "LONG", "amount": 0.02, "entry_price": 100.0}}
            # Leftover BUY stop from an earlier SHORT: it cannot protect a LONG.
            ex.get_open_orders.return_value = [{"symbol": "BTCUSDT", "orderId": "OLD", "type": "STOP_MARKET",
                                                "side": "BUY", "status": "NEW", "stopPrice": "110.0"}]
            ex.get_position_mode.return_value = "ONE_WAY"
            ex.place_native_stop_loss.return_value = {"status": "NEW", "orderId": "NEWSL"}
            ex.verify_order_status.return_value = True
            state = Path(d) / "state.json"
            state.write_text(json.dumps({"processed_signals": [], "active_trades": {}}))
            ReconciliationEngine(executor=ex, state_file=state).reconcile()
            ex.place_native_stop_loss.assert_called_once()
            self.assertEqual(ex.place_native_stop_loss.call_args.kwargs["side"], "LONG")
            adopted = next(iter(json.loads(state.read_text())["active_trades"].values()))
            self.assertEqual(adopted["sl_order_id"], "NEWSL")


if __name__ == "__main__":
    unittest.main()
