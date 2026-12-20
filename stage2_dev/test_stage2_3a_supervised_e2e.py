"""
Tests for Stage 2.3A — Supervised E2E Lifecycle & Protection Gates
==================================================================
Strictly isolated in stage2_dev/; never touches Stage 1 or live trading.
"""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.stage2_supervised_e2e import Stage2SupervisedE2E


def _make_breakdown_df(base_low: float = 100.0, close_last: float = 95.0, n: int = 60) -> pd.DataFrame:
    rows = []
    for i in range(n):
        c = base_low + 5.0 if i < n - 1 else close_last
        l = base_low if i < n - 1 else close_last - 1.0
        rows.append({
            "timestamp": f"2026-12-06 {i % 24:02d}:00:00",
            "open": c + 1.0,
            "high": c + 2.0,
            "low": l,
            "close": c,
            "volume": 1000.0,
        })
    return pd.DataFrame(rows)


class TestStage23ASupervisedE2E(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_3a_"))
        self.ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES", default_dry_run_equity=1000.0)
        self.runner = Stage2SupervisedE2E(executor=self.ex, logs_dir=self.tmp_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_scan_proposes_without_sending_orders_and_approve_executes(self):
        """2.3A: --scan must emit PENDING_APPROVAL proposals with 0 orders; --approve executes & protects."""
        candles = {
            "BTCUSDT": _make_breakdown_df(50000.0, 49000.0),
            "ETHUSDT": _make_breakdown_df(1500.0, 1450.0),
            "SOLUSDT": _make_breakdown_df(70.0, 65.0),
            "BNBUSDT": _make_breakdown_df(500.0, 520.0),  # no breakdown
        }
        scan_res = self.runner.scan_and_propose(candles)
        self.assertEqual(scan_res["status"], "OK")
        # Max 2 concurrent positions -> only BTC and ETH proposed (priority order), SOL rejected!
        self.assertEqual(len(scan_res["new_proposals"]), 2)
        self.assertEqual([p["symbol"] for p in scan_res["new_proposals"]], ["BTCUSDT", "ETHUSDT"])
        # Zero orders sent on exchange during --scan!
        self.assertEqual(len(self.ex.mock_positions), 0)
        self.assertEqual(len(self.ex.mock_open_orders), 0)

        # Now approve BTCUSDT proposal
        pid_btc = scan_res["new_proposals"][0]["proposal_id"]
        exec_res = self.runner.approve_and_execute(pid_btc)
        self.assertTrue(exec_res["success"])
        self.assertIn("BTCUSDT", self.ex.mock_positions)
        self.assertTrue(self.ex.verify_order_status("BTCUSDT", exec_res["sl_order_id"]))

        # Double-approval must be rejected
        dup_res = self.runner.approve_and_execute(pid_btc)
        self.assertFalse(dup_res["success"])

    def test_protection_gate_blocks_new_entry_when_prior_position_unprotected(self):
        """Mandatory Rule: Never allow opening a new position if any existing position lacks a verified SL."""
        self.ex.mock_positions["BTCUSDT"] = {
            "symbol": "BTCUSDT", "side": "SHORT", "amount": -0.01, "entry_price": 50000.0
        }
        # Note: mock_open_orders is EMPTY (no protective SL!)
        candles = {"ETHUSDT": _make_breakdown_df(1500.0, 1450.0)}
        with patch.object(self.runner.reconciler, "reconcile") as mock_rec:
            mock_rec.return_value.trading_permitted = True
            scan_res = self.runner.scan_and_propose(candles)
        self.assertEqual(scan_res["status"], "BLOCKED")
        self.assertEqual(scan_res["reason"], "UNPROTECTED_POSITION_DETECTED")
        self.assertIn("BTCUSDT:SHORT", scan_res["unprotected"])

    def test_exit_proposal_and_supervised_close(self):
        """Donchian 20 exit emits CLOSE_POSITION proposal; approval closes via safe_close_position."""
        candles_in = {"BTCUSDT": _make_breakdown_df(50000.0, 49000.0)}
        scan_in = self.runner.scan_and_propose(candles_in)
        pid_in = scan_in["new_proposals"][0]["proposal_id"]
        self.assertTrue(self.runner.approve_and_execute(pid_in)["success"])

        # Now price closes above 20-bar high -> exit signal
        df_out = _make_breakdown_df(50000.0, 55000.0)
        scan_out = self.runner.scan_and_propose({"BTCUSDT": df_out})
        close_props = [p for p in scan_out["new_proposals"] if p["action"] == "CLOSE_POSITION"]
        self.assertEqual(len(close_props), 1)
        res_cls = self.runner.approve_and_execute(close_props[0]["proposal_id"])
        self.assertTrue(res_cls["success"])
        self.assertEqual(self.ex.mock_positions["BTCUSDT"]["amount"], 0.0)
        self.assertEqual(len(self.ex.mock_open_orders), 0)


if __name__ == "__main__":
    unittest.main()
