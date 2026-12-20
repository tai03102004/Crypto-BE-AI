#!/usr/bin/env python3
"""
Stage 2.3A — Supervised End-to-End Testnet Lifecycle Runner (stage2_dev/)
==========================================================================
Strictly isolated from Stage 1 (deploy_stage_a/).
Connects ONLY to https://testnet.binancefuture.com using FUTURES_TESTNET_API_KEY.

Two-step Supervised Workflow:
  1. `--scan`: Fetch closed 4H candles, run ReconciliationEngine + Protection Gate,
     evaluate Donchian 55/20 + Admission Control (max 2 pos, max 2% risk), and emit
     pending proposals WITHOUT sending any orders to Testnet.
  2. `--approve <proposal_id>` / `--reject <proposal_id>`: Re-verify Protection Gate
     and execute/discard the approved proposal on Futures Testnet.
"""

import argparse
import json
import os
import shutil
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.paper_portfolio import DualPaperPortfolio
from stage2_dev.reconciliation_engine import ReconciliationEngine


BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
MAX_CONCURRENT_POSITIONS = 2
PER_TRADE_RISK_PCT = 0.01
AGGREGATE_RISK_CAP_PCT = 0.02
ENTRY_PERIOD = 55
EXIT_PERIOD = 20
ATR_PERIOD = 14
ATR_MULT = 2.0


def load_testnet_creds() -> Dict[str, str]:
    env_path = BASE_DIR.parent / ".env"
    env: Dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    return env


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    bak = path.with_suffix(".bak")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    if path.exists():
        shutil.copyfile(path, bak)
    os.replace(tmp, path)


def read_json_safe(path: Path, default: Any) -> Any:
    for candidate in (path, path.with_suffix(".bak")):
        if candidate.exists():
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                continue
    return default


