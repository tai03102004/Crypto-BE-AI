#!/usr/bin/env python3
"""
Stage 2.3B — Autonomous End-to-End Futures Testnet Runner (stage2_dev/)
========================================================================
Strictly isolated from Stage 1 (deploy_stage_a/).
Connects ONLY to https://testnet.binancefuture.com using FUTURES_TESTNET_API_KEY.

Autonomous Lifecycle on Closed 4H Candles:
  1. Reconcile exchange truth (positionRisk + openOrders + openAlgoOrders).
  2. Execute Donchian 20 exits via safe_close_position().
  3. Enforce Mandatory Prior-Position Protection Gate (all open positions must have verified Algo SL).
  4. Evaluate Donchian 55 SHORT signals (BTC > ETH > SOL > BNB, max 2 pos, max 2% risk)
     and execute via atomic_market_entry_with_stop() with deterministic client_order_id.
  5. Reconcile full-history /fapi/v1/income (with fixed startTime) & emit heartbeat.
"""

import argparse
import json
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.stage2_supervised_e2e import (
    AGGREGATE_RISK_CAP_PCT,
    ATR_MULT,
    ATR_PERIOD,
    ENTRY_PERIOD,
    EXIT_PERIOD,
    LOGS_DIR,
    PER_TRADE_RISK_PCT,
    SYMBOLS,
    MAX_CONCURRENT_POSITIONS,
    Stage2SupervisedE2E,
    atomic_write_json,
    compute_atr,
    fetch_closed_4h_klines,
    load_testnet_creds,
    read_json_safe,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOGS_DIR / "stage2_3b_autonomous.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("Stage2AutonomousE2E")

LEDGER_START_MS = int(datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
INCOME_PAGE_LIMIT = 1000
INCOME_MAX_PAGES = 100


def fetch_income_since(executor: BinanceExecutor, start_ms: int,
                       page_limit: int = INCOME_PAGE_LIMIT, max_pages: int = INCOME_MAX_PAGES) -> List[Dict[str, Any]]:
    """
    All /fapi/v1/income rows from ``start_ms``, paginated. One request with limit=1000 silently
    truncates once the account has more rows, and the ledger diff then drifts. Pages advance
    by the last row's time (inclusive) and rows are de-duplicated by (tranId, incomeType,
    symbol), so rows sharing a timestamp across a page boundary are neither lost nor doubled.
    """
    seen, rows, cursor = set(), [], start_ms
    for _ in range(max_pages):
        res = executor.session.get(
            f"{executor.base_url}/fapi/v1/income",
            params=executor._sign_params({"startTime": cursor, "limit": page_limit}),
            timeout=10,
        )
        page = res.json()
        if not isinstance(page, list):
            raise ConnectionError(f"income query failed: {page}")
        new = 0
        for row in page:
            key = (row.get("tranId"), row.get("incomeType"), row.get("symbol"), row.get("time"))
            if key not in seen:
                seen.add(key)
                rows.append(row)
                new += 1
        if len(page) < page_limit:
            return rows
        if new == 0:
            # A whole page of one timestamp we already have: step past it.
            cursor = int(page[-1]["time"]) + 1
        else:
            cursor = int(page[-1]["time"])
    raise RuntimeError(f"income pagination exceeded {max_pages} pages; ledger would be incomplete")


def write_cycle_error_heartbeat(heartbeat_file: Path, cycle: int, consecutive_errors: int, exc: Exception) -> None:
    """
    Keep the heartbeat moving when a cycle fails (e.g. the network is down), marked DEGRADED,
    so a stale heartbeat means "hung or dead" and a DEGRADED one means "alive, cannot work".
    """
    hb = read_json_safe(heartbeat_file, {}) or {}
    hb.update({
        "pid": os.getpid(),
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "cycle": cycle,
        "cycle_status": "DEGRADED",
        "consecutive_cycle_errors": consecutive_errors,
        "last_cycle_error": f"{type(exc).__name__}: {exc}"[:300],
    })
    atomic_write_json(heartbeat_file, hb)


class Stage2AutonomousE2E(Stage2SupervisedE2E):
    """Autonomous Testnet E2E runner enforcing Protection Gate + Admission Control."""

    def __init__(self, executor: BinanceExecutor, logs_dir: Optional[Path] = None, initial_testnet_bal: float = 5000.0):
        super().__init__(executor=executor, logs_dir=logs_dir)
        self.state_file = self.logs_dir / "stage2_3b_state.json"
        self.meta_file = self.logs_dir / "stage2_3b_meta.json"
        self.heartbeat_file = self.logs_dir / "stage2_3b_heartbeat.json"
        self.metrics_file = self.logs_dir / "stage2_3b_metrics.jsonl"
        self.paper_file = self.logs_dir / "stage2_3b_paper_state.json"
        self.reconciler.state_file = self.state_file
        self.initial_testnet_bal = initial_testnet_bal

    def run_cycle(self, candle_data: Dict[str, pd.DataFrame], cycle_num: int) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        btc_df = candle_data.get("BTCUSDT")
        latest_closed_ts = str(btc_df.iloc[-1]["timestamp"]) if btc_df is not None and len(btc_df) > 0 else None

        meta = read_json_safe(self.meta_file, {"last_processed_candle_timestamp": None})
        if meta.get("last_processed_candle_timestamp") is None and latest_closed_ts:
            meta["last_processed_candle_timestamp"] = latest_closed_ts
            atomic_write_json(self.meta_file, meta)
            logger.info("Cold-start anchored at closed candle %s", latest_closed_ts)

        rep = self.reconciler.reconcile()
        actions_taken: List[Dict[str, Any]] = []
        blocked_reason: Optional[str] = None

        if not rep.trading_permitted:
            blocked_reason = rep.status
        elif latest_closed_ts and latest_closed_ts != meta.get("last_processed_candle_timestamp"):
            state = read_json_safe(self.state_file, {"active_trades": {}, "processed_signals": []})
            active_trades: Dict[str, Any] = state.get("active_trades", {})
            processed_signals: List[str] = state.get("processed_signals", [])

            # 1. Autonomous Donchian 20 Exits
            for tkey, trade in list(active_trades.items()):
                sym = trade["asset"]
                side = trade["side"]
                df = candle_data.get(sym)
                if df is None or len(df) < EXIT_PERIOD + 1:
                    continue
                close_t = float(df.iloc[-1]["close"])
                prior_highs = df["high"].iloc[-(EXIT_PERIOD + 1):-1]
                prior_lows = df["low"].iloc[-(EXIT_PERIOD + 1):-1]
                exit_triggered = (
                    (side == "SHORT" and close_t >= float(prior_highs.max()))
                    or (side == "LONG" and close_t <= float(prior_lows.min()))
                )
                if exit_triggered:
                    cls_res = self.executor.safe_close_position(
                        symbol=sym,
                        side=side,
                        quantity=trade["size"],
                        sl_order_id=trade.get("sl_order_id"),
                        client_order_id=f"cls_{tkey}",
                    )
                    actions_taken.append({"action": "CLOSE_POSITION", "symbol": sym, "result": cls_res})
                    if cls_res.get("success"):
                        active_trades.pop(tkey, None)
                        atomic_write_json(self.state_file, {"active_trades": active_trades, "processed_signals": processed_signals})

            # 2. Mandatory Prior-Position Protection Gate before any new entry
            protected_ok, unprotected = self.verify_all_open_positions_protected()
            if not protected_ok:
                blocked_reason = f"UNPROTECTED_POSITION_DETECTED:{unprotected}"
            else:
                # 3. Autonomous Donchian 55 SHORT Entries (BTC > ETH > SOL > BNB)
                equity = self.executor.get_usdt_balance()
                if self.executor.mode == "DRY_RUN" and equity <= 0:
                    equity = 1000.0
                active_count = len(active_trades)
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
                        if sig_id in processed_signals or any(t.get("asset") == sym for t in active_trades.values()):
                            continue
                        if active_count >= MAX_CONCURRENT_POSITIONS:
                            actions_taken.append({"action": "REJECTED", "signal_id": sig_id, "reason": "CAPACITY_EXCEEDED"})
                            continue
                        desired_risk = equity * PER_TRADE_RISK_PCT
                        if equity <= 0 or (active_risk_usd + desired_risk) > (equity * AGGREGATE_RISK_CAP_PCT + 1e-9):
                            actions_taken.append({"action": "REJECTED", "signal_id": sig_id, "reason": "RISK_BUDGET_EXCEEDED"})
                            continue

                        atr_t = compute_atr(df, ATR_PERIOD)
                        price_risk = ATR_MULT * atr_t if atr_t > 0 else close_t * 0.03
                        sl_price = self.executor.format_price(sym, close_t + price_risk)
                        qty = self.executor.format_quantity(sym, desired_risk / price_risk if price_risk > 0 else 0.0)
                        if qty <= 0:
                            continue

                        ent_res = self.executor.atomic_market_entry_with_stop(
                            symbol=sym,
                            side="SHORT",
                            quantity=qty,
                            stop_price=sl_price,
                            client_order_id=sig_id,
                        )
                        actions_taken.append({"action": "OPEN_SHORT", "signal_id": sig_id, "result": ent_res})
                        if ent_res.get("success"):
                            active_trades[sig_id] = {
                                "asset": sym,
                                "side": "SHORT",
                                "size": ent_res["executed_qty"],
                                "entry_price": close_t,
                                "stop_loss": sl_price,
                                "sl_order_id": ent_res["sl_order_id"],
                                "initial_dollar_risk": desired_risk,
                            }
                            processed_signals.append(sig_id)
                            active_count += 1
                            active_risk_usd += desired_risk
                            atomic_write_json(self.state_file, {"active_trades": active_trades, "processed_signals": processed_signals})

            meta["last_processed_candle_timestamp"] = latest_closed_ts
            atomic_write_json(self.meta_file, meta)

        # 4. Full-history Ledger Reconciliation (with fixed startTime)
        ledger_diff = None
        wallet_bal = None
        if self.executor.mode in ("TESTNET", "LIVE"):
            try:
                acct = self.executor.session.get(
                    f"{self.executor.base_url}/fapi/v2/account",
                    params=self.executor._sign_params({}),
                    timeout=10,
                ).json()
                wallet_bal = float(acct["totalWalletBalance"])
                rows = fetch_income_since(self.executor, LEDGER_START_MS)
                by_type: Dict[str, float] = defaultdict(float)
                funding_rows = []
                for row in rows:
                    by_type[row["incomeType"]] += float(row["income"])
                    if row["incomeType"] == "FUNDING_FEE":
                        funding_rows.append(row)
                net_trading = sum(v for k, v in by_type.items() if k != "TRANSFER")
                ledger_diff = round(wallet_bal - (self.initial_testnet_bal + net_trading), 8)
                self.paper.reconcile_funding_events(funding_rows)
            except Exception as exc:
                logger.warning("Ledger reconciliation error: %s", exc)

        hb = {
            "pid": os.getpid(),
            "timestamp_utc": now_utc,
            "cycle": cycle_num,
            "mode": self.executor.mode,
            "base_url": self.executor.base_url,
            "reconcile_status": rep.status,
            "trading_permitted": rep.trading_permitted,
            "blocked_reason": blocked_reason,
            "exchange_positions_count": rep.exchange_positions_count,
            "active_stops_count": rep.active_stops_count,
            "last_processed_candle": meta.get("last_processed_candle_timestamp"),
            "actions_count": len(actions_taken),
            "wallet_balance": wallet_bal,
            "ledger_diff_usd": ledger_diff,
            "cycle_status": "OK",
            "consecutive_cycle_errors": 0,
        }
        atomic_write_json(self.heartbeat_file, hb)
        with open(self.metrics_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({**hb, "actions": actions_taken}) + "\n")
        return hb


def main():
    parser = argparse.ArgumentParser(description="Stage 2.3B Autonomous E2E Testnet Runner")
    parser.add_argument("--interval", type=int, default=60, help="Poll interval in seconds")
    parser.add_argument("--cycles", type=int, default=None, help="Optional max cycles")
    args = parser.parse_args()

    env = load_testnet_creds()
    ex = BinanceExecutor(
        api_key=env["FUTURES_TESTNET_API_KEY"],
        api_secret=env["FUTURES_TESTNET_API_SECRET"],
        mode="TESTNET",
        market_type="FUTURES",
    )
    runner = Stage2AutonomousE2E(executor=ex)
    logger.info("Starting Stage 2.3B Autonomous E2E on %s (PID=%s, interval=%ss)", ex.base_url, os.getpid(), args.interval)

    cycle = 0
    consecutive_errors = 0
    while True:
        cycle += 1
        try:
            candles = fetch_closed_4h_klines()
            hb = runner.run_cycle(candles, cycle)
            logger.info(
                "Cycle %d: status=%s pos=%d stops=%d candle=%s diff=%s",
                cycle,
                hb["reconcile_status"],
                hb["exchange_positions_count"],
                hb["active_stops_count"],
                hb["last_processed_candle"],
                hb["ledger_diff_usd"],
            )
            consecutive_errors = 0
        except Exception as exc:
            consecutive_errors += 1
            logger.error("Stage 2.3B cycle error (%d in a row): %s", consecutive_errors, exc, exc_info=True)
            try:
                write_cycle_error_heartbeat(runner.heartbeat_file, cycle, consecutive_errors, exc)
            except Exception as hb_exc:
                logger.error("Could not write DEGRADED heartbeat: %s", hb_exc)
        if args.cycles and cycle >= args.cycles:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
