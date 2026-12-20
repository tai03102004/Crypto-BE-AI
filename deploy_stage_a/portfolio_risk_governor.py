"""
Portfolio Risk Governor (Shadow Only)
=====================================
Governs multi-asset portfolio admission, capacity caps, and aggregate risk constraints
under Policy B (Candidate configuration for Shadow Telemetry).

STRICT SAFETY CONSTRAINTS:
1. Zero Order Execution: This class CANNOT create, modify, or cancel orders on Binance.
   It contains no exchange clients, API keys, or network execution code.
2. Capacity Invariant: Max concurrent SHORT positions <= 2.
3. Risk Budget Invariant: Sum of initial dollar risk across all active SHORTs <= 2.0% * Equity_MtM.
4. Selection Rule: Fixed Liquidity Proxy (BTC > ETH > SOL > BNB).
5. Fail-Closed: Rejects signals if reconciliation is uncertain or Circuit Breaker is active.
"""

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger("PortfolioRiskGovernor")

class PortfolioRiskGovernor:
    POLICY_VERSION = "v1_shadow_fixed_liquidity_proxy"
    MAX_CONCURRENT_SHORTS = 2
    MAX_AGGREGATE_RISK_PCT = 0.02
    PER_TRADE_RISK_PCT = 0.01

    # Fixed Liquidity Proxy Ranking (Higher number = higher priority)
    ASSET_PRIORITY = {
        "BTCUSDT": 4,
        "ETHUSDT": 3,
        "SOLUSDT": 2,
        "BNBUSDT": 1
    }

    def __init__(self, state_file: Optional[Path] = None, telemetry_file: Optional[Path] = None):
        self.lock = threading.Lock()
        self.state_file = state_file
        self.telemetry_file = telemetry_file
        
        # In-memory tracking
        self.processed_signal_ids: set = set()
        self.active_shadow_positions: Dict[str, Dict[str, Any]] = {}
        self.reconciliation_status: str = "INITIALIZING" # "OK", "UNCERTAIN", "MISMATCH"
        self.circuit_breaker_active: bool = True  # Default SAFE: LOCKED
        
        if self.state_file and self.state_file.exists():
            self._load_state()

    def set_circuit_breaker(self, active: bool) -> None:
        """Updates circuit breaker status (thread-safe)."""
        with self.lock:
            self.circuit_breaker_active = active

    def set_reconciliation_status(self, status: str) -> None:
        """Updates reconciliation status (thread-safe)."""
        with self.lock:
            self.reconciliation_status = status

    def sync_exchange_positions(self, open_positions: List[Dict[str, Any]]) -> None:
        """
        Synchronizes governor with actual verified exchange positions during reconciliation.
        Fail-closed: If exchange has positions, they consume capacity immediately.
        """
        with self.lock:
            synced = {}
            for p in open_positions:
                pos_id = p.get("symbol", p.get("position_id", "unknown"))
                synced[pos_id] = {
                    "symbol": p.get("symbol"),
                    "side": p.get("side", "SHORT"),
                    "allocated_risk_usd": float(p.get("allocated_risk_usd", 10.0)),
                    "entry_price": float(p.get("entry_price", 0.0)),
                    "size": float(p.get("size", 0.0)),
                    "entry_time": p.get("entry_time", str(datetime.now(timezone.utc)))
                }
            self.active_shadow_positions = synced
            self.reconciliation_status = "OK"
            self._save_state()

    def rank_candidates(self, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Ranks candidate triggers strictly by causal Fixed Liquidity Proxy:
        BTCUSDT > ETHUSDT > SOLUSDT > BNBUSDT.
        Ties on same asset resolved deterministically by candle_timestamp.
        """
        return sorted(
            candidates,
            key=lambda c: (
                self.ASSET_PRIORITY.get(c.get("symbol", ""), 0),
                c.get("candle_timestamp", "")
            ),
            reverse=True
        )

    def evaluate_candidate_batch(
        self,
        candle_timestamp: str,
        candidates: List[Dict[str, Any]],
        wallet_balance: float,
        unrealized_pnl: float = 0.0
    ) -> List[Dict[str, Any]]:
        """
        Atomic batch evaluation of all breakout candidates occurring at candle_timestamp.
        Guarantees that priority ranking is respected and aggregate caps cannot be breached.
        """
        with self.lock:
            results = []
            ranked = self.rank_candidates(candidates)
            
            # Compute Mark-to-Market Equity
            equity_mtm = max(10.0, wallet_balance + unrealized_pnl)
            
            for rank_idx, cand in enumerate(ranked):
                sig_id = cand.get("signal_id", f"{cand.get('symbol')}_{candle_timestamp}")
                symbol = cand.get("symbol", "UNKNOWN")
                
                # Active risk before this decision
                active_risk_before = sum(
                    p["allocated_risk_usd"] for p in self.active_shadow_positions.values()
                    if p.get("side") == "SHORT"
                )
                active_count_before = len([
                    p for p in self.active_shadow_positions.values()
                    if p.get("side") == "SHORT"
                ])
                
                desired_risk = self.PER_TRADE_RISK_PCT * equity_mtm
                
                # 1. Check Circuit Breaker
                if self.circuit_breaker_active:
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="CIRCUIT_BREAKER_LOCKED"
                    )
                    results.append(telemetry)
                    continue

                # 2. Check Reconciliation Status (Fail-Closed)
                if self.reconciliation_status != "OK":
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="RECONCILIATION_UNCERTAIN"
                    )
                    results.append(telemetry)
                    continue

                # 3. Check Idempotency / Duplicate
                if sig_id in self.processed_signal_ids:
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="DUPLICATE_SIGNAL"
                    )
                    results.append(telemetry)
                    continue

                # 4. Check Asset already in position
                if symbol in self.active_shadow_positions:
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="CAPACITY_EXCEEDED"
                    )
                    results.append(telemetry)
                    continue

                # 5. Check Maximum Capacity (Max 2 SHORTs)
                if active_count_before >= self.MAX_CONCURRENT_SHORTS:
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="CAPACITY_EXCEEDED"
                    )
                    results.append(telemetry)
                    continue

                # 6. Check Aggregate Risk Cap (<= 2% Equity)
                max_allowed_risk = self.MAX_AGGREGATE_RISK_PCT * equity_mtm
                available_budget = max(0.0, max_allowed_risk - active_risk_before)
                if available_budget < desired_risk * 0.99: # 1% numerical tolerance
                    telemetry = self._build_telemetry(
                        sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                        desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_before,
                        equity=equity_mtm, decision="REJECTED", reason="RISK_BUDGET_EXCEEDED"
                    )
                    results.append(telemetry)
                    continue

                # --- ADMITTED (SHADOW ONLY) ---
                self.processed_signal_ids.add(sig_id)
                active_risk_after = active_risk_before + desired_risk
                
                # Register in active shadow positions
                self.active_shadow_positions[symbol] = {
                    "signal_id": sig_id,
                    "symbol": symbol,
                    "side": "SHORT",
                    "candle_timestamp": candle_timestamp,
                    "allocated_risk_usd": desired_risk,
                    "equity_at_entry": equity_mtm
                }
                
                telemetry = self._build_telemetry(
                    sig_id=sig_id, symbol=symbol, ts=candle_timestamp, priority=rank_idx + 1,
                    desired_risk=desired_risk, risk_before=active_risk_before, risk_after=active_risk_after,
                    equity=equity_mtm, decision="ACCEPTED", reason="NONE"
                )
                results.append(telemetry)

            self._save_state()
            self._log_telemetry(results)
            return results

    def release_position(self, symbol: str) -> bool:
        """Releases an active shadow position when it closes, freeing capacity and risk budget."""
        with self.lock:
            if symbol in self.active_shadow_positions:
                del self.active_shadow_positions[symbol]
                self._save_state()
                return True
            return False

    def _build_telemetry(
        self, sig_id: str, symbol: str, ts: str, priority: int,
        desired_risk: float, risk_before: float, risk_after: float,
        equity: float, decision: str, reason: str
    ) -> Dict[str, Any]:
        return {
            "signal_id": sig_id,
            "symbol": symbol,
            "candle_timestamp": ts,
            "selection_priority": priority,
            "desired_risk_usd": round(desired_risk, 4),
            "active_risk_before": round(risk_before, 4),
            "active_risk_after": round(risk_after, 4),
            "equity_snapshot": round(equity, 4),
            "decision": decision,
            "reject_reason": reason,
            "policy_version": self.POLICY_VERSION,
            "active_positions_count": len(self.active_shadow_positions)
        }

    def _log_telemetry(self, records: List[Dict[str, Any]]) -> None:
        if self.telemetry_file:
            try:
                self.telemetry_file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.telemetry_file, "a") as f:
                    for r in records:
                        f.write(json.dumps(r) + "\n")
            except Exception as e:
                logger.error(f"Failed to append to telemetry log: {e}")

    def _save_state(self) -> None:
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self.state_file.with_suffix(".tmp")
            bak_file = self.state_file.with_suffix(".bak")

            state = {
                "processed_signal_ids": list(self.processed_signal_ids),
                "active_shadow_positions": self.active_shadow_positions,
                "reconciliation_status": self.reconciliation_status,
                "updated_at": str(datetime.now(timezone.utc))
            }
            # Write to temporary file first
            with open(tmp_file, "w") as f:
                json.dump(state, f, indent=2)

            # Rotate current file to .bak before replacing
            if self.state_file.exists():
                import shutil
                shutil.copy2(self.state_file, bak_file)

            # Atomic replace
            tmp_file.replace(self.state_file)
        except Exception as e:
            logger.error(f"Failed to atomically save governor state: {e}")

    def _load_state(self) -> None:
        """
        Loads governor state with backup fallback and fail-closed safety.
        CRITICAL INVARIANT: Never resets to empty state on corruption!
        If both main state and backup are unreadable, sets reconciliation_status = 'UNCERTAIN' (FAIL-CLOSED).
        """
        bak_file = self.state_file.with_suffix(".bak") if self.state_file else None
        
        # 1. Try loading primary state file
        if self.state_file and self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    state = json.load(f)
                    self.processed_signal_ids = set(state.get("processed_signal_ids", []))
                    self.active_shadow_positions = state.get("active_shadow_positions", {})
                    self.reconciliation_status = state.get("reconciliation_status", "INITIALIZING")
                    logger.info(f"Loaded primary governor state: {len(self.active_shadow_positions)} active position(s)")
                    return
            except Exception as e:
                logger.error(f"Primary state file corrupted ({self.state_file}): {e}. Attempting recovery from backup...")

        # 2. Try loading backup state file (.bak)
        if bak_file and bak_file.exists():
            try:
                with open(bak_file, "r") as f:
                    state = json.load(f)
                    self.processed_signal_ids = set(state.get("processed_signal_ids", []))
                    self.active_shadow_positions = state.get("active_shadow_positions", {})
                    self.reconciliation_status = state.get("reconciliation_status", "INITIALIZING")
                    logger.warning(f"Recovered governor state from backup (.bak): {len(self.active_shadow_positions)} active position(s)")
                    return
            except Exception as e_bak:
                logger.critical(f"Backup state file also corrupted ({bak_file}): {e_bak}")

        # 3. Both failed: FAIL-CLOSED (State Amnesia Prevention)
        logger.critical(
            "STATE AMNESIA PREVENTED: Cannot verify past state from primary or backup! "
            "Setting reconciliation_status='UNCERTAIN'. REJECTING ALL SIGNALS UNTIL RECONCILED."
        )
        self.reconciliation_status = "UNCERTAIN"
