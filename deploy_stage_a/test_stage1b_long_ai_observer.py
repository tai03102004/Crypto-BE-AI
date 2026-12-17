"""
Stage 1b observer tests.

Key guarantee: the observer's signal stream and realized R match the research
dataset builder that produced the frozen model's training labels, so PASS and
VETO outcomes are measured with exactly the training rules.

Run from repo root: .venv/bin/python -m deploy_stage_a.test_stage1b_long_ai_observer
"""
import json
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.ai.dataset_builder import DatasetBuilder
from deploy_stage_a import stage1b_long_ai_observer as m
from deploy_stage_a.stage1b_long_ai_observer import SYMBOLS, Stage1bLongAIObserver


def trending_ohlcv(seed: int, n: int = 900, start: float = 100.0, gap_sd: float = 0.002) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    drift = np.where((np.arange(n) // 120) % 2 == 0, 0.004, -0.003)   # alternating regimes -> breakouts + exits
    close = start * np.exp(np.cumsum(drift + rng.normal(0, 0.012, n)))
    open_ = np.concatenate([[start], close[:-1]]) * (1 + rng.normal(0, gap_sd, n))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    ts = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "open": open_, "high": high, "low": low, "close": close,
                         "volume": rng.uniform(100, 1000, n)})


def make_data(n=900, gap_sd=0.002, seed0=0):
    return {s: trending_ohlcv(seed=seed0 + i, n=n, start=100.0 * (i + 1), gap_sd=gap_sd) for i, s in enumerate(SYMBOLS)}


def read(path: Path):
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def observer(self):
        return Stage1bLongAIObserver(log_dir=self.dir)

    def records(self, kind):
        return [r for r in read(self.dir / "stage1b_telemetry.jsonl") if r["record_type"] == kind]


class ResearchParityTest(Base):
    def test_signals_and_realized_r_match_training_label_builder(self):
        self._parity(make_data(), min_trades=10)

    def test_parity_with_gap_through_stops(self):
        # large open gaps: some stops are hit with the bar opening below the stop
        self._parity(make_data(gap_sd=0.04, seed0=7), min_trades=5, need_gap_stop=True)

    def _parity(self, data, min_trades, need_gap_stop=False):
        obs = Stage1bLongAIObserver(log_dir=Path(tempfile.mkdtemp(dir=self.dir)))
        self._obs_dir = obs.log_dir
        stamps = [str(t) for t in data["BTCUSDT"]["timestamp"]]
        obs.last_processed = stamps[m.WARMUP_BARS - 1]      # record from the research warmup onward
        obs.process(data)
        lines = read(self._obs_dir / "stage1b_telemetry.jsonl")
        outcomes = {r["signal_id"]: r for r in lines if r["record_type"] == "OUTCOME"}
        signals = {r["signal_id"]: r for r in lines if r["record_type"] == "SIGNAL"}

        builder = DatasetBuilder(entry_period=55, exit_period=20)
        total = 0
        for s in SYMBOLS:
            research = builder.build_reconciled_dataset(s, data[s], data["BTCUSDT"] if s != "BTCUSDT" else None)
            research = research[research["target_exit_reason"] != "BACKTEST_END"]
            mine = sorted((r for r in outcomes.values() if r["asset"] == s), key=lambda r: r["entry_time"])
            self.assertEqual(len(mine), len(research), f"{s}: trade count differs")
            for (_, exp), got in zip(research.iterrows(), mine):
                self.assertEqual(str(exp["entry_time"]), got["entry_time"])
                self.assertEqual(str(exp["exit_time"]), got["exit_time"])
                self.assertTrue(math.isclose(exp["target_realized_r"], got["realized_r"], rel_tol=1e-9, abs_tol=1e-9),
                                f"{s} {got['signal_id']}: R {got['realized_r']} != research {exp['target_realized_r']}")
                self.assertEqual(str(exp["signal_time"]), signals[got["signal_id"]]["signal_time"])
                total += 1
        self.assertGreater(total, min_trades, "synthetic data should produce enough trades to be meaningful")
        if need_gap_stop:
            gap_stops = 0
            for r in outcomes.values():
                if r["exit_reason"] != "STOP_LOSS":
                    continue
                bar = data[r["asset"]].loc[data[r["asset"]]["timestamp"].astype(str) == r["exit_time"]].iloc[0]
                sig = signals[r["signal_id"]]
                gap_stops += int(bar["open"] < sig["planned_stop"])
            self.assertGreater(gap_stops, 0, "data must contain at least one gap-through stop")

    def test_every_outcome_has_an_earlier_signal_with_a_decision(self):
        data = make_data()
        obs = self.observer()
        obs.last_processed = str(data["BTCUSDT"]["timestamp"].iloc[m.WARMUP_BARS - 1])
        obs.process(data)
        lines = read(self.dir / "stage1b_telemetry.jsonl")
        seen = {}
        for idx, r in enumerate(lines):
            if r["record_type"] == "SIGNAL":
                self.assertIn(r["ai_decision"], ("PASS", "VETO"))
                seen[r["signal_id"]] = idx
            elif r["record_type"] == "OUTCOME":
                self.assertIn(r["signal_id"], seen)
                self.assertLess(seen[r["signal_id"]], idx)


