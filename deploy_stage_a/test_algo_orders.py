"""
Futures stops must go through the Binance Algo Order API: /fapi/v1/order rejects
STOP_MARKET with -4120 (verified on futures testnet 2026-12-15 via /fapi/v1/order/test).
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor  # noqa: E402


def resp(status, payload):
    return mock.Mock(status_code=status, json=lambda: payload, text=str(payload))


def live_executor():
    ex = BinanceExecutor(mode="DRY_RUN")
    ex.mode, ex.market_type = "TESTNET", "FUTURES"
    ex.base_url = "https://testnet.example"
    ex.api_secret = "s"
    ex.symbol_filters["BTCUSDT"] = {"step_size": 0.001, "min_qty": 0.001, "min_notional": 100.0, "tick_size": 0.1}
    ex.session = mock.Mock()
    ex.get_position_mode = mock.Mock(return_value="ONE_WAY")
    return ex


class AlgoStopTest(unittest.TestCase):
    def test_stop_goes_to_algo_endpoint_and_is_normalised(self):
        ex = live_executor()
        ex.session.post.return_value = resp(200, {"algoId": 777, "algoStatus": "NEW", "triggerPrice": "95000.0",
                                                   "orderType": "STOP_MARKET", "symbol": "BTCUSDT"})
        res = ex.place_native_stop_loss("BTCUSDT", "LONG", 0.002, 95000.04)
        url = ex.session.post.call_args[0][0]
        sent = ex.session.post.call_args[1]["data"]
        self.assertTrue(url.endswith("/fapi/v1/algoOrder"))
        self.assertEqual(sent["algoType"], "CONDITIONAL")
        self.assertEqual(sent["side"], "SELL")
        self.assertEqual(sent["triggerPrice"], 95000.0)
        self.assertEqual(sent["closePosition"], "true")
        self.assertEqual((res["orderId"], res["status"], res["stopPrice"]), ("777", "NEW", "95000.0"))

    def test_hedge_mode_sends_position_side_and_quantity(self):
        ex = live_executor()
        ex.get_position_mode.return_value = "HEDGE"
        ex.session.post.return_value = resp(200, {"algoId": 1, "algoStatus": "NEW"})
        ex.place_native_stop_loss("BTCUSDT", "SHORT", 0.002, 105000.0)
        sent = ex.session.post.call_args[1]["data"]
        self.assertEqual((sent["side"], sent["positionSide"], sent["quantity"]), ("BUY", "SHORT", 0.002))
        self.assertNotIn("closePosition", sent)

    def test_rejected_stop_reports_failure(self):
        ex = live_executor()
        ex.session.post.return_value = resp(400, {"code": -2021, "msg": "Order would immediately trigger."})
        self.assertEqual(ex.place_native_stop_loss("BTCUSDT", "LONG", 0.002, 95000.0)["status"], "FAILED")

    def test_open_orders_include_algo_stops(self):
        ex = live_executor()
        ex.session.get.side_effect = [
            resp(200, []),
            resp(200, [{"algoId": 9, "algoStatus": "NEW", "orderType": "STOP_MARKET",
                        "triggerPrice": "95000", "symbol": "BTCUSDT"}]),
        ]
        orders = ex.get_open_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual((orders[0]["orderId"], orders[0]["type"], orders[0]["stopPrice"]), ("9", "STOP_MARKET", "95000"))

    def test_algo_query_error_fails_closed(self):
        ex = live_executor()
        ex.session.get.side_effect = [resp(200, []), resp(503, {"msg": "busy"})]
        with self.assertRaises(ConnectionError):
            ex.get_open_orders()

    def test_cancel_falls_back_to_algo_endpoint(self):
        ex = live_executor()
        ex.session.delete.side_effect = [resp(400, {"code": -2011, "msg": "Unknown order"}),
                                         resp(200, {"algoId": 9, "code": "200"})]
        res = ex.cancel_order("BTCUSDT", "9")
        self.assertTrue(ex.session.delete.call_args_list[1][0][0].endswith("/fapi/v1/algoOrder"))
        self.assertEqual(res["status"], "CANCELED")

    def test_cancel_failure_is_reported(self):
        ex = live_executor()
        ex.session.delete.side_effect = [resp(400, {"code": -2011}), resp(400, {"code": -2011})]
        self.assertEqual(ex.cancel_order("BTCUSDT", "9")["status"], "FAILED")

    def test_verify_finds_open_algo_stop(self):
        ex = live_executor()
        ex.session.get.side_effect = [resp(400, {"code": -2013, "msg": "Order does not exist."}),
                                      resp(200, [{"algoId": 9, "algoStatus": "NEW", "symbol": "BTCUSDT"}])]
        self.assertTrue(ex.verify_order_status("BTCUSDT", "9"))
        ex.session.get.side_effect = [resp(400, {"code": -2013}), resp(200, [])]
        self.assertFalse(ex.verify_order_status("BTCUSDT", "9"))


class MarketFillConfirmationTest(unittest.TestCase):
    """Futures MARKET orders answered with ACK report executedQty=0 although they filled
    (seen on testnet 2026-12-15). The entry must still get a stop, never a naked position."""

    def test_market_orders_request_result_response(self):
        ex = live_executor()
        ex.session.post.return_value = resp(200, {"status": "FILLED", "executedQty": "0.002", "orderId": 1})
        ex.place_market_buy("BTCUSDT", 0.002)
        self.assertEqual(ex.session.post.call_args[1]["data"]["newOrderRespType"], "RESULT")

    def test_ack_zero_fill_is_confirmed_by_order_query(self):
        ex = live_executor()
        ex._position_amount = mock.Mock(side_effect=[0.0, 0.002])
        ex.session.post.side_effect = [
            resp(200, {"status": "NEW", "executedQty": "0", "orderId": 1}),          # entry (ACK)
            resp(200, {"algoId": 5, "algoStatus": "NEW"}),                            # stop
        ]
        ex.session.get.side_effect = [
            resp(200, {"status": "FILLED", "executedQty": "0.002"}),                  # fill query
            resp(400, {"code": -2013}), resp(200, [{"algoId": 5, "algoStatus": "NEW"}]),  # verify stop
        ]
        with mock.patch("binance_executor.time.sleep"):
            res = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.002, 95000.0)
        self.assertTrue(res["success"], res)
        self.assertEqual(res["executed_qty"], 0.002)
        self.assertEqual(res["sl_order_id"], "5")

    def test_unknown_order_status_falls_back_to_position_delta(self):
        ex = live_executor()
        ex._position_amount = mock.Mock(return_value=-0.003)
        ex.session.get.return_value = resp(500, {"msg": "busy"})
        with mock.patch("binance_executor.time.sleep"):
            self.assertEqual(ex._confirm_fill_qty("BTCUSDT", "SHORT", 1, pre_amount=0.0), 0.003)
            self.assertEqual(ex._confirm_fill_qty("BTCUSDT", "LONG", 1, pre_amount=0.0), 0.0)
            # Pre-entry position unknown: protect the whole open position on our side.
            self.assertEqual(ex._confirm_fill_qty("BTCUSDT", "SHORT", 1, pre_amount=None), 0.003)

    def test_really_unfilled_order_reports_zero(self):
        ex = live_executor()
        ex._position_amount = mock.Mock(return_value=0.0)
        ex.session.get.return_value = resp(200, {"status": "EXPIRED", "executedQty": "0"})
        with mock.patch("binance_executor.time.sleep"):
            self.assertEqual(ex._confirm_fill_qty("BTCUSDT", "LONG", 1, pre_amount=0.0), 0.0)


if __name__ == "__main__":
    unittest.main()
