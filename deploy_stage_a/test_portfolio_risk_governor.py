"""
Unit & Safety Invariant Tests for PortfolioRiskGovernor (Shadow Only)
====================================================================
Verifies that:
1. Candidate triggers are ranked strictly by Fixed Liquidity Proxy (BTC > ETH > SOL > BNB).
2. Capacity limit strictly caps concurrent SHORTs at 2.
3. Aggregate initial risk cap (<= 2% Equity_MtM) cannot be breached.
4. Signals are strictly idempotent (duplicate signal_id rejected).
5. Fail-closed reconciliation works (rejects when status != 'OK').
6. Circuit Breaker lock works (rejects when active).
7. Zero order execution capability: The governor has NO Binance order calling capability.
8. Telemetry schema adheres strictly to specifications.
"""

import ast
import inspect
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from deploy_stage_a.portfolio_risk_governor import PortfolioRiskGovernor

class TestPortfolioRiskGovernor(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.state_file = Path(self.test_dir) / "governor_state.json"
        self.telemetry_file = Path(self.test_dir) / "governor_telemetry.jsonl"
        self.governor = PortfolioRiskGovernor(
            state_file=self.state_file,
            telemetry_file=self.telemetry_file
        )
        # For unit testing individual logic, set ready states explicitly
        self.governor.set_circuit_breaker(False)
        self.governor.set_reconciliation_status("OK")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_invariant_1_zero_order_execution_capability(self):
        """Proves that PortfolioRiskGovernor has NO imports or methods for Binance order execution."""
        # Check source code AST
        src_path = Path(__file__).parent / "portfolio_risk_governor.py"
        with open(src_path, "r") as f:
            tree = ast.parse(f.read())
            
        forbidden_terms = ["ccxt", "binance", "create_order", "atomic_market_entry", "cancel_order", "send_order"]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.lower(), forbidden_terms)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    self.assertNotIn(node.module.lower(), forbidden_terms)
            elif isinstance(node, ast.FunctionDef):
                self.assertNotIn(node.name.lower(), ["create_order", "place_order", "cancel_order"])

        # Check instance attributes
        self.assertFalse(hasattr(self.governor, "executor"))
        self.assertFalse(hasattr(self.governor, "client"))
        self.assertFalse(hasattr(self.governor, "api_key"))

    def test_invariant_2_fixed_liquidity_proxy_ranking(self):
        """Proves that simultaneous signals are ranked BTC > ETH > SOL > BNB."""
        candidates = [
            {"symbol": "SOLUSDT", "signal_id": "SOL_1", "candle_timestamp": "2026-11-21 00:00:00"},
            {"symbol": "BTCUSDT", "signal_id": "BTC_1", "candle_timestamp": "2026-11-21 00:00:00"},
            {"symbol": "BNBUSDT", "signal_id": "BNB_1", "candle_timestamp": "2026-11-21 00:00:00"},
            {"symbol": "ETHUSDT", "signal_id": "ETH_1", "candle_timestamp": "2026-11-21 00:00:00"}
        ]
        ranked = self.governor.rank_candidates(candidates)
        ordered_symbols = [c["symbol"] for c in ranked]
        self.assertEqual(ordered_symbols, ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"])

    def test_invariant_3_capacity_cap_max_two_shorts(self):
        """Proves that when 4 coins trigger simultaneously, only the top 2 are ACCEPTED, and 3rd/4th are REJECTED."""
        candidates = [
            {"symbol": "SOLUSDT", "signal_id": "SOL_1"},
            {"symbol": "BTCUSDT", "signal_id": "BTC_1"},
            {"symbol": "BNBUSDT", "signal_id": "BNB_1"},
            {"symbol": "ETHUSDT", "signal_id": "ETH_1"}
        ]
        results = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 00:00:00",
            candidates=candidates,
            wallet_balance=1000.0,
            unrealized_pnl=0.0
        )
        
        # Expect BTC accepted (priority 1), ETH accepted (priority 2)
        # SOL rejected (CAPACITY_EXCEEDED), BNB rejected (CAPACITY_EXCEEDED)
        res_by_sym = {r["symbol"]: r for r in results}
        
        self.assertEqual(res_by_sym["BTCUSDT"]["decision"], "ACCEPTED")
        self.assertEqual(res_by_sym["ETHUSDT"]["decision"], "ACCEPTED")
        self.assertEqual(res_by_sym["SOLUSDT"]["decision"], "REJECTED")
        self.assertEqual(res_by_sym["SOLUSDT"]["reject_reason"], "CAPACITY_EXCEEDED")
        self.assertEqual(res_by_sym["BNBUSDT"]["decision"], "REJECTED")
        self.assertEqual(res_by_sym["BNBUSDT"]["reject_reason"], "CAPACITY_EXCEEDED")
        
        self.assertEqual(len(self.governor.active_shadow_positions), 2)

    def test_invariant_4_aggregate_risk_budget_exhaustion(self):
        """Proves that if active risk already takes up budget, second trade is rejected if it breaches 2% cap."""
        # Manually register a position that already took $15 of risk on a $1000 equity (1.5% risk)
        self.governor.active_shadow_positions["BTCUSDT"] = {
            "signal_id": "BTC_0",
            "symbol": "BTCUSDT",
            "side": "SHORT",
            "allocated_risk_usd": 15.0
        }
        
        # New candidate ETH asks for 1% of $1000 = $10
        # Available budget is 2% * 1000 - 15 = $5. $5 < $10 => RISK_BUDGET_EXCEEDED!
        candidates = [{"symbol": "ETHUSDT", "signal_id": "ETH_1"}]
        results = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 04:00:00",
            candidates=candidates,
            wallet_balance=1000.0,
            unrealized_pnl=0.0
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["decision"], "REJECTED")
        self.assertEqual(results[0]["reject_reason"], "RISK_BUDGET_EXCEEDED")

    def test_invariant_5_duplicate_signal_idempotency(self):
        """Proves that resending the same signal_id is rejected as DUPLICATE_SIGNAL without consuming budget."""
        cand = [{"symbol": "BTCUSDT", "signal_id": "BTC_UNIQUE_1"}]
        res1 = self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", cand, 1000.0)
        self.assertEqual(res1[0]["decision"], "ACCEPTED")
        
        # Resend same signal
        res2 = self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", cand, 1000.0)
        self.assertEqual(res2[0]["decision"], "REJECTED")
        self.assertEqual(res2[0]["reject_reason"], "DUPLICATE_SIGNAL")

    def test_invariant_6_fail_closed_reconciliation(self):
        """Proves that if reconciliation status is UNCERTAIN, all signals are immediately rejected."""
        self.governor.set_reconciliation_status("UNCERTAIN")
        candidates = [{"symbol": "BTCUSDT", "signal_id": "BTC_RECON"}]
        results = self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", candidates, 1000.0)
        self.assertEqual(results[0]["decision"], "REJECTED")
        self.assertEqual(results[0]["reject_reason"], "RECONCILIATION_UNCERTAIN")

    def test_invariant_7_circuit_breaker_lock(self):
        """Proves that when Circuit Breaker is active (default), signals are rejected as CIRCUIT_BREAKER_LOCKED."""
        self.governor.set_circuit_breaker(True)
        candidates = [{"symbol": "BTCUSDT", "signal_id": "BTC_CB"}]
        results = self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", candidates, 1000.0)
        self.assertEqual(results[0]["decision"], "REJECTED")
        self.assertEqual(results[0]["reject_reason"], "CIRCUIT_BREAKER_LOCKED")

    def test_invariant_8_position_release_frees_capacity(self):
        """Proves that closing an active position frees capacity and risk budget."""
        # Admit 2 positions
        cand = [{"symbol": "BTCUSDT", "signal_id": "B1"}, {"symbol": "ETHUSDT", "signal_id": "E1"}]
        self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", cand, 1000.0)
        self.assertEqual(len(self.governor.active_shadow_positions), 2)
        
        # 3rd position rejected
        res_sol = self.governor.evaluate_candidate_batch("2026-11-21 04:00:00", [{"symbol": "SOLUSDT", "signal_id": "S1"}], 1000.0)
        self.assertEqual(res_sol[0]["decision"], "REJECTED")
        
        # Release BTC
        freed = self.governor.release_position("BTCUSDT")
        self.assertTrue(freed)
        self.assertEqual(len(self.governor.active_shadow_positions), 1)
        
        # Now SOL can be accepted!
        res_sol2 = self.governor.evaluate_candidate_batch("2026-11-21 08:00:00", [{"symbol": "SOLUSDT", "signal_id": "S2"}], 1000.0)
        self.assertEqual(res_sol2[0]["decision"], "ACCEPTED")

    def test_invariant_9_telemetry_schema_validation(self):
        """Proves that telemetry records contain all required fields with exact keys."""
        cand = [{"symbol": "BTCUSDT", "signal_id": "BTC_SCHEMA"}]
        self.governor.evaluate_candidate_batch("2026-11-21 00:00:00", cand, 1000.0)
        
        self.assertTrue(self.telemetry_file.exists())
        with open(self.telemetry_file, "r") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        
        required_fields = [
            "signal_id", "symbol", "candle_timestamp", "selection_priority",
            "desired_risk_usd", "active_risk_before", "active_risk_after",
            "equity_snapshot", "decision", "reject_reason", "policy_version"
        ]
        for fld in required_fields:
            self.assertIn(fld, rec)
        self.assertEqual(rec["decision"], "ACCEPTED")
        self.assertEqual(rec["policy_version"], "v1_shadow_fixed_liquidity_proxy")

if __name__ == "__main__":
    unittest.main()
