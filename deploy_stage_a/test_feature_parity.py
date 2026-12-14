"""
Train/live feature parity: the live FeatureExtractor must produce exactly the same
feature values as the research dataset builders the frozen models were trained on.
"""
import math
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "deploy_stage_a"))

from deploy_stage_a.feature_extractor import FeatureExtractor  # noqa: E402
from backtest.ai.dataset_builder import DatasetBuilder  # noqa: E402
from backtest.ai.short_dataset_builder import ShortDatasetBuilder  # noqa: E402


def _synthetic_ohlcv(seed: int, n: int = 400, start: float = 100.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    vol = rng.uniform(100, 1000, n)
    ts = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "open": open_, "high": high, "low": low, "close": close, "volume": vol})


def _numeric(d):
    return {k: float(v) for k, v in d.items()
            if isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, bool)}


class FeatureParityTest(unittest.TestCase):
    def _assert_parity(self, train_feats, live_feats, label):
        train_n, live_n = _numeric(train_feats), _numeric(live_feats)
        common = sorted(set(train_n) & set(live_n))
        self.assertGreaterEqual(len(common), 15, f"{label}: too few shared features: {common}")
        mismatches = {k: (train_n[k], live_n[k]) for k in common
                      if not math.isclose(train_n[k], live_n[k], rel_tol=1e-9, abs_tol=1e-9)}
        self.assertEqual(mismatches, {}, f"{label}: train/live feature mismatch")

    def _run(self, builder, direction):
        live = FeatureExtractor(entry_period=55, exit_period=20, atr_multiplier=2.0)
        for seed in range(5):
            df = _synthetic_ohlcv(seed)
            btc = _synthetic_ohlcv(seed + 100, start=30000.0)
            for t_idx in (150, 260, 399):
                train = dict(builder.extract_features_at_t(t_idx, df, btc))
                ts = df["timestamp"].iloc[t_idx]
                train.update(builder.extract_sequence_features_pre_t(t_idx, df, ts, btc))
                live_feats = live.extract_features_at_t(t_idx, df, btc, direction=direction)
                self._assert_parity(train, live_feats, f"{direction} seed={seed} t={t_idx}")

    def test_long_features_match_training(self):
        self._run(DatasetBuilder(entry_period=55, exit_period=20), "LONG")

    def test_short_features_match_training(self):
        self._run(ShortDatasetBuilder(entry_period=55, exit_period=20), "SHORT")


if __name__ == "__main__":
    unittest.main()
