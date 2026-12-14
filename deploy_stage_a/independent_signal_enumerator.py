"""
Independent Signal Enumerator & Reconciliation Tool
===================================================
Provides an independent ground-truth denominator for Donchian 55/20 breakdown signals
and reconciles them against Stage1ShadowObserver telemetry records.

Composite Key:
  key = f"{symbol}|{timeframe}|{candle_close_time}|{signal_type}"

Audit Metrics:
- Total Ground Truth Signals (Denominator)
- Total Observer Evaluated Signals
- Missing Signals in Observer (False Negatives)
- Extraneous Signals in Observer (False Positives)
- Coverage Ratio (%)
"""

import json
from pathlib import Path
from typing import Dict, Any, Tuple
import pandas as pd

class IndependentSignalEnumerator:

    def __init__(self, master_dataset_path: Path):
        self.master_dataset_path = master_dataset_path
        self.ground_truth_signals: Dict[str, Dict[str, Any]] = {}
        self._load_ground_truth()

    def _load_ground_truth(self) -> None:
        if not self.master_dataset_path.exists():
            raise FileNotFoundError(f"Master dataset not found at {self.master_dataset_path}")
        df = pd.read_csv(self.master_dataset_path)
        for _, r in df.iterrows():
            key = f"{r['symbol']}|4h|{r['entry_timestamp']}|SHORT"
            self.ground_truth_signals[key] = {
                "event_id": r["event_id"],
                "symbol": r["symbol"],
                "candle_close_time": r["entry_timestamp"],
                "timeframe": "4h",
                "signal_type": "SHORT",
                "entry_price": float(r["entry_price"]),
                "initial_risk_usd": float(r["initial_risk_usd"]),
                "target_realized_r": float(r["target_realized_r"])
            }

    def reconcile_telemetry_log(self, telemetry_file: Path) -> Dict[str, Any]:
        """
        Reconciles a JSONL telemetry log against the independent ground-truth set.
        """
        if not telemetry_file.exists():
            raise FileNotFoundError(f"Telemetry log file not found at {telemetry_file}")

        observer_signals: Dict[str, Dict[str, Any]] = {}
        with open(telemetry_file, "r") as f:
            for line_idx, line in enumerate(f):
                line = line.strip()
                if not line: continue
                rec = json.loads(line)
                key = f"{rec['symbol']}|4h|{rec['candle_timestamp']}|SHORT"
                observer_signals[key] = {
                    "line_number": line_idx + 1,
                    "signal_id": rec.get("signal_id"),
                    "decision": rec.get("decision"),
                    "reject_reason": rec.get("reject_reason"),
                    "desired_risk_usd": rec.get("desired_risk_usd")
                }

        gt_keys = set(self.ground_truth_signals.keys())
        obs_keys = set(observer_signals.keys())

        missing_in_obs = sorted(list(gt_keys - obs_keys))
        false_positives = sorted(list(obs_keys - gt_keys))
        matched = gt_keys.intersection(obs_keys)

        total_gt = len(gt_keys)
        coverage_pct = (len(matched) / total_gt * 100.0) if total_gt > 0 else 0.0

        return {
            "total_ground_truth_signals": total_gt,
            "total_observer_signals": len(obs_keys),
            "matched_signals_count": len(matched),
            "missing_in_observer_count": len(missing_in_obs),
            "false_positives_count": len(false_positives),
            "coverage_percentage": round(coverage_pct, 4),
            "missing_keys": missing_in_obs,
            "false_positive_keys": false_positives,
            "is_100pct_coverage": (len(missing_in_obs) == 0 and len(false_positives) == 0 and len(matched) == total_gt)
        }

if __name__ == "__main__":
    master_path = Path("backtest/ai/data/short_dataset_2022_2026.csv")
    telemetry_path = Path("deploy_stage_a/logs/shadow_governor_historical_telemetry.jsonl")

    enumerator = IndependentSignalEnumerator(master_dataset_path=master_path)
    report = enumerator.reconcile_telemetry_log(telemetry_file=telemetry_path)
    print("=== INDEPENDENT SIGNAL RECONCILIATION REPORT ===")
    print(json.dumps(report, indent=2))
