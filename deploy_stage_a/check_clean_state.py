import json
import os
from pathlib import Path

logs = Path("deploy_stage_a/logs")

with open(logs / "stage1_observer_state.json") as f:
    obs = json.load(f)
with open(logs / "stage1_governor_state.json") as f:
    gov = json.load(f)
with open(logs / "stage1_observer_heartbeat.json") as f:
    hb = json.load(f)

print("OBSERVER STATE:")
print("  Wallet Balance: $" + str(obs.get("wallet_balance")))
print("  Active Positions: " + str(len(obs.get("active_shadow_positions", {}))))
print("  Processed Candles: " + str(len(obs.get("processed_candles", []))))
print("  Last Processed Candle: " + str(obs.get("last_processed_candle_timestamp")))

print("\nGOVERNOR STATE:")
print("  Reconciliation Status: " + str(gov.get("reconciliation_status")))
print("  Active Positions: " + str(len(gov.get("active_shadow_positions", {}))))
print("  Processed Signal IDs: " + str(len(gov.get("processed_signal_ids", []))))

print("\nHEARTBEAT (CYCLE 0):")
print("  PID: " + str(hb.get("pid")))
print("  Active Shadow Positions: " + str(hb.get("active_shadow_positions")))
print("  Wallet Balance USD: $" + str(hb.get("wallet_balance_usd")))
print("  Reconciliation Status: " + str(hb.get("reconciliation_status")))
print("  Circuit Breaker: " + str(hb.get("circuit_breaker")))
print("  Observer Status: " + str(hb.get("observer_status")))

print("\nTELEMETRY FILES SIZE:")
print("  stage1_shadow_telemetry.jsonl: " + str(os.path.getsize(logs / "stage1_shadow_telemetry.jsonl")) + " bytes")
print("  stage1_data_gaps.jsonl: " + str(os.path.getsize(logs / "stage1_data_gaps.jsonl")) + " bytes")
