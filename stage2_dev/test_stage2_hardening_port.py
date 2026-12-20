"""
Tests for the fixes ported from deploy_stage_a to stage2_dev after Stage 2 (2026-12) plus the
hardening found during it:
  - lot-step rounding (750e7f9), stop verification retry / placement fallback and orphan stop
    filtering (f315cee);
  - exchange filters reloaded lazily, fail-closed outside DRY_RUN (Stage 2 restarted on
    2026-12-20 before DNS was up and silently used generic filters);
  - paginated /income for the ledger diff;
  - DEGRADED heartbeat while cycles fail.
Run: BINANCE_MODE=DRY_RUN .venv/bin/python -m unittest stage2_dev.test_stage2_hardening_port
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.reconciliation_engine import ReconciliationEngine
from stage2_dev import stage2_autonomous_e2e as auto

BTC = {"step_size": 0.001, "min_qty": 0.001, "min_notional": 100.0, "tick_size": 0.1}


def testnet_executor(load_ok=True):
    """TESTNET executor with no network: filter loading and the HTTP session are mocked."""
    def fake_load(self):
        if load_ok:
            self.symbol_filters["BTCUSDT"] = dict(BTC)
    with mock.patch.object(BinanceExecutor, "_load_exchange_filters", fake_load):
        ex = BinanceExecutor(api_key="k", api_secret="s", mode="TESTNET", market_type="FUTURES")
    ex.session = mock.Mock()
    return ex


class RoundingTest(unittest.TestCase):
    def test_float_division_does_not_drop_a_lot_step(self):
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        self.assertEqual(ex.format_quantity("ETHUSDT", 0.58), 0.58)   # 0.58 / 0.01 = 57.999...
        self.assertEqual(ex.format_price("ETHUSDT", 0.58), 0.58)


class FilterReloadTest(unittest.TestCase):
    def test_missing_filters_are_reloaded_on_first_use(self):
        ex = testnet_executor(load_ok=False)
        self.assertEqual(ex.symbol_filters, {})
        calls = []

        def later_ok(self_):
            calls.append(1)
            self_.symbol_filters["BTCUSDT"] = dict(BTC)
        with mock.patch.object(BinanceExecutor, "_load_exchange_filters", later_ok):
            self.assertEqual(ex.format_price("BTCUSDT", 95123.47), 95123.4)  # BTC tick 0.1
            self.assertEqual(ex.format_quantity("BTCUSDT", 0.01234), 0.012)  # BTC step 0.001
        self.assertEqual(len(calls), 1)

    def test_unavailable_filters_fail_closed_outside_dry_run(self):
        ex = testnet_executor(load_ok=False)
        with mock.patch.object(BinanceExecutor, "_load_exchange_filters", lambda self_: None):
            with self.assertRaises(RuntimeError):
                ex.format_price("BTCUSDT", 95123.47)
            with self.assertRaises(RuntimeError):
                ex.format_quantity("BTCUSDT", 0.01)

    def test_dry_run_keeps_its_defaults(self):
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        self.assertEqual(ex.format_price("BTCUSDT", 95123.47), 95123.4)


class StopVerificationTest(unittest.TestCase):
    def _ex(self):
        ex = testnet_executor()
        ex.session.get.return_value = mock.Mock(status_code=400, json=lambda: {"code": -2013})
        return ex

    def test_transient_listing_error_is_retried(self):
        ex = self._ex()
        listing = [ConnectionError("timeout"), [{"orderId": "77", "status": "NEW"}]]
        with mock.patch.object(ex, "get_open_orders", side_effect=listing), \
                mock.patch("stage2_dev.binance_executor.time.sleep"):
            self.assertTrue(ex.verify_order_status("BTCUSDT", "77"))

    def test_unreadable_exchange_falls_back_to_placement_result(self):
        ex = self._ex()
        with mock.patch.object(ex, "get_open_orders", side_effect=ConnectionError("down")), \
                mock.patch("stage2_dev.binance_executor.time.sleep"):
            self.assertTrue(ex.verify_order_status("BTCUSDT", "77", placed_ok=True))
            self.assertFalse(ex.verify_order_status("BTCUSDT", "77", placed_ok=False))

    def test_readable_but_missing_stop_is_not_live(self):
        ex = self._ex()
        with mock.patch.object(ex, "get_open_orders", return_value=[{"orderId": "1", "status": "NEW"}]):
            self.assertFalse(ex.verify_order_status("BTCUSDT", "77", placed_ok=True))

    def test_callers_pass_placement_result(self):
        src = Path(auto.__file__).with_name("binance_executor.py").read_text()
        self.assertEqual(src.count("verify_order_status(symbol, str(new_sl_id), placed_ok=True)"), 1)
        self.assertEqual(src.count("verify_order_status(symbol, str(sl_order_id), placed_ok=True)"), 1)


class OrphanStopTest(unittest.TestCase):
    def _reconcile(self, stops):
        with tempfile.TemporaryDirectory() as d:
            ex = mock.Mock()
            ex.mode = "TESTNET"
            ex.get_exchange_positions.return_value = {
                "BTCUSDT": {"symbol": "BTCUSDT", "side": "SHORT", "amount": 0.02, "entry_price": 100.0}}
            ex.get_open_orders.return_value = stops
            ex.get_position_mode.return_value = "ONE_WAY"
            ex.place_native_stop_loss.return_value = {"status": "NEW", "orderId": "NEWSL"}
            ex.verify_order_status.return_value = True
            state = Path(d) / "state.json"
            state.write_text(json.dumps({"processed_signals": [], "active_trades": {}}))
            ReconciliationEngine(executor=ex, state_file=state).reconcile()
            adopted = next(iter(json.loads(state.read_text())["active_trades"].values()))
            return ex, adopted

    def test_opposite_side_stop_not_adopted(self):
        ex, adopted = self._reconcile([{"symbol": "BTCUSDT", "orderId": "OLD", "type": "STOP_MARKET",
                                        "side": "SELL", "status": "NEW", "stopPrice": "90.0"}])
        ex.place_native_stop_loss.assert_called_once()
        self.assertEqual(adopted["sl_order_id"], "NEWSL")

    def test_inactive_closing_side_stop_not_adopted(self):
        ex, adopted = self._reconcile([{"symbol": "BTCUSDT", "orderId": "DEAD", "type": "STOP_MARKET",
                                        "side": "BUY", "status": "CANCELED", "stopPrice": "110.0"}])
        ex.place_native_stop_loss.assert_called_once()
        self.assertEqual(adopted["sl_order_id"], "NEWSL")

    def test_live_closing_side_stop_is_adopted(self):
        ex, adopted = self._reconcile([{"symbol": "BTCUSDT", "orderId": "LIVE", "type": "STOP_MARKET",
                                        "side": "BUY", "status": "NEW", "stopPrice": "110.0"}])
        ex.place_native_stop_loss.assert_not_called()
        self.assertEqual(adopted["sl_order_id"], "LIVE")


class IncomePaginationTest(unittest.TestCase):
    def _ex(self, pages):
        ex = mock.Mock()
        ex.base_url = "https://testnet.example"
        ex._sign_params.side_effect = lambda p: dict(p)
        ex.session.get.side_effect = [mock.Mock(json=mock.Mock(return_value=p)) for p in pages]
        return ex

    @staticmethod
    def rows(start, n, t0=1000):
        return [{"tranId": i, "incomeType": "REALIZED_PNL", "symbol": "BTCUSDT", "time": t0 + i, "income": "1"}
                for i in range(start, start + n)]

    def test_single_short_page(self):
        ex = self._ex([self.rows(0, 3)])
        self.assertEqual(len(auto.fetch_income_since(ex, 0, page_limit=5)), 3)

    def test_full_pages_are_followed_without_loss_or_duplicates(self):
        # Page 2 starts at the last time of page 1 (inclusive), so row 4 comes back twice.
        ex = self._ex([self.rows(0, 5), self.rows(4, 5), self.rows(8, 2)])
        rows = auto.fetch_income_since(ex, 0, page_limit=5)
        self.assertEqual([r["tranId"] for r in rows], list(range(10)))
        cursors = [c.kwargs["params"]["startTime"] for c in ex.session.get.call_args_list]
        self.assertEqual(cursors, [0, 1004, 1008])

    def test_error_payload_raises(self):
        ex = self._ex([{"code": -1021, "msg": "Timestamp outside recvWindow"}])
        with self.assertRaises(ConnectionError):
            auto.fetch_income_since(ex, 0)

    def test_runaway_pagination_raises(self):
        ex = self._ex([self.rows(i * 5, 5) for i in range(3)])
        with self.assertRaises(RuntimeError):
            auto.fetch_income_since(ex, 0, page_limit=5, max_pages=3)


class DegradedHeartbeatTest(unittest.TestCase):
    def test_cycle_error_keeps_heartbeat_fresh_and_marks_degraded(self):
        with tempfile.TemporaryDirectory() as d:
            hb = Path(d) / "hb.json"
            hb.write_text(json.dumps({"reconcile_status": "CLEAN_SYNCHRONIZED", "wallet_balance": 4838.9,
                                      "timestamp_utc": "old"}))
            auto.write_cycle_error_heartbeat(hb, 7, 3, TimeoutError("The read operation timed out"))
            data = json.loads(hb.read_text())
            self.assertEqual(data["cycle_status"], "DEGRADED")
            self.assertEqual(data["consecutive_cycle_errors"], 3)
            self.assertIn("TimeoutError", data["last_cycle_error"])
            self.assertNotEqual(data["timestamp_utc"], "old")
            self.assertEqual(data["wallet_balance"], 4838.9)  # last known values kept


if __name__ == "__main__":
    unittest.main()
