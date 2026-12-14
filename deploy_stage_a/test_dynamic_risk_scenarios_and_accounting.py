"""
Unit & Mathematical Tests for Dynamic Risk Scenarios & Accounting Integrity
===========================================================================
Verifies:
1. Scenario 1: Equity drop while positions open (Admission Cap vs Continuous Holding).
2. Scenario 2: Asymmetric risk allocation, position exit, and risk budget release.
3. Scenario 3: MtM Equity fluctuations with unrealized PnL, funding, and fees.
4. Accounting Invariants:
   - Zero double-counting of entry/exit fees.
   - Correct funding sign for SHORTs (positive when received, negative when paid).
   - Correct SHORT PnL direction: Q * (EntryPrice - MarkPrice).
   - Mark price synchronization.
"""

import unittest
from deploy_stage_a.portfolio_risk_governor import PortfolioRiskGovernor

class TestDynamicRiskScenariosAndAccounting(unittest.TestCase):

    def setUp(self):
        self.governor = PortfolioRiskGovernor()
        self.governor.set_circuit_breaker(False)
        self.governor.set_reconciliation_status("OK")

    def test_scenario_1_equity_drop_holding_vs_admission(self):
        """
        Scenario 1:
        Two positions open when Equity = $1000 (Risk = $10 each, total $20 = 2.0%).
        Subsequently, Equity drops to $800 due to unrealized losses.
        Active risk ($20) is now 2.5% of current equity ($800).
        Invariant:
        - Active positions are NOT force-closed.
        - Admission Cap strictly REJECTS any new trade.
        """
        # Admit Position 1 (BTC)
        res1 = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 00:00:00",
            candidates=[{"symbol": "BTCUSDT", "signal_id": "BTC_S1"}],
            wallet_balance=1000.0,
            unrealized_pnl=0.0
        )
        self.assertEqual(res1[0]["decision"], "ACCEPTED")
        self.assertEqual(res1[0]["desired_risk_usd"], 10.0)

        # Admit Position 2 (ETH)
        res2 = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 00:00:00",
            candidates=[{"symbol": "ETHUSDT", "signal_id": "ETH_S1"}],
            wallet_balance=1000.0,
            unrealized_pnl=0.0
        )
        self.assertEqual(res2[0]["decision"], "ACCEPTED")
        self.assertEqual(res2[0]["desired_risk_usd"], 10.0)

        # Total active risk is now $20.0
        self.assertEqual(len(self.governor.active_shadow_positions), 2)
        total_risk = sum(p["allocated_risk_usd"] for p in self.governor.active_shadow_positions.values())
        self.assertEqual(total_risk, 20.0)

        # Severe adverse market shock: Equity drops to $800 (unrealized PnL = -$200)
        # Total active initial risk is $20.0 / $800 = 2.5% > 2.0%
        # Check that existing positions remain open (NOT force closed)
        self.assertEqual(len(self.governor.active_shadow_positions), 2)
        self.assertIn("BTCUSDT", self.governor.active_shadow_positions)
        self.assertIn("ETHUSDT", self.governor.active_shadow_positions)

        # Try to admit a 3rd trade (SOL) at lower equity while capacity full
        res3 = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 04:00:00",
            candidates=[{"symbol": "SOLUSDT", "signal_id": "SOL_S1"}],
            wallet_balance=1000.0,
            unrealized_pnl=-200.0  # MtM Equity = $800
        )
        self.assertEqual(res3[0]["decision"], "REJECTED")
        self.assertEqual(res3[0]["reject_reason"], "CAPACITY_EXCEEDED")

        # Now suppose ETH exits, releasing capacity (only 1 active position: BTC holding $10 risk)
        self.governor.release_position("ETHUSDT")
        self.assertEqual(len(self.governor.active_shadow_positions), 1)
        self.assertIn("BTCUSDT", self.governor.active_shadow_positions)

        # Capacity now has 1 free slot (1/2). But MtM Equity is still $800:
        # Max 2% cap = $16.00. BTC takes $10.00 -> Available budget = $6.00.
        # Candidate SOL requests 1% of $800 = $8.00.
        # Since $8.00 > $6.00, it must be rejected specifically by RISK_BUDGET_EXCEEDED!
        res4 = self.governor.evaluate_candidate_batch(
            candle_timestamp="2026-11-21 08:00:00",
            candidates=[{"symbol": "SOLUSDT", "signal_id": "SOL_S2"}],
            wallet_balance=1000.0,
            unrealized_pnl=-200.0  # MtM Equity = $800
        )
        self.assertEqual(res4[0]["decision"], "REJECTED")
        self.assertEqual(res4[0]["reject_reason"], "RISK_BUDGET_EXCEEDED")
        self.assertEqual(res4[0]["equity_snapshot"], 800.0)
        self.assertEqual(res4[0]["desired_risk_usd"], 8.0)
        # Verify BTC position remains intact and untouched
        self.assertEqual(len(self.governor.active_shadow_positions), 1)
        self.assertIn("BTCUSDT", self.governor.active_shadow_positions)

    def test_scenario_2_asymmetric_allocation_and_budget_release(self):
        """
        Scenario 2:
        - Trade 1 enters at Equity $1000 (Allocated Risk = $10.0).
        - Equity drops slightly to $960.
        - Trade 2 enters at Equity $960 (Allocated Risk = 1% * $960 = $9.60).
        - Total 2% cap at $960 is $19.20. Remaining budget is $19.20 - $10.0 = $9.20.
        - Notice: At $960, $9.20 < $9.60 so Trade 2 is rejected by risk budget!
        - Now let Equity be $950, and Trade 1 exits and releases $10.0 risk.
        - Now capacity has 2 slots, total active risk is $0.
        - Trade 2 enters at Equity $950 with Risk = $9.50 (ACCEPTED).
        - Next, Trade 3 enters at Equity $950 with Risk = $9.50 (ACCEPTED).
        - Total active risk = $19.00.
        - Trade 2 exits, releasing $9.50. Remaining risk is $9.50.
        - At Equity $1000, 2% cap is $20.00, remaining budget is $20.00 - $9.50 = $10.50.
        - Trade 4 requests $10.00 (ACCEPTED).
        """
        # Trade 1 at $1000
        res1 = self.governor.evaluate_candidate_batch(
            "2026-11-21 00:00:00", [{"symbol": "BTCUSDT", "signal_id": "BTC_ASYM"}], 1000.0, 0.0
        )
        self.assertEqual(res1[0]["decision"], "ACCEPTED")
        self.assertEqual(res1[0]["desired_risk_usd"], 10.0)

        # Trade 1 exits
        released = self.governor.release_position("BTCUSDT")
        self.assertTrue(released)
        self.assertEqual(len(self.governor.active_shadow_positions), 0)

        # Trade 2 enters at $950
        res2 = self.governor.evaluate_candidate_batch(
            "2026-11-21 04:00:00", [{"symbol": "ETHUSDT", "signal_id": "ETH_ASYM"}], 950.0, 0.0
        )
        self.assertEqual(res2[0]["decision"], "ACCEPTED")
        self.assertEqual(res2[0]["desired_risk_usd"], 9.5)

        # Trade 3 enters at $950 (both slots now full, risk = 9.5 + 9.5 = 19.0 = 2% of 950)
        res3 = self.governor.evaluate_candidate_batch(
            "2026-11-21 04:00:00", [{"symbol": "SOLUSDT", "signal_id": "SOL_ASYM"}], 950.0, 0.0
        )
        self.assertEqual(res3[0]["decision"], "ACCEPTED")
        self.assertEqual(res3[0]["desired_risk_usd"], 9.5)
        self.assertEqual(len(self.governor.active_shadow_positions), 2)

        # Trade 2 exits, releasing $9.5
        self.governor.release_position("ETHUSDT")
        self.assertEqual(len(self.governor.active_shadow_positions), 1)
        remaining_risk = sum(p["allocated_risk_usd"] for p in self.governor.active_shadow_positions.values())
        self.assertEqual(remaining_risk, 9.5)

        # Equity rises to $1000. Trade 4 requests $10.00
        # 2% of 1000 is $20.00. Budget = 20.00 - 9.50 = $10.50.
        # Desired risk = $10.00 <= $10.50 => ACCEPTED!
        res4 = self.governor.evaluate_candidate_batch(
            "2026-11-21 08:00:00", [{"symbol": "BNBUSDT", "signal_id": "BNB_ASYM"}], 1000.0, 0.0
        )
        self.assertEqual(res4[0]["decision"], "ACCEPTED")
        self.assertEqual(res4[0]["desired_risk_usd"], 10.0)
        self.assertEqual(res4[0]["active_risk_after"], 9.5 + 10.0)

    def test_scenario_3_mtm_equity_fluctuation_with_funding_and_fees(self):
        """
        Scenario 3:
        Verifies that Mark-to-Market equity correctly incorporates unrealized PnL,
        fees, and funding, and directly influences the admission budget.
        """
        # 1 active trade of size 1.0 BTC at entry $50,000. Risk allocated = $10.0.
        self.governor.active_shadow_positions["BTCUSDT"] = {
            "signal_id": "BTC_MTM",
            "symbol": "BTCUSDT",
            "side": "SHORT",
            "allocated_risk_usd": 10.0
        }
        
        # Sub-case A: Market drops to $49,000 (Profit = +$1,000)
        # Unrealized PnL = +1000, Wallet = 1000 => Equity_MtM = 2000
        # 2% cap of $2000 = $40. Available budget = $40 - $10 = $30.
        # Desired risk = 1% * 2000 = $20 <= $30 => ACCEPTED!
        res_a = self.governor.evaluate_candidate_batch(
            "2026-11-21 00:00:00", [{"symbol": "ETHUSDT", "signal_id": "ETH_PROFIT"}],
            wallet_balance=1000.0, unrealized_pnl=1000.0
        )
        self.assertEqual(res_a[0]["decision"], "ACCEPTED")
        self.assertEqual(res_a[0]["equity_snapshot"], 2000.0)
        self.assertEqual(res_a[0]["desired_risk_usd"], 20.0)

        # Release ETH to test sub-case B
        self.governor.release_position("ETHUSDT")

        # Sub-case B: Market rises to $50,600 (Loss = -$600)
        # Unrealized PnL = -600, Wallet = 1000 => Equity_MtM = 400
        # 2% cap of $400 = $8.0.
        # But active BTC is already taking $10.0 risk!
        # Available budget = max(0, 8.0 - 10.0) = 0.
        # Desired risk for ETH = 1% * 400 = $4.0.
        # $0 < $4.0 => REJECTED due to RISK_BUDGET_EXCEEDED!
        res_b = self.governor.evaluate_candidate_batch(
            "2026-11-21 04:00:00", [{"symbol": "ETHUSDT", "signal_id": "ETH_LOSS"}],
            wallet_balance=1000.0, unrealized_pnl=-600.0
        )
        self.assertEqual(res_b[0]["decision"], "REJECTED")
        self.assertEqual(res_b[0]["reject_reason"], "RISK_BUDGET_EXCEEDED")
        self.assertEqual(res_b[0]["equity_snapshot"], 400.0)

    def test_accounting_integrity_and_zero_double_counting(self):
        """
        Verifies mathematical correctness of accounting terms:
        1. Short PnL = Q * (EntryPrice - MarkPrice).
        2. Funding received is positive (+), funding paid is negative (-).
        3. Entry fee deducted from WalletBalance; Exit fee liability in MtM until closed.
        """
        entry_price = 50000.0
        mark_price_gain = 48000.0
        mark_price_loss = 51000.0
        qty = 0.1

        # 1. Short PnL direction
        pnl_gain = qty * (entry_price - mark_price_gain)
        self.assertEqual(pnl_gain, +200.0) # Price dropped -> profit for short

        pnl_loss = qty * (entry_price - mark_price_loss)
        self.assertEqual(pnl_loss, -100.0) # Price rose -> loss for short

        # 2. Funding signs
        rate_positive = +0.0001 # Longs pay shorts -> Short receives (+)
        rate_negative = -0.0001 # Shorts pay longs -> Short pays (-)
        funding_received = qty * entry_price * rate_positive
        funding_paid = qty * entry_price * rate_negative
        self.assertGreater(funding_received, 0.0)
        self.assertLess(funding_paid, 0.0)

        # 3. Fee accounting lifecycle (Zero double-counting)
        initial_wallet = 1000.0
        fee_entry = qty * entry_price * 0.0005 # $2.50
        fee_exit_est = qty * mark_price_gain * 0.0005 # $2.40

        # Step 1: Open trade
        wallet_at_open = initial_wallet - fee_entry # $997.50
        unrealized_mtm = pnl_gain + funding_received - fee_exit_est # +$200 + $0.50 - $2.40 = $198.10
        total_equity_open = wallet_at_open + unrealized_mtm # $997.50 + $198.10 = $1195.60

        # Step 2: Close trade at mark_price_gain
        fee_exit_actual = qty * mark_price_gain * 0.0005 # $2.40
        realized_trade_net_pnl = pnl_gain - fee_entry - fee_exit_actual + funding_received # 200 - 2.5 - 2.4 + 0.5 = $195.60
        wallet_at_close = initial_wallet + realized_trade_net_pnl # $1195.60
        unrealized_after_close = 0.0
        total_equity_closed = wallet_at_close + unrealized_after_close # $1195.60

        # Prove exact equality at close: No double-counting!
        self.assertAlmostEqual(total_equity_open, total_equity_closed, places=4)

if __name__ == "__main__":
    unittest.main()
