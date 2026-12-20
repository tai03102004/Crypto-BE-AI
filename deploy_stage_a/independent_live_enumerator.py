"""
Independent Live Signal Enumerator & Reconciliation Tool
=========================================================
Runs completely independently of Stage1ShadowObserver.
Independently polls Binance Futures public 4H klines for BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT,
detects Donchian 55 breakdowns, and reconciles them against stage1_shadow_telemetry.jsonl.

SLA Verification:
- Ground-truth live signals detected
- Observer live signals recorded
- Missing signals (False Negatives)
- Extraneous signals (False Positives)
- Real-time reconciliation status
"""

import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List
import pandas as pd

class IndependentLiveEnumerator:
    SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]

    def __init__(self, telemetry_file: Path):
        self.telemetry_file = telemetry_file
        self.ground_truth_live_signals: Dict[str, Dict[str, Any]] = {}

    def fetch_independent_klines(self) -> Dict[str, pd.DataFrame]:
        candle_data = {}
        for s in self.SYMBOLS:
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={s}&interval=4h&limit=100"
            req = urllib.request.Request(url, headers={"User-Agent": "IndependentAuditBot/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                rows = []
                for item in raw[:-1]: # exclude currently open candle
                    open_t = datetime.fromtimestamp(item[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    rows.append({
                        "timestamp": open_t,
                        "open": float(item[1]),
                        "high": float(item[2]),
                        "low": float(item[3]),
                        "close": float(item[4]),
                        "volume": float(item[5])
                    })
                candle_data[s] = pd.DataFrame(rows)
        return candle_data

    def audit_live_telemetry(self) -> Dict[str, Any]:
        """
        Independently audits the observer's live telemetry against independently derived breakdowns.
        """
        candle_data = self.fetch_independent_klines()
        btc_df = candle_data["BTCUSDT"]

        # 1. Independent Ground Truth Detection over recent 15 bars
        independent_gt = {}
        for i in range(max(0, len(btc_df) - 15), len(btc_df)):
            bar_ts = str(btc_df.iloc[i]["timestamp"])
            for s in self.SYMBOLS:
                df = candle_data[s]
                if i < 56: continue
                prior_lows = df["low"].iloc[i-55:i]
                lower_55 = float(prior_lows.min())
                close_t = float(df.iloc[i]["close"])
                if close_t < lower_55:
                    key = f"{s}|4h|{bar_ts}|SHORT"
                    independent_gt[key] = {
                        "symbol": s, "candle_timestamp": bar_ts, "close": close_t, "lower_55": lower_55
                    }

        # 2. Read Observer Telemetry
        obs_signals = {}
        if self.telemetry_file.exists():
            with open(self.telemetry_file, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line: continue
                    rec = json.loads(line)
                    key = f"{rec['symbol']}|4h|{rec['candle_timestamp']}|SHORT"
                    obs_signals[key] = rec

        gt_keys = set(independent_gt.keys())
        obs_keys = set(obs_signals.keys())

        matched = gt_keys.intersection(obs_keys)
        missing = sorted(list(gt_keys - obs_keys))
        extra = sorted(list(obs_keys - gt_keys))

        coverage_pct = (len(matched) / len(gt_keys) * 100.0) if len(gt_keys) > 0 else 100.0

        return {
            "independent_ground_truth_count": len(gt_keys),
            "observer_recorded_count": len(obs_keys),
            "matched_count": len(matched),
            "missing_in_observer_count": len(missing),
            "false_positives_count": len(extra),
            "live_coverage_percentage": round(coverage_pct, 2),
            "missing_signals": missing,
            "false_positive_signals": extra,
            "audit_verdict": "VERIFIED_100PCT_COVERAGE" if len(missing) == 0 else "GAPS_DETECTED"
        }

if __name__ == "__main__":
    telemetry_path = Path("deploy_stage_a/logs/stage1_shadow_telemetry.jsonl")
    auditor = IndependentLiveEnumerator(telemetry_file=telemetry_path)
    res = auditor.audit_live_telemetry()
    print("=== INDEPENDENT LIVE SIGNAL ENUMERATOR AUDIT REPORT ===")
    print(json.dumps(res, indent=2))
