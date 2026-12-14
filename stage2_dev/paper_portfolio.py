import json
import os
import shutil
import time
from pathlib import Path
from typing import Dict, Any, List, Optional
import pandas as pd


class DualPaperPortfolio:
    """
    Stage C: Dual Paper Portfolio Engine.
    Simultaneously tracks two independent paper portfolios on the exact same live signal feed:
      1. Portfolio Baseline: Takes EVERY Donchian 55 breakout (no AI filter).
      2. Portfolio AI-Filtered: Only executes trades where Ridge Predicted R >= +0.356025R.

    Calculates real-time NAV, cash balance, unrealized PnL, realized PnL,
    max drawdown, avoided losses, and net economic edge (alpha).
    """

    def __init__(
        self,
        initial_capital: float = 10000.0,
        risk_per_trade_pct: float = 0.01,
        taker_fee_rate: float = 0.0005,
        state_file: Optional[Path] = None
    ):
        self.initial_capital = initial_capital
        self.risk_per_trade_pct = risk_per_trade_pct
        self.taker_fee_rate = taker_fee_rate

        if state_file is None:
            state_file = Path(__file__).parent / "logs" / "paper_portfolio_state.json"
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

        # Baseline Portfolio State
        self.baseline = {
            "initial_capital": initial_capital,
            "cash": initial_capital,
            "equity": initial_capital,
            "realized_pnl": 0.0,
            "funding_pnl_usd": 0.0,
            "peak_equity": initial_capital,
            "max_drawdown_pct": 0.0,
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "active_positions": {},   # symbol -> {entry_time, entry_price, size, stop_loss, risk_usd}
            "trade_history": []
        }

        # AI-Filtered Portfolio State
        self.ai_filtered = {
            "initial_capital": initial_capital,
            "cash": initial_capital,
            "equity": initial_capital,
            "realized_pnl": 0.0,
            "funding_pnl_usd": 0.0,
            "peak_equity": initial_capital,
            "max_drawdown_pct": 0.0,
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "active_positions": {},   # symbol -> {entry_time, entry_price, size, stop_loss, risk_usd}
            "trade_history": []
        }

        # Comparative Analytics
        self.comparative_metrics = {
            "avoided_losses_usd": 0.0,      # Money saved by vetoing losers
            "opportunity_costs_usd": 0.0,   # Profits missed by vetoing winners
            "net_ai_edge_usd": 0.0,         # AI Portfolio Equity - Baseline Equity
            "equity_history": [],           # List of {timestamp, baseline_equity, ai_equity}
            "processed_funding_ids": [],    # Idempotency keys (tranId) for reconciled Binance funding
        }

        self._load_state()

    def _load_state(self):
        """Loads state from disk if exists."""
        if self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    data = json.load(f)
                    self.baseline = data.get("baseline", self.baseline)
                    self.ai_filtered = data.get("ai_filtered", self.ai_filtered)
                    self.comparative_metrics = data.get("comparative_metrics", self.comparative_metrics)
            except Exception as e:
                print(f"⚠️ [Paper Portfolio] Load state warning: {e}")

    def save_state(self):
        """Persists state atomically to disk (H-4)."""
        data = {
            "updated_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC"),
            "baseline": self.baseline,
            "ai_filtered": self.ai_filtered,
            "comparative_metrics": self.comparative_metrics
        }
        tmp_file = self.state_file.with_suffix(".tmp")
        bak_file = self.state_file.with_suffix(".bak")
        with open(tmp_file, "w") as f:
            json.dump(data, f, indent=2)
        if self.state_file.exists():
            shutil.copyfile(self.state_file, bak_file)
        os.replace(tmp_file, self.state_file)

    def _open_portfolio_position(
        self, portfolio: Dict[str, Any], symbol: str, side: str, timestamp: str,
        entry_price: float, dollar_risk_unit: float, ai_decision: str, predicted_r: float
    ):
        if symbol in portfolio["active_positions"]:
            return
        risk_budget = portfolio["equity"] * self.risk_per_trade_pct
        size = risk_budget / dollar_risk_unit if dollar_risk_unit > 0 else 0.0
        notional = size * entry_price
        entry_fee = notional * self.taker_fee_rate
        sl_price = (entry_price - dollar_risk_unit) if side == "LONG" else (entry_price + dollar_risk_unit)
        # Futures wallet accounting: only deduct entry fee; verify equity covers initial margin + fee (H-4)
        if size > 0 and portfolio["cash"] >= (notional * 0.2 + entry_fee):
            portfolio["cash"] -= entry_fee
            portfolio["active_positions"][symbol] = {
                "symbol": symbol,
                "side": side,
                "entry_time": timestamp,
                "entry_price": entry_price,
                "size": size,
                "stop_loss": sl_price,
                "dollar_risk": risk_budget,
                "entry_fee": entry_fee,
                "ai_decision": ai_decision,
                "predicted_r": predicted_r,
            }

    def _close_portfolio_position(
        self, portfolio: Dict[str, Any], symbol: str, exit_time: str, exit_price: float, exit_reason: str
    ) -> Optional[Dict[str, Any]]:
        if symbol not in portfolio["active_positions"]:
            return None
        pos = portfolio["active_positions"].pop(symbol)
        is_short = (pos.get("side") == "SHORT")
        gross_pnl = (pos["entry_price"] - exit_price) * pos["size"] if is_short else (exit_price - pos["entry_price"]) * pos["size"]
        exit_fee = pos["size"] * exit_price * self.taker_fee_rate
        net_pnl = gross_pnl - exit_fee - float(pos.get("entry_fee", 0.0))
        # cash already had entry_fee deducted at entry
        portfolio["cash"] += (gross_pnl - exit_fee)
        portfolio["realized_pnl"] += net_pnl
        portfolio["total_trades"] += 1
        if net_pnl > 0:
            portfolio["winning_trades"] += 1
        else:
            portfolio["losing_trades"] += 1
        trade_record = {
            **pos,
            "exit_time": exit_time,
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "exit_fee": exit_fee,
            "realized_pnl": net_pnl,
            "realized_r": net_pnl / pos["dollar_risk"] if pos["dollar_risk"] > 0 else 0.0,
        }
        portfolio["trade_history"].append(trade_record)
        return trade_record

    def on_breakout_signal(
        self,
        symbol: str,
        timestamp: str,
        entry_price: float,
        atr: float,
        ai_decision: str,
        predicted_r: float,
        side: str = "LONG"
    ):
        """Processes a newly detected Donchian 55 trigger across both portfolios (supports LONG & SHORT)."""
        dollar_risk_unit = 2.0 * atr if atr > 0 else entry_price * 0.03
        self._open_portfolio_position(self.baseline, symbol, side, timestamp, entry_price, dollar_risk_unit, ai_decision, predicted_r)
        if ai_decision == "PASS":
            self._open_portfolio_position(self.ai_filtered, symbol, side, timestamp, entry_price, dollar_risk_unit, ai_decision, predicted_r)
        self.update_mark_to_market({})
        self.save_state()

    def on_position_exit(
        self,
        symbol: str,
        exit_time: str,
        exit_price: float,
        exit_reason: str
    ):
        """Handles trade exit (Stop loss or channel trailing stop) across portfolios."""
        rec = self._close_portfolio_position(self.baseline, symbol, exit_time, exit_price, exit_reason)
        if rec and rec.get("ai_decision") == "VETO":
            if rec["realized_pnl"] < 0:
                self.comparative_metrics["avoided_losses_usd"] += abs(rec["realized_pnl"])
            else:
                self.comparative_metrics["opportunity_costs_usd"] += rec["realized_pnl"]
        self._close_portfolio_position(self.ai_filtered, symbol, exit_time, exit_price, exit_reason)
        self.update_mark_to_market({})
        self.save_state()

    def _update_portfolio_equity(self, portfolio: Dict[str, Any], current_prices: Dict[str, float]):
        unrealized_total = 0.0
        for sym, pos in portfolio["active_positions"].items():
            curr_p = current_prices.get(sym, pos["entry_price"])
            is_short = (pos.get("side") == "SHORT")
            gross_u = (pos["entry_price"] - curr_p) * pos["size"] if is_short else (curr_p - pos["entry_price"]) * pos["size"]
            exit_fee_liab = pos["size"] * curr_p * self.taker_fee_rate
            unrealized_total += gross_u - exit_fee_liab

        portfolio["equity"] = portfolio["cash"] + unrealized_total
        if portfolio["equity"] > portfolio["peak_equity"]:
            portfolio["peak_equity"] = portfolio["equity"]
        dd = (portfolio["peak_equity"] - portfolio["equity"]) / portfolio["peak_equity"] * 100
        portfolio["max_drawdown_pct"] = max(portfolio["max_drawdown_pct"], dd)

    def apply_funding_rate(self, symbol: str, funding_rate: float, mark_price: float):
        """
        Applies an 8H Futures funding settlement to active positions (H-4):
          - LONG pays notional * funding_rate when funding_rate > 0
          - SHORT receives notional * funding_rate when funding_rate > 0
        """
        for portfolio in (self.baseline, self.ai_filtered):
            pos = portfolio["active_positions"].get(symbol)
            if not pos:
                continue
            notional = float(pos["size"]) * float(mark_price)
            is_short = (pos.get("side") == "SHORT")
            delta = (notional * funding_rate) if is_short else (-notional * funding_rate)
            portfolio["cash"] += delta
            portfolio["realized_pnl"] += delta
            portfolio["funding_pnl_usd"] = portfolio.get("funding_pnl_usd", 0.0) + delta
        self.update_mark_to_market({symbol: mark_price})
        self.save_state()

    def reconcile_funding_events(self, events: List[Dict[str, Any]]) -> int:
        """
        Idempotently applies actual Binance FUNDING_FEE income events (keyed by tranId)
        so restart/reconciliation never double-counts or flips sign.
        """
        seen = set(self.comparative_metrics.setdefault("processed_funding_ids", []))
        applied = 0
        for ev in events:
            tid = str(ev.get("tranId", ""))
            if not tid or tid in seen:
                continue
            sym = ev.get("symbol", "")
            delta = float(ev.get("income", 0.0))
            for portfolio in (self.baseline, self.ai_filtered):
                if sym in portfolio["active_positions"]:
                    portfolio["cash"] += delta
                    portfolio["realized_pnl"] += delta
                    portfolio["funding_pnl_usd"] = portfolio.get("funding_pnl_usd", 0.0) + delta
            seen.add(tid)
            applied += 1
        self.comparative_metrics["processed_funding_ids"] = sorted(list(seen))[-500:]
        if applied > 0:
            self.update_mark_to_market({})
            self.save_state()
        return applied

    def update_mark_to_market(self, current_prices: Dict[str, float]):
        """Updates current equity, unrealized PnL, peak equity, and drawdown for both LONG & SHORT."""
        self._update_portfolio_equity(self.baseline, current_prices)
        self._update_portfolio_equity(self.ai_filtered, current_prices)

        # Net Edge
        self.comparative_metrics["net_ai_edge_usd"] = self.ai_filtered["equity"] - self.baseline["equity"]

        now_str = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M:%S")
        self.comparative_metrics["equity_history"].append({
            "timestamp": now_str,
            "baseline_equity": round(self.baseline["equity"], 2),
            "ai_filtered_equity": round(self.ai_filtered["equity"], 2)
        })
        # Keep last 200 points
        if len(self.comparative_metrics["equity_history"]) > 200:
            self.comparative_metrics["equity_history"] = self.comparative_metrics["equity_history"][-200:]