class NoLookaheadTest(Base):
    def test_decision_unchanged_by_future_bars(self):
        """The AI decision for a signal must be identical whether or not later bars exist."""
        full = make_data()
        a = self.observer()
        a.last_processed = str(full["BTCUSDT"]["timestamp"].iloc[m.WARMUP_BARS - 1])
        a.process(full)
        full_signals = {r["signal_id"]: r for r in self.records("SIGNAL")}
        self.assertTrue(full_signals)
        sid, sig = sorted(full_signals.items())[len(full_signals) // 2]
        cut = int(np.where(full["BTCUSDT"]["timestamp"].astype(str) == sig["signal_time"])[0][0])

        other = Path(self.tmp.name) / "trunc"
        b = Stage1bLongAIObserver(log_dir=other)
        b.last_processed = str(full["BTCUSDT"]["timestamp"].iloc[m.WARMUP_BARS - 1])
        b.process({s: d.iloc[: cut + 1].reset_index(drop=True) for s, d in full.items()})
        trunc = {r["signal_id"]: r for r in read(other / "stage1b_telemetry.jsonl") if r["record_type"] == "SIGNAL"}
        self.assertIn(sid, trunc)
        self.assertEqual(trunc[sid]["ai_predicted_r"], sig["ai_predicted_r"])
        self.assertEqual(trunc[sid]["features"], sig["features"])


class VetoAccountingTest(Base):
    def test_veto_counterfactual_uses_same_rules_as_pass(self):
        data = make_data()
        obs = self.observer()
        obs.engine.threshold = 1e9           # force every decision to VETO (test-only)
        obs.last_processed = str(data["BTCUSDT"]["timestamp"].iloc[m.WARMUP_BARS - 1])
        obs.process(data)
        vetoed = self.records("OUTCOME")

        obs2 = Stage1bLongAIObserver(log_dir=self.dir / "pass")
        obs2.engine.threshold = -1e9         # force every decision to PASS
        obs2.last_processed = str(data["BTCUSDT"]["timestamp"].iloc[m.WARMUP_BARS - 1])
        obs2.process(data)
        passed = [r for r in read(self.dir / "pass" / "stage1b_telemetry.jsonl") if r["record_type"] == "OUTCOME"]

        self.assertTrue(vetoed)
        self.assertEqual([(r["signal_id"], r["realized_r"]) for r in vetoed],
                         [(r["signal_id"], r["realized_r"]) for r in passed])
        for r in vetoed:
            self.assertEqual(r["ai_decision"], "VETO")
            self.assertEqual(r["shadow_realized_pnl"], 0.0)
            self.assertAlmostEqual(r["avoided_loss"] - r["opportunity_cost"], -r["baseline_counterfactual_pnl"])


class LifecycleTest(Base):
    def test_cold_start_records_nothing_then_records_new_bars(self):
        data = make_data()
        n0 = 700
        obs = self.observer()
        obs.process({s: d.iloc[:n0].reset_index(drop=True) for s, d in data.items()})
        self.assertEqual(self.records("SIGNAL"), [])
        self.assertEqual(len(self.records("T0")), 1)
        self.assertEqual(obs.t0_candle, str(data["BTCUSDT"]["timestamp"].iloc[n0]))

        obs.process(data)
        sigs = self.records("SIGNAL")
        self.assertTrue(all(pd.Timestamp(r["signal_time"]) >= pd.Timestamp(obs.t0_candle) for r in sigs))

    def test_state_survives_restart_without_duplicates(self):
        data = make_data()
        a = self.observer()
        a.process({s: d.iloc[:600].reset_index(drop=True) for s, d in data.items()})
        a.process({s: d.iloc[:750].reset_index(drop=True) for s, d in data.items()})
        b = self.observer()          # restart: reload state from disk
        b.process(data)
        ids = [r["signal_id"] for r in self.records("SIGNAL")]
        self.assertEqual(len(ids), len(set(ids)))

        c = Stage1bLongAIObserver(log_dir=self.dir / "single")
        c.process({s: d.iloc[:600].reset_index(drop=True) for s, d in data.items()})
        c.process(data)
        single = [r for r in read(self.dir / "single" / "stage1b_telemetry.jsonl") if r["record_type"] != "T0"]
        restarted = [r for r in read(self.dir / "stage1b_telemetry.jsonl") if r["record_type"] != "T0"]
        strip = lambda rs: [{k: v for k, v in r.items() if k != "decision_time_utc"} for r in rs]
        self.assertEqual(strip(single), strip(restarted))

    def test_misaligned_symbol_is_a_gap_and_recovers(self):
        data = make_data()
        obs = self.observer()
        obs.process({s: d.iloc[:600].reset_index(drop=True) for s, d in data.items()})
        bad = {s: d.iloc[:650].reset_index(drop=True) for s, d in data.items()}
        bad["ETHUSDT"] = bad["ETHUSDT"].drop(index=640).reset_index(drop=True)
        before = obs.last_processed
        self.assertEqual(obs.process(bad), [])
        self.assertEqual(obs.data_status, "DATA_GAP")
        self.assertEqual(obs.last_processed, before)
        obs.process({s: d.iloc[:650].reset_index(drop=True) for s, d in data.items()})
        self.assertEqual(obs.data_status, "OK")
        self.assertEqual(obs.last_processed, str(data["BTCUSDT"]["timestamp"].iloc[649]))
        events = [json.loads(l)["event"] for l in (self.dir / "stage1b_data_gaps.jsonl").read_text().splitlines()]
        self.assertEqual(events, ["DATA_GAP_DETECTED", "DATA_GAP_RECOVERED"])


class SafetyTest(unittest.TestCase):
    def test_no_trading_code_or_keys(self):
        src = Path(m.__file__).read_text()
        for banned in ("X-MBX-APIKEY", "API_KEY", "API_SECRET", "/fapi/v1/order", "algoOrder", "binance_executor", "hmac"):
            self.assertNotIn(banned, src, f"Stage 1b must not contain {banned!r}")

    def test_import_does_not_configure_logging_or_touch_real_logs(self):
        src = Path(m.__file__).read_text()
        head = src.split("def main():")[0]
        self.assertNotIn("basicConfig", head)

    def test_frozen_check_detects_tampering(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "M.json"
            fake.write_text(json.dumps({"component_sha256_digests": {k: "0" * 64 for k in m.frozen_component_paths()}}))
            self.assertEqual(len(m.verify_frozen_components(fake)), len(m.frozen_component_paths()))


if __name__ == "__main__":
    unittest.main()
