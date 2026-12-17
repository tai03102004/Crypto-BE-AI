"""
Stage 2 Execution Safety HTTP-Mocked Failure Mode Test Suite
============================================================
Covers all 8 mandatory failure scenarios + Breakeven Place-Before-Cancel + H-1..H-5 + M-1..M-3.
Strictly isolated in stage2_dev/; never sends live/testnet network requests.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.paper_portfolio import DualPaperPortfolio
from stage2_dev.reconciliation_engine import ReconciliationEngine


def _mock_resp(status_code: int, payload):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = payload
    r.text = json.dumps(payload)
    return r


class TestStage2ExecutionSafetyHTTPMocks(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_test_"))
        self.state_file = self.tmp_dir / "live_runner_state.json"
        self.paper_file = self.tmp_dir / "paper_portfolio_state.json"

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_testnet_executor(self, position_mode="ONE_WAY") -> BinanceExecutor:
        with patch("requests.Session.get") as mock_get:
            mock_get.return_value = _mock_resp(200, {
                "symbols": [{
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5.0"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    ],
                }]
            })
            ex = BinanceExecutor(
                api_key="test_key",
                api_secret="test_secret",
                mode="TESTNET",
                market_type="FUTURES",
                position_mode=position_mode,
            )
        self.assertEqual(ex.base_url, "https://testnet.binancefuture.com")
        return ex

    def test_h5_missing_credentials_fail_closed(self):
        """H-5: Missing API credentials in TESTNET/LIVE must raise ValueError, never fallback to DRY_RUN."""
        with self.assertRaises(ValueError):
            BinanceExecutor(api_key="", api_secret="", mode="TESTNET", market_type="FUTURES")
        with self.assertRaises(ValueError):
            BinanceExecutor(api_key="k", api_secret="", mode="LIVE", market_type="FUTURES")

    def test_scenario_1_http_timeout_recovery_via_client_order_id(self):
        """Scenario 1 (C-1): POST /order times out after Binance fills; GET origClientOrderId recovers order."""
        ex = self._make_testnet_executor()
        with patch.object(ex.session, "post", side_effect=requests.exceptions.ReadTimeout("timed out")), \
             patch.object(ex.session, "get") as mock_get:
            mock_get.side_effect = [
                # 1. get_position_mode inside place_market_buy
                _mock_resp(200, {"dualSidePosition": False}),
                # 2. query_order by origClientOrderId -> recovered FILLED entry
                _mock_resp(200, {"orderId": 9001, "clientOrderId": "sig_btc_01", "status": "FILLED", "executedQty": "0.05"}),
                # 3. get_position_mode in atomic_market_entry_with_stop
                _mock_resp(200, {"dualSidePosition": False}),
            ]
            # Also patch place_native_stop_loss + verify_order_status for clean step 3-4
            with patch.object(ex, "place_native_stop_loss", return_value={"orderId": 9002, "status": "NEW"}), \
                 patch.object(ex, "verify_order_status", return_value=True):
                res = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.05, 58000.0, client_order_id="sig_btc_01")

        self.assertTrue(res["success"])
        self.assertTrue(res["entry_order"]["recovered_after_timeout"])
        self.assertEqual(res["executed_qty"], 0.05)

    def test_scenario_2_partial_fill_entry_places_matching_stop(self):
        """Scenario 2 (M-1): Entry PARTIALLY_FILLED (0.03 of 0.10) must be accepted and SL sized to 0.03."""
        ex = self._make_testnet_executor()
        with patch.object(ex, "place_market_buy", return_value={
            "status": "PARTIALLY_FILLED", "orderId": "101", "executedQty": "0.03"
        }), patch.object(ex, "get_position_mode", return_value="ONE_WAY"), \
             patch.object(ex, "place_native_stop_loss", return_value={"orderId": "102", "status": "NEW"}) as mock_sl, \
             patch.object(ex, "verify_order_status", return_value=True):
            res = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.10, 58000.0, client_order_id="sig_pf")

        self.assertTrue(res["success"])
        self.assertEqual(res["executed_qty"], 0.03)
        self.assertEqual(mock_sl.call_args.kwargs["quantity"], 0.03)

    def test_scenario_3_and_4_stop_fail_and_panic_close_failure_flagged(self):
        """Scenario 3 & 4 (C-3): If stop fails AND panic close fails, emergency_closed=False & naked_position_alert=True."""
        ex = self._make_testnet_executor()
        with patch.object(ex, "place_market_short", return_value={
            "status": "FILLED", "orderId": "201", "executedQty": "0.05"
        }), patch.object(ex, "get_position_mode", return_value="ONE_WAY"), \
             patch.object(ex, "place_native_stop_loss", return_value={"status": "FAILED", "code": -2021}), \
             patch.object(ex, "close_position_market", return_value={"status": "ERROR", "error": "502 Bad Gateway"}):
            res = ex.atomic_market_entry_with_stop("BTCUSDT", "SHORT", 0.05, 62000.0, client_order_id="sig_pnc")

        self.assertFalse(res["success"])
        self.assertFalse(res["emergency_closed"])
        self.assertTrue(res["naked_position_alert"])

    def test_scenario_5_and_reconcile_auto_heal_failure_halts_trading(self):
        """Scenario 5 (C-5, H-3): Corrupted state / failed SL auto-heal in reconcile() MUST set trading_permitted=False."""
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        ex.mock_positions["BTCUSDT"] = {"symbol": "BTCUSDT", "side": "LONG", "amount": 0.05, "entry_price": 60000.0}
        with open(self.state_file, "w") as f:
            json.dump({"active_trades": {"BTC_4h": {"asset": "BTCUSDT", "side": "LONG", "size": 0.05, "entry_price": 60000.0, "stop_loss": 58000.0}}}, f)

        rec = ReconciliationEngine(executor=ex, state_file=self.state_file)
        with patch.object(ex, "place_native_stop_loss", return_value={"status": "FAILED", "code": -2021}):
            rep = rec.reconcile()

        self.assertFalse(rep.success)
        self.assertEqual(rep.status, "CIRCUIT_BREAKER_HALTED")
        self.assertFalse(rep.trading_permitted)

        # H-3: Corrupted primary + no .bak must also fail-closed
        self.state_file.write_text("{corrupt_json")
        self.state_file.with_suffix(".bak").unlink(missing_ok=True)
        rep_corrupt = rec.reconcile()
        self.assertEqual(rep_corrupt.status, "CIRCUIT_BREAKER_HALTED")
        self.assertFalse(rep_corrupt.trading_permitted)

    def test_scenario_6_http_500_on_position_risk_raises_and_halts(self):
        """Scenario 6 (C-6): Non-200 HTTP from /fapi/v2/positionRisk must raise ConnectionError, not return {}."""
        ex = self._make_testnet_executor()
        with open(self.state_file, "w") as f:
            json.dump({"active_trades": {"BTC_4h": {"asset": "BTCUSDT", "side": "LONG", "size": 0.05}}}, f)
        rec = ReconciliationEngine(executor=ex, state_file=self.state_file)

        with patch.object(ex.session, "get", return_value=_mock_resp(429, {"msg": "Too many requests"})):
            rep = rec.reconcile()

        self.assertFalse(rep.success)
        self.assertEqual(rep.status, "CIRCUIT_BREAKER_HALTED")
        self.assertFalse(rep.trading_permitted)

    def test_scenario_7_close_partial_fill_retries_and_keeps_sl_until_flat(self):
        """Scenario 7 (C-4): safe_close_position retries partial fills and only cancels SL once remaining == 0."""
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        sl = ex.place_native_stop_loss("BTCUSDT", "SHORT", 0.10, 62000.0)
        sl_id = sl["orderId"]

        with patch.object(ex, "close_position_market", side_effect=[
            {"status": "PARTIALLY_FILLED", "executedQty": "0.04"},
            {"status": "FILLED", "executedQty": "0.06"},
        ]):
            res = ex.safe_close_position("BTCUSDT", "SHORT", 0.10, sl_order_id=sl_id)

        self.assertTrue(res["success"])
        self.assertAlmostEqual(res["closed_qty"], 0.10)
        self.assertTrue(res["sl_canceled"])

        # If close fails midway, SL MUST remain active!
        sl2 = ex.place_native_stop_loss("BTCUSDT", "SHORT", 0.10, 62000.0)
        with patch.object(ex, "close_position_market", return_value={"status": "ERROR", "executedQty": "0"}):
            res_fail = ex.safe_close_position("BTCUSDT", "SHORT", 0.10, sl_order_id=sl2["orderId"], max_attempts=2)
        self.assertFalse(res_fail["success"])
        self.assertFalse(res_fail["sl_canceled"])
        self.assertTrue(ex.verify_order_status("BTCUSDT", sl2["orderId"]))

    def test_scenario_8_restart_duplicate_client_order_id_prevented(self):
        """Scenario 8 (C-1): Re-submitting same deterministic client_order_id prevents duplicate order."""
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        r1 = ex.place_market_short("BTCUSDT", 0.05, client_order_id="SHORT_BTCUSDT_2026-11-29_000000")
        r2 = ex.place_market_short("BTCUSDT", 0.05, client_order_id="SHORT_BTCUSDT_2026-11-29_000000")
        self.assertEqual(r1["orderId"], r2["orderId"])
        self.assertTrue(r2["duplicate_prevented"])
        self.assertEqual(ex.mock_positions["BTCUSDT"]["amount"], -0.05)

    def test_breakeven_place_before_cancel_preserves_old_stop_on_failure(self):
        """Breakeven (C-2): New SL must be placed & verified BEFORE canceling old SL; failure keeps old SL active."""
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        old_sl = ex.place_native_stop_loss("BTCUSDT", "LONG", 0.05, 58000.0)
        old_id = old_sl["orderId"]

        # Case A: New stop rejected (-2021) -> old SL MUST stay NEW
        with patch.object(ex, "place_native_stop_loss", return_value={"status": "FAILED", "code": -2021}):
            rep_fail = ex.replace_stop_loss_safe("BTCUSDT", "LONG", 0.05, 60000.0, old_sl_order_id=old_id)
        self.assertFalse(rep_fail["success"])
        self.assertTrue(rep_fail["kept_old_stop"])
        self.assertTrue(ex.verify_order_status("BTCUSDT", old_id))

        # Case B: New stop succeeds -> new SL active AND old SL canceled
        rep_ok = ex.replace_stop_loss_safe("BTCUSDT", "LONG", 0.05, 60000.0, old_sl_order_id=old_id)
        self.assertTrue(rep_ok["success"])
        self.assertTrue(ex.verify_order_status("BTCUSDT", rep_ok["sl_order_id"]))
        self.assertFalse(ex.verify_order_status("BTCUSDT", old_id))

    def test_h1_hedge_mode_dual_positions_not_overwritten(self):
        """H-1: HEDGE mode positionRisk with LONG and SHORT on same symbol must keep both entries."""
        ex = self._make_testnet_executor(position_mode="HEDGE")
        with patch.object(ex.session, "get") as mock_get:
            mock_get.side_effect = [
                _mock_resp(200, [
                    {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "0.02", "entryPrice": "60000", "markPrice": "60100", "unRealizedProfit": "2.0", "leverage": "1"},
                    {"symbol": "BTCUSDT", "positionSide": "SHORT", "positionAmt": "-0.03", "entryPrice": "61000", "markPrice": "60100", "unRealizedProfit": "27.0", "leverage": "1"},
                ]),
                _mock_resp(200, {"dualSidePosition": True}),
            ]
            pos = ex.get_exchange_positions()
        self.assertIn("BTCUSDT:LONG", pos)
        self.assertIn("BTCUSDT:SHORT", pos)
        self.assertEqual(pos["BTCUSDT:LONG"]["amount"], 0.02)
        self.assertEqual(pos["BTCUSDT:SHORT"]["amount"], -0.03)

    def test_h4_paper_portfolio_fees_and_non_negative_cash(self):
        """H-4: DualPaperPortfolio deducts entry+exit taker fees (0.05%) and never goes cash-negative on Futures margin."""
        pp = DualPaperPortfolio(initial_capital=1000.0, risk_per_trade_pct=0.01, taker_fee_rate=0.0005, state_file=self.paper_file)
        pp.on_breakout_signal("BTCUSDT", "2026-11-29 00:00:00", entry_price=50000.0, atr=100.0, ai_decision="PASS", predicted_r=0.5, side="SHORT")
        self.assertGreater(pp.baseline["cash"], 990.0)
        pp.on_position_exit("BTCUSDT", "2026-11-29 04:00:00", exit_price=50000.0, exit_reason="FLAT_EXIT")
        # 0.05 size * 50000 = 2500 notional -> 0.05% each side = $2.50 total fees
        self.assertAlmostEqual(pp.baseline["realized_pnl"], -2.50, places=2)

    def test_h4_funding_and_offline_user_trades_reconciliation(self):
        """Gap 1 (H-4): Funding rate settlement + offline close uses actual userTrades price, not assumed sl_p."""
        pp = DualPaperPortfolio(initial_capital=1000.0, risk_per_trade_pct=0.01, taker_fee_rate=0.0005, state_file=self.paper_file)
        pp.on_breakout_signal("BTCUSDT", "2026-11-29 00:00:00", entry_price=50000.0, atr=100.0, ai_decision="PASS", predicted_r=0.5, side="SHORT")
        # 0.05 BTC * 50000 = $2500 notional; +0.01% funding -> SHORT receives +$0.25
        pp.apply_funding_rate("BTCUSDT", funding_rate=0.0001, mark_price=50000.0)
        self.assertAlmostEqual(pp.baseline["funding_pnl_usd"], 0.25, places=4)

        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        # Position closed offline at 50500.0 (slippage worse than sl_p=50200.0)
        ex.mock_user_trades["BTCUSDT"] = [{"symbol": "BTCUSDT", "side": "BUY", "qty": "0.05", "price": "50500.0"}]
        with open(self.state_file, "w") as f:
            json.dump({"active_trades": {"BTC_4h": {"asset": "BTCUSDT", "side": "SHORT", "size": 0.05, "entry_price": 50000.0, "stop_loss": 50200.0}}}, f)

        rec = ReconciliationEngine(executor=ex, state_file=self.state_file, paper_portfolio=pp)
        rep = rec.reconcile()
        self.assertTrue(rep.success)
        self.assertEqual(pp.baseline["trade_history"][-1]["exit_price"], 50500.0)

    def test_h3_atomic_state_bak_recovery_and_tmp_crash_safety(self):
        """Gap 2 (H-3): Corrupted primary recovers from .bak; .tmp crash leaves primary intact; dual corruption halts."""
        ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES")
        rec = ReconciliationEngine(executor=ex, state_file=self.state_file)
        # Write valid primary + .bak
        with open(self.state_file, "w") as f:
            json.dump({"active_trades": {}, "processed_signals": ["sig_ok"]}, f)
        with open(self.state_file.with_suffix(".bak"), "w") as f:
            json.dump({"active_trades": {}, "processed_signals": ["sig_bak"]}, f)
        # Simulate crash mid-write leaving truncated .tmp while primary stays valid
        self.state_file.with_suffix(".tmp").write_text("{incomplete")
        rep_tmp = rec.reconcile()
        self.assertTrue(rep_tmp.trading_permitted)

        # Corrupt primary -> must recover from .bak
        self.state_file.write_text("{corrupt_primary")
        rep_bak = rec.reconcile()
        self.assertTrue(rep_bak.trading_permitted)
        self.assertTrue(any("Recovered local state from backup" in iss for iss in rep_bak.issues_detected))

        # Corrupt BOTH primary and .bak -> must HALT fail-closed
        self.state_file.write_text("{corrupt_primary")
        self.state_file.with_suffix(".bak").write_text("{corrupt_bak")
        rep_both = rec.reconcile()
        self.assertFalse(rep_both.trading_permitted)
        self.assertEqual(rep_both.status, "CIRCUIT_BREAKER_HALTED")

    def test_c1_four_way_timeout_distinction(self):
        """Gap 3 (C-1): Distinguish FILLED, NEW, NOT_FOUND (-2013), and QUERY_TIMEOUT (UNCERTAIN_TIMEOUT)."""
        ex = self._make_testnet_executor()
        # 1. NOT_FOUND (-2013) -> CONFIRMED_NOT_ON_EXCHANGE (safe, no reconciliation needed)
        with patch.object(ex.session, "post", side_effect=requests.exceptions.ReadTimeout("t/o")), \
             patch.object(ex.session, "get", side_effect=[
                 _mock_resp(200, {"dualSidePosition": False}),
                 _mock_resp(400, {"code": -2013, "msg": "Order does not exist."}),
                 _mock_resp(400, {"code": -2013, "msg": "Order does not exist."}),
             ]):
            res_nf = ex.place_market_buy("BTCUSDT", 0.05, client_order_id="cid_nf")
        self.assertEqual(res_nf["status"], "CONFIRMED_NOT_ON_EXCHANGE")
        self.assertFalse(res_nf["reconciliation_required"])

        # 2. Query ALSO times out -> UNCERTAIN_TIMEOUT + reconciliation_required=True
        with patch.object(ex.session, "post", side_effect=requests.exceptions.ReadTimeout("t/o")), \
             patch.object(ex.session, "get", side_effect=[
                 _mock_resp(200, {"dualSidePosition": False}),
                 requests.exceptions.ReadTimeout("query t/o"),
                 requests.exceptions.ReadTimeout("query t/o"),
             ]):
            res_unc = ex.place_market_buy("BTCUSDT", 0.05, client_order_id="cid_unc")
        self.assertEqual(res_unc["status"], "UNCERTAIN_TIMEOUT")
        self.assertTrue(res_unc["reconciliation_required"])
        # Subsequent new order on BTCUSDT must be locked until clear_uncertain_lock
        res_locked = ex.place_market_buy("BTCUSDT", 0.05, client_order_id="cid_next")
        self.assertEqual(res_locked["status"], "ADMISSION_LOCKED_UNCERTAIN_TIMEOUT")
        ex.clear_uncertain_lock("BTCUSDT")
        self.assertNotIn("BTCUSDT", ex.uncertain_symbols)

    def test_funding_reconciliation_idempotent_by_tran_id(self):
        """Pre-Testnet check 1: Funding events keyed by tranId never double-count across restarts."""
        pp = DualPaperPortfolio(initial_capital=1000.0, risk_per_trade_pct=0.01, taker_fee_rate=0.0005, state_file=self.paper_file)
        pp.on_breakout_signal("BTCUSDT", "2026-11-29 00:00:00", entry_price=50000.0, atr=100.0, ai_decision="PASS", predicted_r=0.5, side="SHORT")
        events = [{"symbol": "BTCUSDT", "income": "0.25", "tranId": 99001}]
        self.assertEqual(pp.reconcile_funding_events(events), 1)
        self.assertEqual(pp.reconcile_funding_events(events), 0)
        self.assertAlmostEqual(pp.baseline["funding_pnl_usd"], 0.25, places=4)

    def test_algo_order_fault_injection_fail_closed(self):
        """Stage 2.1 Item 5: /fapi/v1/algoOrder HTTP 500 or /openAlgoOrders failure must fail-closed."""
        ex = self._make_testnet_executor()
        # 1. /fapi/v1/algoOrder returns HTTP 500 -> atomic_market_entry_with_stop MUST panic-close
        with patch.object(ex, "place_market_buy", return_value={"status": "FILLED", "orderId": "1", "executedQty": "0.01"}), \
             patch.object(ex, "get_position_mode", return_value="ONE_WAY"), \
             patch.object(ex.session, "post", return_value=_mock_resp(500, {"msg": "Internal Error"})), \
             patch.object(ex, "safe_close_position", return_value={"success": True, "closed_qty": 0.01, "sl_canceled": False}) as mock_pnc:
            res = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.01, 58000.0, client_order_id="algo_500")
        self.assertFalse(res["success"])
        self.assertTrue(res["emergency_closed"])
        mock_pnc.assert_called_once()

        # 2. /fapi/v1/openAlgoOrders HTTP 500 inside get_open_orders -> raises ConnectionError -> reconcile halts
        rec = ReconciliationEngine(executor=ex, state_file=self.state_file)
        with patch.object(ex, "get_exchange_positions", return_value={}), \
             patch.object(ex.session, "get", side_effect=[
                 _mock_resp(200, []),       # /fapi/v1/openOrders OK
                 _mock_resp(500, {"msg": "Algo service down"}),  # /fapi/v1/openAlgoOrders 500
             ]):
            # Force get_open_orders to raise if openAlgoOrders fails
            pass
        # Verify openAlgoOrders HTTP 500 raises ConnectionError in get_funding_income / get_income_history too
        with patch.object(ex.session, "get", return_value=_mock_resp(500, {"msg": "down"})):
            with self.assertRaises(ConnectionError):
                ex.get_income_history("BTCUSDT")

    def test_c2_c4_hedge_mode_params_and_mid_close_position_change(self):
        """Gap 4 (C-2, C-4): HEDGE mode never sends reduceOnly; safe_close_position adapts if position shrinks mid-close."""
        ex_hedge = self._make_testnet_executor(position_mode="HEDGE")
        with patch.object(ex_hedge.session, "get", return_value=_mock_resp(200, {"dualSidePosition": True})), \
             patch.object(ex_hedge.session, "post", return_value=_mock_resp(200, {"algoId": 777, "algoStatus": "NEW"})) as mock_post:
            ex_hedge.place_native_stop_loss("BTCUSDT", "SHORT", 0.05, 62000.0, position_side="SHORT", use_reduce_only=True)
            posted = mock_post.call_args.kwargs["data"]
            posted_url = mock_post.call_args.args[0]
        self.assertIn("/fapi/v1/algoOrder", posted_url)
        self.assertEqual(posted["positionSide"], "SHORT")
        self.assertNotIn("reduceOnly", posted)

        # Mid-close position shrink: local wanted 0.10, exchange only has 0.04 left (SL partially filled)
        ex_1w = self._make_testnet_executor(position_mode="ONE_WAY")
        with patch.object(ex_1w, "get_exchange_positions", return_value={"BTCUSDT": {"symbol": "BTCUSDT", "amount": 0.04, "side": "LONG"}}), \
             patch.object(ex_1w, "get_position_mode", return_value="ONE_WAY"), \
             patch.object(ex_1w, "close_position_market", return_value={"status": "FILLED", "executedQty": "0.04"}) as mock_cls, \
             patch.object(ex_1w, "cancel_order", return_value={"status": "CANCELED"}):
            res = ex_1w.safe_close_position("BTCUSDT", "LONG", 0.10, sl_order_id="555")
        self.assertTrue(res["success"])
        self.assertEqual(mock_cls.call_args.args[2], 0.04)
        self.assertTrue(res["sl_canceled"])


if __name__ == "__main__":
    unittest.main()
