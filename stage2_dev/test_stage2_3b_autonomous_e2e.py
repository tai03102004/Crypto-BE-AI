"""
Tests for Stage 2.3B — Autonomous E2E Lifecycle & Safety Gates
==============================================================
"""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.stage2_autonomous_e2e import Stage2AutonomousE2E


def _make_df(base_low: float, close_last: float, ts_last: str) -> pd.DataFrame:
    rows = []
    for i in range(60):
        c = base_low + 5.0 if i < 59 else close_last
        l = base_low if i < 59 else close_last - 1.0
        ts = f"2026-12-06 {i % 24:02d}:00:00" if i < 59 else ts_last
        rows.append({"timestamp": ts, "open": c + 1.0, "high": c + 2.0, "low": l, "close": c, "volume": 1000.0})
    return pd.DataFrame(rows)


class TestStage23BAutonomousE2E(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_3b_"))
        self.ex = BinanceExecutor(mode="DRY_RUN", market_type="FUTURES", default_dry_run_equity=1000.0)
        self.runner = Stage2AutonomousE2E(executor=self.ex, logs_dir=self.tmp_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_autonomous_cold_start_then_entry_cap_and_exit(self):
        # Cycle 1: cold-start anchors on latest candle without trading historical bars
        c1 = {"BTCUSDT": _make_df(50000.0, 49000.0, "2026-12-06 00:00:00")}
        hb1 = self.runner.run_cycle(c1, 1)
        self.assertEqual(hb1["actions_count"], 0)
        self.assertEqual(len(self.ex.mock_positions), 0)

        # Cycle 2: new closed candle with 3 breakdowns -> auto-opens BTC & ETH, rejects SOL (max 2)
        c2 = {
            "BTCUSDT": _make_df(50000.0, 49000.0, "2026-12-06 04:00:00"),
            "ETHUSDT": _make_df(1500.0, 1450.0, "2026-12-06 04:00:00"),
            "SOLUSDT": _make_df(70.0, 65.0, "2026-12-06 04:00:00"),
            "BNBUSDT": _make_df(500.0, 520.0, "2026-12-06 04:00:00"),
        }
        hb2 = self.runner.run_cycle(c2, 2)
        self.assertEqual(hb2["actions_count"], 3)  # 2 OPEN_SHORT + 1 REJECTED
        self.assertIn("BTCUSDT", self.ex.mock_positions)
        self.assertIn("ETHUSDT", self.ex.mock_positions)
        self.assertNotIn("SOLUSDT", self.ex.mock_positions)
        self.assertEqual(len(self.ex.mock_open_orders), 2)

        # Cycle 3: BTC hits Donchian 20 exit -> auto-closes BTC & cancels its SL
        c3 = {
            "BTCUSDT": _make_df(50000.0, 55000.0, "2026-12-06 08:00:00"),
            "ETHUSDT": _make_df(1500.0, 1480.0, "2026-12-06 08:00:00"),
            "SOLUSDT": _make_df(70.0, 72.0, "2026-12-06 08:00:00"),
            "BNBUSDT": _make_df(500.0, 520.0, "2026-12-06 08:00:00"),
        }
        hb3 = self.runner.run_cycle(c3, 3)
        self.assertEqual(self.ex.mock_positions["BTCUSDT"]["amount"], 0.0)
        self.assertEqual(len(self.ex.mock_open_orders), 1)

    def test_autonomous_blocks_new_entry_if_prior_position_unprotected(self):
        # Anchor cold start
        self.runner.run_cycle({"BTCUSDT": _make_df(50000.0, 51000.0, "2026-12-06 00:00:00")}, 1)
        # Inject naked position
        self.ex.mock_positions["BTCUSDT"] = {"symbol": "BTCUSDT", "side": "SHORT", "amount": -0.01, "entry_price": 50000.0}
        with patch.object(self.runner.reconciler, "reconcile") as mock_rec:
            mock_rec.return_value.trading_permitted = True
            mock_rec.return_value.status = "CLEAN_SYNCHRONIZED"
            mock_rec.return_value.exchange_positions_count = 1
            mock_rec.return_value.active_stops_count = 0
            hb = self.runner.run_cycle({"BTCUSDT": _make_df(50000.0, 51000.0, "2026-12-06 04:00:00"), "ETHUSDT": _make_df(1500.0, 1450.0, "2026-12-06 04:00:00")}, 2)
        self.assertIn("UNPROTECTED_POSITION_DETECTED", hb["blocked_reason"])
        self.assertNotIn("ETHUSDT", self.ex.mock_positions)


if __name__ == "__main__":
    unittest.main()
