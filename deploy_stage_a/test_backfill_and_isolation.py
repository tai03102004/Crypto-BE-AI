"""
Unit Tests: Dynamic Backfill with Fail-Closed Recovery & Preflight Isolation
============================================================================
Validates:
1. Dynamic catch-up across arbitrary gaps (16 bars, 24 bars, 48 bars).
2. Gap detection: Intermediate missing candle -> fail-closed UNCERTAIN.
3. Gap detection: Unbridgeable buffer overflow (>100 bars) -> fail-closed UNCERTAIN.
4. Gap detection: Cross-asset missing/misaligned bar -> fail-closed UNCERTAIN.
5. Process restart durability (zero duplicate evaluation).
"""

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pandas as pd
import numpy as np

from deploy_stage_a.stage1_shadow_observer import Stage1ShadowObserver

class TestDynamicBackfillAndIsolation(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.log_dir = Path(self.test_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _create_mock_candles(self, n_bars: int, start_time: datetime, step_hours: int = 4) -> dict:
        symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
        candle_data = {}
        for s in symbols:
            rows = []
            base_price = 50000.0 if "BTC" in s else (2000.0 if "ETH" in s else 100.0)
            for i in range(n_bars):
                t = start_time + timedelta(hours=i * step_hours)
                rows.append({
                    "timestamp": t.strftime("%Y-%m-%d %H:%M:%S"),
                    "open": base_price,
                    "high": base_price + 10.0,
                    "low": base_price - 10.0,
                    "close": base_price,
                    "volume": 100.0
                })
            candle_data[s] = pd.DataFrame(rows)
        return candle_data

    def _init_observer(self, anchor_ts=None):
        observer = Stage1ShadowObserver(t0_anchor_timestamp=anchor_ts, log_dir=self.log_dir)
        observer.governor.set_circuit_breaker(False)
        observer.governor.set_reconciliation_status("OK")
        return observer

    def test_dynamic_backfill_16_bars(self):
        """Observer catches up sequentially over 16 missed bars."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        # Anchor at bar index 63 (so bars 64..79 = 16 bars need processing)
        anchor_ts = candle_data["BTCUSDT"].iloc[63]["timestamp"]
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "OK")
        self.assertEqual(observer.last_processed_candle_timestamp, candle_data["BTCUSDT"].iloc[-1]["timestamp"])
        self.assertIn(candle_data["BTCUSDT"].iloc[-1]["timestamp"], observer.processed_candles)
        # Verify all 16 bars are in processed_candles
        for i in range(64, 80):
            ts = candle_data["BTCUSDT"].iloc[i]["timestamp"]
            self.assertIn(ts, observer.processed_candles)

    def test_dynamic_backfill_24_bars(self):
        """Observer catches up sequentially over 24 missed bars."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        # Anchor at bar index 55 (so bars 56..79 = 24 bars need processing)
        anchor_ts = candle_data["BTCUSDT"].iloc[55]["timestamp"]
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "OK")
        self.assertEqual(observer.last_processed_candle_timestamp, candle_data["BTCUSDT"].iloc[-1]["timestamp"])
        for i in range(56, 80):
            ts = candle_data["BTCUSDT"].iloc[i]["timestamp"]
            self.assertIn(ts, observer.processed_candles)

    def test_dynamic_backfill_48_bars(self):
        """Observer catches up sequentially over 48 missed bars without any 15-bar cap."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=100, start_time=start)
        
        # Anchor at bar index 51 (so bars 52..99 = 48 bars need processing)
        anchor_ts = candle_data["BTCUSDT"].iloc[51]["timestamp"]
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "OK")
        self.assertEqual(observer.last_processed_candle_timestamp, candle_data["BTCUSDT"].iloc[-1]["timestamp"])
        for i in range(52, 100):
            ts = candle_data["BTCUSDT"].iloc[i]["timestamp"]
            self.assertIn(ts, observer.processed_candles)

    def test_intermediate_gap_triggers_fail_closed(self):
        """A missing candle in the sequence triggers UNCERTAIN status and halts processing."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        # Anchor at index 60
        anchor_ts = candle_data["BTCUSDT"].iloc[60]["timestamp"]
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        # Drop candle at index 65 (causing an 8-hour gap between 64 and 66)
        for s in observer.SYMBOLS:
            df = candle_data[s]
            candle_data[s] = pd.concat([df.iloc[:65], df.iloc[66:]]).reset_index(drop=True)
            
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "UNCERTAIN")
        self.assertTrue(observer.data_gap_log.exists())
        with open(observer.data_gap_log, "r") as f:
            content = f.read()
            self.assertIn("INTERMEDIATE DATA GAP", content)

    def test_unbridgeable_buffer_gap_triggers_fail_closed(self):
        """If last processed timestamp is older than oldest candle in buffer, fail closed."""
        start = datetime(2026, 1, 10, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        # Anchor in the distant past (e.g. Jan 1, which fell off the buffer)
        anchor_ts = "2026-01-01 00:00:00"
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "UNCERTAIN")
        self.assertTrue(observer.data_gap_log.exists())
        with open(observer.data_gap_log, "r") as f:
            content = f.read()
            self.assertIn("UNBRIDGEABLE DATA GAP", content)

    def test_cross_asset_missing_bar_triggers_fail_closed(self):
        """If one asset is missing a candle while others have it, fail closed."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        anchor_ts = candle_data["BTCUSDT"].iloc[70]["timestamp"]
        observer = self._init_observer(anchor_ts=anchor_ts)
        
        # Truncate SOLUSDT so it is missing the last 5 bars
        candle_data["SOLUSDT"] = candle_data["SOLUSDT"].iloc[:75]
        
        results = observer.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(observer.governor.reconciliation_status, "UNCERTAIN")
        self.assertTrue(observer.data_gap_log.exists())
        with open(observer.data_gap_log, "r") as f:
            content = f.read()
            self.assertIn("CROSS_ASSET DATA GAP", content)

    def test_restart_zero_duplicate_records(self):
        """Process restart does not duplicate evaluated records."""
        start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candle_data = self._create_mock_candles(n_bars=80, start_time=start)
        
        anchor_ts = candle_data["BTCUSDT"].iloc[75]["timestamp"]
        observer1 = self._init_observer(anchor_ts=anchor_ts)
        
        # Run cycle 1
        observer1.poll_and_evaluate_cycle(candle_data)
        last_processed = observer1.last_processed_candle_timestamp
        self.assertEqual(last_processed, candle_data["BTCUSDT"].iloc[-1]["timestamp"])
        
        # Simulate process restart by reloading a fresh observer on same state files
        observer2 = Stage1ShadowObserver(log_dir=self.log_dir)
        
        self.assertEqual(observer2.last_processed_candle_timestamp, last_processed)
        # Running another cycle with identical data should detect 0 new candles
        results = observer2.poll_and_evaluate_cycle(candle_data)
        self.assertEqual(len(results), 0)

if __name__ == "__main__":
    unittest.main()
