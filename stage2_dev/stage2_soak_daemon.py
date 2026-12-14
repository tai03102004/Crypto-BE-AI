#!/usr/bin/env python3
"""
Stage 2.2 — Isolated Futures Testnet Reliability Soak Daemon
=============================================================
- Connects ONLY to https://testnet.binancefuture.com using FUTURES_TESTNET_API_KEY.
- Stores all state/logs strictly in stage2_dev/logs/ (100% isolated from Stage 1).
- Every cycle:
  1. Runs ReconciliationEngine.reconcile() (positionRisk + openOrders + openAlgoOrders).
  2. Reconciles /fapi/v1/income (COMMISSION, REALIZED_PNL, FUNDING_FEE) against availableBalance.
  3. Reconciles FUNDING_FEE events idempotently by tranId in DualPaperPortfolio.
  4. Emits atomic heartbeat + JSONL soak metrics.
"""

import argparse
import json
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.paper_portfolio import DualPaperPortfolio
from stage2_dev.reconciliation_engine import ReconciliationEngine


BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOGS_DIR / "stage2_soak_daemon.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("Stage2SoakDaemon")


def load_testnet_creds() -> Dict[str, str]:
    env_path = BASE_DIR.parent / ".env"
    env: Dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("\"'")
    return env


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def run_soak_cycle(
    ex: BinanceExecutor,
    rec: ReconciliationEngine,
    pp: DualPaperPortfolio,
    cycle: int,
    initial_testnet_bal: float = 5000.0,
) -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    rep = rec.reconcile()

    ledger_diff = None
    by_type: Dict[str, float] = {}
    avail_bal = None
    funding_applied = 0
    ledger_err = None

    try:
        avail_bal = ex.get_usdt_balance()
        acct_res = ex.session.get(f"{ex.base_url}/fapi/v2/account", params=ex._sign_params({}), timeout=10)
        wallet_bal = float(acct_res.json().get("totalWalletBalance", avail_bal)) if acct_res.status_code == 200 else avail_bal
        income_rows = ex.get_income_history(limit=100)
        counts: Dict[str, float] = defaultdict(float)
        funding_rows = []
        for row in income_rows:
            counts[row["incomeType"]] += float(row["income"])
            if row["incomeType"] == "FUNDING_FEE":
                funding_rows.append(row)
        by_type = {k: round(v, 8) for k, v in counts.items()}
        net_trading_income = sum(v for k, v in counts.items() if k != "TRANSFER")
        ledger_diff = round(wallet_bal - (initial_testnet_bal + net_trading_income), 8)
        funding_applied = pp.reconcile_funding_events(funding_rows)
    except Exception as exc:
        ledger_err = str(exc)
        logger.error("Ledger/Funding check failed: %s", exc)

    record = {
        "pid": os.getpid(),
        "timestamp_utc": now_utc,
        "cycle": cycle,
        "base_url": ex.base_url,
        "reconcile_success": rep.success,
        "reconcile_status": rep.status,
        "trading_permitted": rep.trading_permitted,
        "exchange_positions_count": rep.exchange_positions_count,
        "active_stops_count": rep.active_stops_count,
        "issues_count": len(rep.issues_detected),
        "actions_count": len(rep.actions_taken),
        "available_balance": avail_bal,
        "income_by_type": by_type,
        "ledger_diff_usd": ledger_diff,
        "new_funding_events_applied": funding_applied,
        "ledger_error": ledger_err,
    }

    atomic_write_json(LOGS_DIR / "stage2_soak_heartbeat.json", record)
    with open(LOGS_DIR / "stage2_soak_metrics.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return record


def main():
    parser = argparse.ArgumentParser(description="Stage 2.2 Futures Testnet Soak Daemon")
    parser.add_argument("--interval", type=int, default=120, help="Seconds between soak cycles")
    parser.add_argument("--cycles", type=int, default=None, help="Optional max cycles")
    args = parser.parse_args()

    env = load_testnet_creds()
    ex = BinanceExecutor(
        api_key=env["FUTURES_TESTNET_API_KEY"],
        api_secret=env["FUTURES_TESTNET_API_SECRET"],
        mode="TESTNET",
        market_type="FUTURES",
    )
    rec = ReconciliationEngine(executor=ex, state_file=LOGS_DIR / "stage2_soak_runner_state.json")
    pp = DualPaperPortfolio(initial_capital=1000.0, state_file=LOGS_DIR / "stage2_soak_paper_state.json")

    logger.info("Starting Stage 2.2 Testnet Soak Daemon (PID=%s, interval=%ss, url=%s)", os.getpid(), args.interval, ex.base_url)
    cycle = 0
    while True:
        cycle += 1
        try:
            res = run_soak_cycle(ex, rec, pp, cycle)
            logger.info(
                "Cycle %d: status=%s pos=%d stops=%d bal=%s diff=%s",
                cycle,
                res["reconcile_status"],
                res["exchange_positions_count"],
                res["active_stops_count"],
                res["available_balance"],
                res["ledger_diff_usd"],
            )
        except Exception as exc:
            logger.error("Unexpected soak cycle error: %s", exc, exc_info=True)

        if args.cycles and cycle >= args.cycles:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
