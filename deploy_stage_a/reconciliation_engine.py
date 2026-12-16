import json
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
import pandas as pd

try:
    from state_io import atomic_write_json, state_lock
except ImportError:  # imported as package (deploy_stage_a.reconciliation_engine)
    from deploy_stage_a.state_io import atomic_write_json, state_lock


@dataclass
class ReconciliationReport:
    timestamp: str
    success: bool
    status: str  # "CLEAN_SYNCHRONIZED", "ISSUES_HEALED", "CIRCUIT_BREAKER_HALTED"
    trading_permitted: bool
    local_trades_count: int
    exchange_positions_count: int
    active_stops_count: int
    issues_detected: List[str] = field(default_factory=list)
    actions_taken: List[str] = field(default_factory=list)
    synced_trades: Dict[str, Any] = field(default_factory=dict)


class ReconciliationEngine:
    """
    Production-grade Position Reconciliation & Failure Recovery Engine.
    Ensures exchange truth strictly supersedes local JSON state:
      1. Reads local state from live_runner_state.json.
      2. Queries actual open positions from Binance (/fapi/v2/positionRisk or mock).
      3. Queries active open orders (/fapi/v1/openOrders).
      4. Triangulates positions against protective stop loss orders.
      5. Automatically heals:
         - Missing Stop Loss on open position -> Places native STOP_MARKET immediately.
         - Position closed while daemon offline -> Cleans up local state, logs outcome.
         - Orphaned exchange position -> Adopts trade and places protective stop.
         - Quantity mismatch -> Synchronizes local size to exchange reality.
      6. Triggers Circuit Breaker if exchange API is unreachable or corrupted.
    """

    def __init__(
        self,
        executor: Any,
        state_file: Optional[Path] = None,
        paper_portfolio: Optional[Any] = None,
        alert_fn: Optional[Callable[[str], bool]] = None
    ):
        self.executor = executor
        if state_file is None:
            state_file = Path(__file__).parent / "logs" / "live_runner_state.json"
        self.state_file = state_file
        self.paper_portfolio = paper_portfolio
        self.alert_fn = alert_fn
        self.last_report: Optional[ReconciliationReport] = None

    @staticmethod
    def _is_exchange_trade(trade: Dict[str, Any]) -> bool:
        """False only for trades known to have no exchange position: AI-VETO shadow trades and
        trades already emergency-closed. Anything else is assumed to be on the exchange."""
        return trade.get("ai_decision") != "VETO" and not trade.get("emergency_closed")

    def reconcile(self) -> ReconciliationReport:
        # Hold the state-file lock for the whole read -> exchange -> write cycle so the
        # dashboard / manual orders cannot modify state mid-reconciliation.
        with state_lock(self.state_file):
            return self._reconcile_locked()

    def _reconcile_locked(self) -> ReconciliationReport:
        """
        Executes full 5-stage reconciliation routine before allowing daemon to trade.
        """
        now_str = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC")
        issues: List[str] = []
        actions: List[str] = []
        # Any entry here means an open position may be unprotected or local state is
        # untrustworthy -> new trading must stay locked (fail-closed).
        critical_failures: List[str] = []

        # 1. Load Local State
        local_trades: Dict[str, Dict[str, Any]] = {}
        processed_signals: List[str] = []
        if self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    data = json.load(f)
                    local_trades = data.get("active_trades", {})
                    processed_signals = data.get("processed_signals", [])
            except Exception as e:
                msg = f"CRITICAL: Failed to read local state JSON: {e}"
                issues.append(msg)
                critical_failures.append(msg)

        # 2. Query Exchange State
        try:
            exchange_positions = self.executor.get_exchange_positions()
            open_orders = self.executor.get_open_orders()
        except Exception as e:
            err_msg = f"CRITICAL: Failed to query Binance Exchange state: {e}"
            if "-2015" in str(e):
                err_msg += (
                    " | Note: Binance code -2015 indicates invalid API key for the target market. "
                    "If running FUTURES TESTNET, use keys from https://testnet.binancefuture.com (not Spot testnet). "
                    "Or set BINANCE_MODE=DRY_RUN in .env to use the local exchange simulator."
                )
            issues.append(err_msg)
            report = ReconciliationReport(
                timestamp=now_str,
                success=False,
                status="CIRCUIT_BREAKER_HALTED",
                trading_permitted=False,
                local_trades_count=len(local_trades),
                exchange_positions_count=0,
                active_stops_count=0,
                issues_detected=issues,
                actions_taken=["CIRCUIT BREAKER TRIGGERED: Trading halted due to API error."]
            )
            self._send_alert(f"🚨 <b>[CIRCUIT BREAKER TRIGGERED]</b>\nReconciliation API connection failed: {e}\nTrading is locked!")
            self.last_report = report
            return report

        # Index active stop orders by symbol and side
        active_stops: Dict[str, List[Dict[str, Any]]] = {}
        for ord_info in open_orders:
            sym = ord_info.get("symbol")
            o_type = str(ord_info.get("type") or "")
            if "STOP" in o_type:
                active_stops.setdefault(sym, []).append(ord_info)

        total_active_stops = sum(len(v) for v in active_stops.values())
        synced_trades = dict(local_trades)

        # 3. Check Local Trades against Exchange Positions
        # Scenario A & B: Local trade exists
        keys_to_remove = []
        for trade_key, trade in list(local_trades.items()):
            if not self._is_exchange_trade(trade):
                # Shadow-only (AI VETO) trades never had an exchange position; they are closed by
                # the runner's own exit logic and must not be retired as "offline exits".
                continue
            symbol = trade.get("asset")
            side = trade.get("side")
            local_qty = float(trade.get("size", 0.0))
            ex_pos = exchange_positions.get(symbol)

            # Scenario B: Position is 0 or missing on exchange -> Position exited while offline!
            if not ex_pos or abs(ex_pos.get("amount", 0.0)) <= 1e-6:
                issue_text = f"Offline Exit: Local active trade {trade_key} ({side} {local_qty} {symbol}) is 0 on Exchange."
                issues.append(issue_text)
                keys_to_remove.append(trade_key)
                action_text = f"Retiring offline-closed trade {trade_key} from local state."
                actions.append(action_text)

                # Cancel any dangling stop orders on exchange for this symbol
                sym_stops = active_stops.get(symbol, [])
                for dangling in sym_stops:
                    self.executor.cancel_order(symbol, dangling["orderId"])
                    actions.append(f"Cancelled dangling stop order {dangling['orderId']} for {symbol}.")

                # Notify paper portfolio if present
                if self.paper_portfolio:
                    try:
                        entry_p = trade.get("entry_price", 0.0)
                        sl_p = trade.get("stop_loss", entry_p)
                        self.paper_portfolio.on_position_exit(
                            symbol=symbol,
                            exit_time=now_str,
                            exit_price=sl_p,
                            exit_reason="OFFLINE_STOP_OR_MANUAL_EXIT"
                        )
                    except Exception as pe:
                        issues.append(f"Paper portfolio sync error: {pe}")
                continue

            # Check directional match
            ex_side = ex_pos.get("side")
            ex_amount = abs(ex_pos.get("amount", 0.0))
            if ex_side != side:
                issues.append(f"Direction Mismatch on {symbol}: Local={side}, Exchange={ex_side}!")
                # Adopt exchange side
                trade["side"] = ex_side
                actions.append(f"Corrected direction on {trade_key} to {ex_side}.")

            # Scenario E: Quantity mismatch
            if abs(ex_amount - local_qty) > 1e-4:
                issues.append(f"Quantity Mismatch on {symbol}: Local={local_qty}, Exchange={ex_amount}.")
                trade["size"] = ex_amount
                actions.append(f"Synchronized quantity of {trade_key} from {local_qty} to {ex_amount}.")

            # Scenario C: Verify Protective Stop Loss Exists on Exchange
            sym_stops = active_stops.get(symbol, [])
            valid_stop_found = False
            for s_ord in sym_stops:
                expected_stop_side = "SELL" if side == "LONG" else "BUY"
                if s_ord.get("side") == expected_stop_side and s_ord.get("status") in ["NEW", "UNTRIGGERED"]:
                    valid_stop_found = True
                    trade["sl_order_id"] = s_ord.get("orderId")
                    trade["stop_loss"] = float(s_ord.get("stopPrice", trade.get("stop_loss", 0.0)))
                    break

            if not valid_stop_found:
                issue_text = f"MISSING STOP LOSS on Exchange for active {side} {symbol} position!"
                issues.append(issue_text)
                # Auto-heal: submit native STOP_MARKET immediately
                sl_price = float(trade.get("stop_loss", 0.0))
                if sl_price <= 0:
                    sl_dist = float(trade.get("price_risk_distance", trade.get("entry_price", 100) * 0.03))
                    sl_price = (trade["entry_price"] - sl_dist) if side == "LONG" else (trade["entry_price"] + sl_dist)

                heal_res = self.executor.place_native_stop_loss(
                    symbol=symbol,
                    side=side,
                    quantity=ex_amount,
                    stop_price=sl_price,
                    position_side=side if self.executor.get_position_mode() == "HEDGE" else None
                )
                if heal_res.get("status") in ["NEW", "FILLED", "UNTRIGGERED"]:
                    new_sl_id = heal_res.get("orderId")
                    trade["sl_order_id"] = new_sl_id
                    trade["stop_loss"] = sl_price
                    actions.append(f"AUTO-HEALED: Placed native STOP_MARKET for {symbol} at ${sl_price:.2f} (OrderID: {new_sl_id}).")
                else:
                    action_err = f"CRITICAL: Failed to auto-heal missing stop loss on {symbol}: {heal_res}"
                    actions.append(action_err)
                    issues.append(action_err)
                    critical_failures.append(action_err)

        # Remove retired offline trades
        for rk in keys_to_remove:
            synced_trades.pop(rk, None)

        # 4. Check for Orphaned Exchange Positions (Scenario D)
        # Position exists on exchange, but not in local state
        for ex_sym, ex_pos in exchange_positions.items():
            ex_amount = abs(ex_pos.get("amount", 0.0))
            if ex_amount <= 1e-6:
                continue

            already_tracked = any(
                t.get("asset") == ex_sym and self._is_exchange_trade(t) for t in synced_trades.values()
            )
            if not already_tracked:
                ex_side = ex_pos.get("side", "LONG")
                issue_text = f"Orphan Position Detected: {ex_sym} has {ex_side} {ex_amount} on Exchange but not in local state."
                issues.append(issue_text)

                # Check if it has a stop loss
                # Only a stop on the closing side protects this position; a leftover stop from an
                # earlier opposite position must not be adopted as its protection.
                expected_stop_side = "SELL" if ex_side == "LONG" else "BUY"
                sym_stops = [s for s in active_stops.get(ex_sym, [])
                             if s.get("side") == expected_stop_side
                             and s.get("status") in ["NEW", "UNTRIGGERED"]]
                sl_p = float(sym_stops[0].get("stopPrice")) if sym_stops else float(ex_pos.get("entry_price", 1.0)) * (0.97 if ex_side == "LONG" else 1.03)
                sl_id = sym_stops[0].get("orderId") if sym_stops else None

                if not sym_stops:
                    heal_res = self.executor.place_native_stop_loss(
                        symbol=ex_sym,
                        side=ex_side,
                        quantity=ex_amount,
                        stop_price=sl_p,
                        position_side=ex_side if self.executor.get_position_mode() == "HEDGE" else None
                    )
                    if heal_res.get("status") in ["NEW", "FILLED", "UNTRIGGERED"]:
                        sl_id = heal_res.get("orderId")
                        actions.append(f"AUTO-HEALED: Attached protective stop for orphan {ex_sym} at ${sl_p:.2f}.")
                    else:
                        sl_id = None
                        action_err = f"CRITICAL: Failed to attach protective stop for orphan {ex_sym}: {heal_res}"
                        actions.append(action_err)
                        issues.append(action_err)
                        critical_failures.append(action_err)

                orphan_key = f"{ex_sym}_adopted_{int(time.time())}"
                synced_trades[orphan_key] = {
                    "breakout_id": orphan_key,
                    "asset": ex_sym,
                    "side": ex_side,
                    "timeframe": "manual_or_external",
                    "entry_time": now_str,
                    "entry_price": float(ex_pos.get("entry_price", 0.0)),
                    "stop_loss": sl_p,
                    "initial_stop_loss": sl_p,
                    "size": ex_amount,
                    "sl_order_id": sl_id,
                    "ai_decision": "PASS",
                    "is_adopted_orphan": True
                }
                actions.append(f"Adopted orphan exchange position {ex_sym} into tracked active trades.")

        # 5. Persist Synchronized State
        try:
            atomic_write_json(self.state_file, {
                "active_trades": synced_trades,
                "processed_signals": processed_signals,
                "reconciliation_meta": {
                    "last_reconciled": now_str,
                    "status": "CLEAN" if not issues else ("UNSAFE" if critical_failures else "HEALED"),
                    "issues_count": len(issues),
                    "actions_count": len(actions)
                }
            })
        except Exception as se:
            msg = f"CRITICAL: Failed to persist reconciled state: {se}"
            issues.append(msg)
            critical_failures.append(msg)

        # Final Status
        if critical_failures:
            status = "UNSAFE_TRADING_LOCKED"
        elif issues:
            status = "ISSUES_HEALED"
        else:
            status = "CLEAN_SYNCHRONIZED"
        trading_permitted = not critical_failures

        report = ReconciliationReport(
            timestamp=now_str,
            success=not critical_failures,
            status=status,
            trading_permitted=trading_permitted,
            local_trades_count=len(synced_trades),
            exchange_positions_count=len([p for p in exchange_positions.values() if abs(p.get("amount", 0.0)) > 1e-6]),
            active_stops_count=total_active_stops,
            issues_detected=issues,
            actions_taken=actions,
            synced_trades=synced_trades
        )
        self.last_report = report

        if issues:
            print(f"\n🔄 [RECONCILIATION COMPLETED: {status}]")
            for iss in issues:
                print(f"   ⚠️ Issue: {iss}")
            for act in actions:
                print(f"   ✅ Action: {act}")
            self._send_alert(
                f"🔄 <b>[POSITION RECONCILIATION HEALED]</b>\n"
                f"• Status: <code>{status}</code>\n"
                f"• Active Positions: <code>{report.exchange_positions_count}</code>\n"
                f"• Healed Actions: {len(actions)}\n"
                f"• Trading Permitted: <b>{trading_permitted}</b>"
            )
        else:
            print(f"✅ [RECONCILIATION CLEAN] Exchange truth perfectly matches local state ({len(synced_trades)} active trades).")

        return report

    def _send_alert(self, msg: str):
        if self.alert_fn:
            try:
                self.alert_fn(msg)
            except Exception as e:
                print(f"Reconciliation alert send failed: {e}")