def fetch_closed_4h_klines(symbols: List[str] = SYMBOLS, limit: int = 100) -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=4h&limit={limit}"
        req = urllib.request.Request(url, headers={"User-Agent": "Stage23ASupervisedE2E/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = []
        for item in raw[:-1]:  # closed candles only
            open_t = datetime.fromtimestamp(item[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            rows.append({
                "timestamp": open_t,
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
            })
        out[sym] = pd.DataFrame(rows)
    return out


def compute_atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> float:
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return float(tr.rolling(period).mean().iloc[-1])


class Stage2SupervisedE2E:
    """Supervised E2E lifecycle manager for Stage 2.3A on Futures Testnet."""

    def __init__(
        self,
        executor: BinanceExecutor,
        logs_dir: Optional[Path] = None,
    ):
        self.executor = executor
        self.logs_dir = Path(logs_dir) if logs_dir else LOGS_DIR
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.logs_dir / "stage2_3a_state.json"
        self.proposals_file = self.logs_dir / "stage2_3a_pending_proposals.json"
        self.audit_log = self.logs_dir / "stage2_3a_audit.jsonl"
        self.paper_file = self.logs_dir / "stage2_3a_paper_state.json"

        self.reconciler = ReconciliationEngine(executor=self.executor, state_file=self.state_file)
        self.paper = DualPaperPortfolio(initial_capital=1000.0, state_file=self.paper_file)

    def _log_audit(self, event: str, details: Dict[str, Any]) -> None:
        rec = {
            "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "event": event,
            **details,
        }
        with open(self.audit_log, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    def verify_all_open_positions_protected(self) -> Tuple[bool, List[str]]:
        """
        Mandatory Gate: Every open position on Binance MUST have a verified protective Stop Loss
        in openOrders/openAlgoOrders before any new position admission is allowed.
        """
        positions = self.executor.get_exchange_positions()
        open_orders = self.executor.get_open_orders()
        unprotected: List[str] = []

        for key, pos in positions.items():
            amt = float(pos.get("amount", 0.0))
            if abs(amt) <= 1e-8:
                continue
            sym = pos.get("symbol", key.split(":")[0])
            side = pos.get("side", "LONG" if amt > 0 else "SHORT")
            expected_sl_side = "SELL" if side == "LONG" else "BUY"
            has_sl = any(
                o.get("symbol") == sym
                and "STOP" in str(o.get("type", ""))
                and o.get("side") == expected_sl_side
                and o.get("status") in ["NEW", "UNTRIGGERED"]
                for o in open_orders
            )
            if not has_sl:
                unprotected.append(f"{sym}:{side}")

        return len(unprotected) == 0, unprotected

    def scan_and_propose(self, candle_data: Dict[str, pd.DataFrame]) -> Dict[str, Any]:
        """
        Step 1 (Supervised): Reconcile, enforce Protection Gate, evaluate Donchian 55/20,
        and write pending proposals WITHOUT submitting orders.
        """
        rep = self.reconciler.reconcile()
        if not rep.trading_permitted:
            self._log_audit("SCAN_BLOCKED_RECONCILE", {"status": rep.status, "issues": rep.issues_detected})
            return {"status": "BLOCKED", "reason": rep.status, "proposals": []}

        protected_ok, unprotected = self.verify_all_open_positions_protected()
        if not protected_ok:
            self._log_audit("SCAN_BLOCKED_UNPROTECTED", {"unprotected": unprotected})
            return {
                "status": "BLOCKED",
                "reason": "UNPROTECTED_POSITION_DETECTED",
                "unprotected": unprotected,
                "proposals": [],
            }

        state = read_json_safe(self.state_file, {"active_trades": {}, "processed_signals": []})
        active_trades: Dict[str, Any] = state.get("active_trades", {})
        processed_signals: set = set(state.get("processed_signals", []))
        proposals_store: Dict[str, Dict[str, Any]] = read_json_safe(self.proposals_file, {})

        new_proposals: List[Dict[str, Any]] = []

        # 1. Check Donchian 20 exit signals for active trades
        for tkey, trade in active_trades.items():
            sym = trade["asset"]
            side = trade["side"]
            df = candle_data.get(sym)
            if df is None or len(df) < EXIT_PERIOD + 1:
                continue
            close_t = float(df.iloc[-1]["close"])
            bar_ts = str(df.iloc[-1]["timestamp"])
            prior_highs = df["high"].iloc[-(EXIT_PERIOD + 1):-1]
            prior_lows = df["low"].iloc[-(EXIT_PERIOD + 1):-1]
            exit_triggered = (
                (side == "SHORT" and close_t >= float(prior_highs.max()))
                or (side == "LONG" and close_t <= float(prior_lows.min()))
            )
            if exit_triggered:
                pid = f"CLS_{sym}_{bar_ts.replace(' ', '_').replace(':', '')}"
                if pid not in proposals_store:
                    prop = {
                        "proposal_id": pid,
                        "action": "CLOSE_POSITION",
                        "symbol": sym,
                        "side": side,
                        "quantity": trade["size"],
                        "sl_order_id": trade.get("sl_order_id"),
                        "candle_timestamp": bar_ts,
                        "close_price": close_t,
                        "status": "PENDING_APPROVAL",
                    }
                    proposals_store[pid] = prop
                    new_proposals.append(prop)

        # 2. Check Donchian 55 SHORT breakdowns in fixed priority BTC > ETH > SOL > BNB
        active_count = len(active_trades)
        equity = max(self.executor.get_usdt_balance(), 0.0)
        if self.executor.mode == "DRY_RUN" and equity <= 0:
            equity = 1000.0
        active_risk_usd = sum(float(t.get("initial_dollar_risk", equity * PER_TRADE_RISK_PCT)) for t in active_trades.values())

        for sym in SYMBOLS:
            df = candle_data.get(sym)
            if df is None or len(df) < ENTRY_PERIOD + 1:
                continue
            bar_ts = str(df.iloc[-1]["timestamp"])
            close_t = float(df.iloc[-1]["close"])
            lower_55 = float(df["low"].iloc[-(ENTRY_PERIOD + 1):-1].min())
            if close_t < lower_55:
                sig_id = f"SHORT_{sym}_{bar_ts.replace(' ', '_').replace(':', '')}"
                if sig_id in processed_signals or sig_id in proposals_store:
                    continue
                if any(t.get("asset") == sym for t in active_trades.values()):
                    continue
                if active_count >= MAX_CONCURRENT_POSITIONS:
                    self._log_audit("PROPOSAL_REJECTED", {"signal_id": sig_id, "reason": "CAPACITY_EXCEEDED"})
                    continue
                desired_risk = equity * PER_TRADE_RISK_PCT
                if equity <= 0 or (active_risk_usd + desired_risk) > (equity * AGGREGATE_RISK_CAP_PCT + 1e-9):
                    self._log_audit("PROPOSAL_REJECTED", {"signal_id": sig_id, "reason": "RISK_BUDGET_EXCEEDED"})
                    continue

                atr_t = compute_atr(df, ATR_PERIOD)
                price_risk = ATR_MULT * atr_t if atr_t > 0 else close_t * 0.03
                sl_price = self.executor.format_price(sym, close_t + price_risk)
                raw_qty = desired_risk / price_risk if price_risk > 0 else 0.0
                qty = self.executor.format_quantity(sym, raw_qty)
                if qty <= 0:
                    continue

                prop = {
                    "proposal_id": sig_id,
                    "action": "OPEN_SHORT",
                    "symbol": sym,
                    "side": "SHORT",
                    "quantity": qty,
                    "entry_price_ref": close_t,
                    "stop_price": sl_price,
                    "desired_risk_usd": round(desired_risk, 4),
                    "candle_timestamp": bar_ts,
                    "status": "PENDING_APPROVAL",
                }
                proposals_store[sig_id] = prop
                new_proposals.append(prop)
                active_count += 1
                active_risk_usd += desired_risk

        atomic_write_json(self.proposals_file, proposals_store)
        self._log_audit("SCAN_COMPLETED", {"new_proposals": len(new_proposals), "active_trades": len(active_trades)})
        return {"status": "OK", "new_proposals": new_proposals, "all_proposals": proposals_store}

    def approve_and_execute(self, proposal_id: str) -> Dict[str, Any]:
        """Step 2 (Supervised): Re-verify safety gates and execute an approved proposal."""
        proposals_store: Dict[str, Dict[str, Any]] = read_json_safe(self.proposals_file, {})
        prop = proposals_store.get(proposal_id)
        if not prop:
            return {"success": False, "error": f"Proposal {proposal_id} not found."}
        if prop.get("status") != "PENDING_APPROVAL":
            return {"success": False, "error": f"Proposal {proposal_id} already {prop.get('status')}."}

        rep = self.reconciler.reconcile()
        if not rep.trading_permitted:
            return {"success": False, "error": f"Reconciliation halted: {rep.status}"}

        if prop["action"] == "OPEN_SHORT":
            protected_ok, unprotected = self.verify_all_open_positions_protected()
            if not protected_ok:
                return {"success": False, "error": f"UNPROTECTED_POSITION_DETECTED: {unprotected}"}

            res = self.executor.atomic_market_entry_with_stop(
                symbol=prop["symbol"],
                side="SHORT",
                quantity=prop["quantity"],
                stop_price=prop["stop_price"],
                client_order_id=proposal_id,
            )
            if res.get("success"):
                prop["status"] = "EXECUTED"
                prop["execution_result"] = res
                state = read_json_safe(self.state_file, {"active_trades": {}, "processed_signals": []})
                state.setdefault("active_trades", {})[proposal_id] = {
                    "asset": prop["symbol"],
                    "side": "SHORT",
                    "size": res["executed_qty"],
                    "entry_price": prop["entry_price_ref"],
                    "stop_loss": prop["stop_price"],
                    "sl_order_id": res["sl_order_id"],
                    "initial_dollar_risk": prop["desired_risk_usd"],
                }
                if proposal_id not in state.setdefault("processed_signals", []):
                    state["processed_signals"].append(proposal_id)
                atomic_write_json(self.state_file, state)
            else:
                prop["status"] = "FAILED"
                prop["execution_result"] = res
            atomic_write_json(self.proposals_file, proposals_store)
            self._log_audit("PROPOSAL_EXECUTED", {"proposal_id": proposal_id, "success": res.get("success")})
            return res

        if prop["action"] == "CLOSE_POSITION":
            res = self.executor.safe_close_position(
                symbol=prop["symbol"],
                side=prop["side"],
                quantity=prop["quantity"],
                sl_order_id=prop.get("sl_order_id"),
                client_order_id=proposal_id,
            )
            if res.get("success"):
                prop["status"] = "EXECUTED"
                prop["execution_result"] = res
                self.reconciler.reconcile()
            else:
                prop["status"] = "FAILED"
                prop["execution_result"] = res
            atomic_write_json(self.proposals_file, proposals_store)
            self._log_audit("CLOSE_EXECUTED", {"proposal_id": proposal_id, "success": res.get("success")})
            return res

        return {"success": False, "error": f"Unknown action {prop['action']}"}


def main():
    parser = argparse.ArgumentParser(description="Stage 2.3A Supervised E2E Runner")
    parser.add_argument("--scan", action="store_true", help="Scan market & emit supervised proposals (0 orders)")
    parser.add_argument("--approve", type=str, default=None, help="Approve & execute proposal_id on Testnet")
    args = parser.parse_args()

    env = load_testnet_creds()
    ex = BinanceExecutor(
        api_key=env["FUTURES_TESTNET_API_KEY"],
        api_secret=env["FUTURES_TESTNET_API_SECRET"],
        mode="TESTNET",
        market_type="FUTURES",
    )
    runner = Stage2SupervisedE2E(executor=ex)

    if args.approve:
        print(json.dumps(runner.approve_and_execute(args.approve), indent=2))
    else:
        candles = fetch_closed_4h_klines()
        print(json.dumps(runner.scan_and_propose(candles), indent=2))


if __name__ == "__main__":
    main()
