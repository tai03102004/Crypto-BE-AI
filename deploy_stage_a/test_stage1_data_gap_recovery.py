"""
Stage 1 observer: a transient candle-data gap must not latch UNCERTAIN forever.

Before the fix, any CROSS_ASSET / INTERMEDIATE / DISCONTINUITY gap set the
governor to UNCERTAIN and nothing ever set it back to OK, so every later
signal was rejected with RECONCILIATION_UNCERTAIN until the process restarted.

Run from repo root: .venv/bin/python -m deploy_stage_a.test_stage1_data_gap_recovery
"""
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from deploy_stage_a.stage1_shadow_observer import Stage1ShadowObserver

N = 100


def make_candles(breakdown_at=None, breakdown_symbol="BTCUSDT"):
    ts = pd.date_range("2026-11-01", periods=N, freq="4h")
    rng = np.random.default_rng(0)
    data = {}
    for i, sym in enumerate(Stage1ShadowObserver.SYMBOLS):
        base = 100.0 * (i + 1)
        close = base + rng.normal(0, 0.5, N)
        df = pd.DataFrame({
            "timestamp": [str(t) for t in ts],
            "open": close, "high": close + 1.0, "low": close - 1.0, "close": close,
            "volume": 1.0,
        })
        if breakdown_at is not None and sym == breakdown_symbol:
            df.loc[breakdown_at, ["close", "open"]] = base - 50
            df.loc[breakdown_at, "low"] = base - 51
            df.loc[breakdown_at, "high"] = base - 49
        data[sym] = df
    return data


def drop_row(data, sym, idx):
    data = dict(data)
    data[sym] = data[sym].drop(index=idx).reset_index(drop=True)
    return data


class DataGapRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.tmp.name)
        self.obs = Stage1ShadowObserver(log_dir=self.log_dir)
        full = make_candles()
        self.obs.last_processed_candle_timestamp = full["BTCUSDT"].iloc[N - 3]["timestamp"]

    def tearDown(self):
        self.tmp.cleanup()

    def gap_events(self):
        p = self.log_dir / "stage1_data_gaps.jsonl"
        return [json.loads(l)["event"] for l in p.read_text().splitlines()] if p.exists() else []

    def test_cross_asset_gap_then_recovery_restores_ok(self):
        full = make_candles()
        self.obs.poll_and_evaluate_cycle(drop_row(full, "ETHUSDT", N - 2))
        self.assertEqual(self.obs.governor.reconciliation_status, "UNCERTAIN")

        self.obs.poll_and_evaluate_cycle(full)
        self.assertEqual(self.obs.governor.reconciliation_status, "OK")
        self.assertEqual(self.obs.last_processed_candle_timestamp, full["BTCUSDT"].iloc[N - 1]["timestamp"])
        self.assertEqual(self.gap_events(), ["DATA_GAP_DETECTED", "DATA_GAP_RECOVERED"])

    def test_signal_after_recovery_is_accepted_not_rejected(self):
        gap = drop_row(make_candles(), "ETHUSDT", N - 2)
        self.obs.poll_and_evaluate_cycle(gap)
        self.assertEqual(self.obs.governor.reconciliation_status, "UNCERTAIN")

        results = self.obs.poll_and_evaluate_cycle(make_candles(breakdown_at=N - 1))
        decisions = [(r["symbol"], r["decision"], r["reject_reason"]) for r in results]
        self.assertIn(("BTCUSDT", "ACCEPTED", "NONE"), decisions)
        self.assertNotIn("RECONCILIATION_UNCERTAIN", [r["reject_reason"] for r in results])

    def test_uncertain_from_other_cause_stays_latched(self):
        # e.g. unreadable state at startup: must NOT be auto-cleared by a clean fetch
        self.obs.governor.set_reconciliation_status("UNCERTAIN")
        results = self.obs.poll_and_evaluate_cycle(make_candles(breakdown_at=N - 1))
        self.assertEqual(self.obs.governor.reconciliation_status, "UNCERTAIN")
        self.assertIn("RECONCILIATION_UNCERTAIN", [r["reject_reason"] for r in results])

    def test_gap_on_top_of_latched_uncertain_does_not_unlock_it(self):
        self.obs.governor.set_reconciliation_status("UNCERTAIN")
        full = make_candles()
        self.obs.poll_and_evaluate_cycle(drop_row(full, "ETHUSDT", N - 2))
        self.obs.poll_and_evaluate_cycle(full)
        self.assertEqual(self.obs.governor.reconciliation_status, "UNCERTAIN")

    def test_still_gapped_stays_uncertain(self):
        gap = drop_row(make_candles(), "ETHUSDT", N - 2)
        self.obs.poll_and_evaluate_cycle(gap)
        self.obs.poll_and_evaluate_cycle(gap)
        self.assertEqual(self.obs.governor.reconciliation_status, "UNCERTAIN")
        self.assertNotIn("DATA_GAP_RECOVERED", self.gap_events())


if __name__ == "__main__":
    unittest.main()
