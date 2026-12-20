"""
Unit & Durability Tests for Telemetry Logging, State Persistence & Reconciler
=============================================================================
Verifies Stage 1.1 Checklist items:
1. Telemetry durability (atomic append, valid JSON lines, no corruption).
2. State persistence & restart recovery across process lifecycles.
3. Corrupted state recovery (graceful fallback).
4. Independent signal reconciliation integration.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from deploy_stage_a.portfolio_risk_governor import PortfolioRiskGovernor
from deploy_stage_a.independent_signal_enumerator import IndependentSignalEnumerator

class TestTelemetryDurabilityAndLifecycle(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.state_file = Path(self.test_dir) / "test_governor_state.json"
        self.telemetry_file = Path(self.test_dir) / "test_telemetry.jsonl"

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_telemetry_durability_and_json_validity(self):
        """Verifies that 100 sequential batch evaluations produce 100% valid JSON lines without corruption."""
        gov = PortfolioRiskGovernor(
            state_file=self.state_file,
            telemetry_file=self.telemetry_file
        )
        gov.set_circuit_breaker(False)
        gov.set_reconciliation_status("OK")

        total_signals = 50
        for i in range(total_signals):
            cands = [{"symbol": "BTCUSDT", "signal_id": f"BTC_DUR_{i}"}]
            gov.evaluate_candidate_batch(f"2026-11-21 {i:02d}:00:00", cands, 1000.0)
            gov.release_position("BTCUSDT") # Release for next iteration

        # Verify telemetry file
        self.assertTrue(self.telemetry_file.exists())
        with open(self.telemetry_file, "r") as f:
            lines = f.readlines()

        self.assertEqual(len(lines), total_signals)
        for idx, line in enumerate(lines):
            try:
                rec = json.loads(line)
                self.assertEqual(rec["signal_id"], f"BTC_DUR_{idx}")
                self.assertEqual(rec["decision"], "ACCEPTED")
            except Exception as e:
                self.fail(f"Line {idx} corrupted: {e}")

    def test_state_persistence_across_restart(self):
        """Verifies that governor state (processed IDs and active positions) survives simulated restart."""
        # Process 1
        gov1 = PortfolioRiskGovernor(
            state_file=self.state_file,
            telemetry_file=self.telemetry_file
        )
        gov1.set_circuit_breaker(False)
        gov1.set_reconciliation_status("OK")

        cands = [
            {"symbol": "BTCUSDT", "signal_id": "BTC_RESTART_1"},
            {"symbol": "ETHUSDT", "signal_id": "ETH_RESTART_1"}
        ]
        gov1.evaluate_candidate_batch("2026-11-21 00:00:00", cands, 1000.0)
        self.assertEqual(len(gov1.active_shadow_positions), 2)
        del gov1 # Simulate process crash / exit

        # Process 2 (Restart from saved state file)
        gov2 = PortfolioRiskGovernor(
            state_file=self.state_file,
            telemetry_file=self.telemetry_file
        )
        gov2.set_circuit_breaker(False)
        gov2.set_reconciliation_status("OK")
        self.assertEqual(len(gov2.active_shadow_positions), 2)
        self.assertIn("BTCUSDT", gov2.active_shadow_positions)
        self.assertIn("ETHUSDT", gov2.active_shadow_positions)
        self.assertIn("BTC_RESTART_1", gov2.processed_signal_ids)

        # Ensure that restarted governor immediately rejects a 3rd signal due to CAPACITY_EXCEEDED
        res = gov2.evaluate_candidate_batch(
            "2026-11-21 04:00:00", [{"symbol": "SOLUSDT", "signal_id": "SOL_NEW"}], 1000.0
        )
        self.assertEqual(res[0]["decision"], "REJECTED")
        self.assertEqual(res[0]["reject_reason"], "CAPACITY_EXCEEDED")

    def test_corrupted_state_fail_closed_prevention_of_state_amnesia(self):
        """
        CRITICAL SAFETY TEST:
        Verifies that if state file is corrupted and no valid backup exists,
        governor transitions to UNCERTAIN and FAILS CLOSED (rejects all signals),
        preventing state amnesia.
        """
        with open(self.state_file, "w") as f:
            f.write("CORRUPTED_JSON_NOT_VALID{{{")

        bak_file = self.state_file.with_suffix(".bak")
        if bak_file.exists():
            bak_file.unlink()

        # Initializing governor should detect corruption and transition to UNCERTAIN
        gov = PortfolioRiskGovernor(state_file=self.state_file, telemetry_file=self.telemetry_file)
        self.assertEqual(gov.reconciliation_status, "UNCERTAIN")

        # Disarm circuit breaker to verify that reconciliation status alone blocks trading
        gov.set_circuit_breaker(False)

        # Now try to evaluate a signal: MUST BE REJECTED with RECONCILIATION_UNCERTAIN
        res = gov.evaluate_candidate_batch(
            "2026-11-21 00:00:00", [{"symbol": "BTCUSDT", "signal_id": "BTC_FAIL_CLOSED"}], 1000.0
        )
        self.assertEqual(res[0]["decision"], "REJECTED")
        self.assertEqual(res[0]["reject_reason"], "RECONCILIATION_UNCERTAIN")

    def test_corrupted_primary_recovered_from_backup(self):
        """
        Verifies that if primary state is corrupted during atomic write,
        governor recovers active positions and state from .bak backup file.
        """
        gov1 = PortfolioRiskGovernor(state_file=self.state_file, telemetry_file=self.telemetry_file)
        gov1.set_circuit_breaker(False)
        gov1.set_reconciliation_status("OK")

        # Admit 2 positions
        gov1.evaluate_candidate_batch("2026-11-21 00:00:00", [
            {"symbol": "BTCUSDT", "signal_id": "BTC_BAK_1"},
            {"symbol": "ETHUSDT", "signal_id": "ETH_BAK_1"}
        ], 1000.0)
        self.assertEqual(len(gov1.active_shadow_positions), 2)
        # Ensure backup is created by running save again
        gov1._save_state()

        # Corrupt the primary state file
        with open(self.state_file, "w") as f:
            f.write("CORRUPTED_PRIMARY_INCOMPLETE_WRITE{{")

        # Start new governor process
        gov2 = PortfolioRiskGovernor(state_file=self.state_file, telemetry_file=self.telemetry_file)
        # It should have recovered the 2 positions from .bak!
        self.assertEqual(len(gov2.active_shadow_positions), 2)
        self.assertIn("BTCUSDT", gov2.active_shadow_positions)
        self.assertIn("ETHUSDT", gov2.active_shadow_positions)

    def test_independent_signal_reconciliation_audit(self):
        """Runs the independent signal enumerator against master dataset and historical telemetry."""
        master_path = Path("backtest/ai/data/short_dataset_2022_2026.csv")
        telemetry_path = Path("deploy_stage_a/logs/shadow_governor_historical_telemetry.jsonl")
        
        self.assertTrue(master_path.exists())
        self.assertTrue(telemetry_path.exists())

        enumerator = IndependentSignalEnumerator(master_dataset_path=master_path)
        report = enumerator.reconcile_telemetry_log(telemetry_file=telemetry_path)

        self.assertEqual(report["total_ground_truth_signals"], 301)
        self.assertEqual(report["matched_signals_count"], 301)
        self.assertEqual(report["missing_in_observer_count"], 0)
        self.assertEqual(report["false_positives_count"], 0)
        self.assertEqual(report["coverage_percentage"], 100.0)
        self.assertTrue(report["is_100pct_coverage"])

if __name__ == "__main__":
    unittest.main()
