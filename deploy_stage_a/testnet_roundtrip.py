#!/usr/bin/env python3
"""
Stage A futures-testnet round-trip check for the deploy_stage_a execution path.

Runs the exact code the live runner uses, on a DEDICATED testnet account:
  for LONG then SHORT on one symbol:
    1. atomic_market_entry_with_stop (market entry + algo STOP_MARKET + verify)
    2. confirm the position and exactly one stop on the exchange
    3. move the stop with LiveShadowRunner._move_stop_to_breakeven
    4. ReconciliationEngine must report the account CLEAN and permit trading
    5. cancel the stop, market-close, confirm flat with no open orders
Any failure -> cleanup (cancel this symbol's orders, reduce-only close) and exit 1.

Safety guards (all must pass before any order is sent):
  * TESTNET only; the base URL must be a testnet host.
  * Uses STAGEA_FUTURES_TESTNET_API_KEY/SECRET and refuses to run if they equal
    FUTURES_TESTNET_API_KEY (the Stage 2 soak account), so Stage 2 is never touched.
  * --use-stage2-account borrows the Stage 2 account instead, and only while no
    Stage 2 process is running (see scripts/stage2_pause_roundtrip.sh).
  * The account must start flat with no open orders.
  * Order notional is the exchange minimum + 20%, hard-capped at --max-notional.

Usage:
  python deploy_stage_a/testnet_roundtrip.py --dry-run     # in-memory simulator, no network orders
  python deploy_stage_a/testnet_roundtrip.py               # real futures testnet (dedicated account)
  python deploy_stage_a/testnet_roundtrip.py --use-stage2-account   # Stage 2 must be stopped
"""

import argparse
import math
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO / "deploy_stage_a"
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor  # noqa: E402
from reconciliation_engine import ReconciliationEngine  # noqa: E402
from live_shadow_runner import LiveShadowRunner  # noqa: E402
from state_io import atomic_write_json  # noqa: E402

KEY_VAR, SECRET_VAR = "STAGEA_FUTURES_TESTNET_API_KEY", "STAGEA_FUTURES_TESTNET_API_SECRET"
STAGE2_KEY_VAR, STAGE2_SECRET_VAR = "FUTURES_TESTNET_API_KEY", "FUTURES_TESTNET_API_SECRET"
STAGE2_PROCESS_PATTERNS = ("stage2_dev.stage2_autonomous_e2e", "stage2_dev.stage2_soak_daemon")


def stage2_running() -> bool:
    for pattern in STAGE2_PROCESS_PATTERNS:
        if subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.strip():
            return True
    return False


class RoundtripError(Exception):
    pass


def load_env(path: Path = REPO / ".env") -> Dict[str, str]:
    env: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def build_executor(dry_run: bool, env: Dict[str, str], use_stage2_account: bool = False,
                   stage2_running_fn=stage2_running) -> BinanceExecutor:
    if dry_run:
        return BinanceExecutor(mode="DRY_RUN", market_type="FUTURES", default_dry_run_equity=5000.0)
    if use_stage2_account:
        if stage2_running_fn():
            raise RoundtripError("Stage 2 is running; stop it before borrowing its testnet account")
        key, secret = env.get(STAGE2_KEY_VAR, ""), env.get(STAGE2_SECRET_VAR, "")
        if not key or not secret:
            raise RoundtripError(f"{STAGE2_KEY_VAR}/{STAGE2_SECRET_VAR} are not set in .env")
    else:
        key, secret = env.get(KEY_VAR, ""), env.get(SECRET_VAR, "")
        if not key or not secret:
            raise RoundtripError(f"{KEY_VAR}/{SECRET_VAR} are not set in .env (create a separate futures testnet account)")
        if key == env.get(STAGE2_KEY_VAR):
            raise RoundtripError(f"{KEY_VAR} is the Stage 2 soak account; use a separate testnet account")
    ex = BinanceExecutor(api_key=key, api_secret=secret, mode="TESTNET", market_type="FUTURES")
    if "testnet" not in ex.base_url:
        raise RoundtripError(f"Refusing: base URL {ex.base_url} is not a testnet host")
    return ex


def mark_price(ex: BinanceExecutor, symbol: str, fallback: float = 100000.0) -> float:
    if ex.mode == "DRY_RUN":
        return fallback
    res = ex.session.get(f"{ex.base_url}/fapi/v1/premiumIndex", params={"symbol": symbol}, timeout=10)
    if res.status_code != 200:
        raise RoundtripError(f"mark price query failed: {res.text[:200]}")
    return float(res.json()["markPrice"])


def order_qty(ex: BinanceExecutor, symbol: str, price: float, max_notional: float) -> float:
    f = ex.symbol_filters.get(symbol)
    if not f:
        raise RoundtripError(f"No exchange filters for {symbol}")
    step = f["step_size"]
    qty = max(f["min_qty"], math.ceil(f["min_notional"] * 1.2 / price / step) * step)
    qty = ex.format_quantity(symbol, qty + step / 2)  # undo float floor error
    if qty * price > max_notional:
        raise RoundtripError(f"Minimum order {qty} {symbol} (${qty * price:,.2f}) exceeds --max-notional ${max_notional:,.2f}")
    return qty


def open_position(ex: BinanceExecutor, symbol: str) -> Optional[Dict[str, Any]]:
    pos = ex.get_exchange_positions().get(symbol)
    if pos and abs(float(pos.get("amount", 0.0))) > 0:
        return pos
    return None


def stops(ex: BinanceExecutor, symbol: str) -> List[Dict[str, Any]]:
    return [o for o in ex.get_open_orders(symbol) if "STOP" in str(o.get("type", ""))]


def settle(ex: BinanceExecutor) -> None:
    if ex.mode != "DRY_RUN":
        time.sleep(1.0)


def preflight(ex: BinanceExecutor) -> None:
    positions = [p for p in ex.get_exchange_positions().values() if abs(float(p.get("amount", 0.0))) > 0]
    orders = ex.get_open_orders()
    if positions or orders:
        raise RoundtripError(f"Account not flat: {len(positions)} position(s), {len(orders)} open order(s)")
    if ex.get_position_mode() != "ONE_WAY":
        raise RoundtripError("Expected ONE_WAY position mode on the testnet account")


def cleanup(ex: BinanceExecutor, symbol: str, log: List[str]) -> None:
    try:
        for o in ex.get_open_orders(symbol):
            log.append(f"cleanup cancel {o.get('orderId')}: {ex.cancel_order(symbol, str(o.get('orderId'))).get('status')}")
        pos = open_position(ex, symbol)
        if pos:
            res = ex.close_position_market(symbol, pos["side"], abs(float(pos["amount"])))
            log.append(f"cleanup close {pos['side']} {pos['amount']}: {res.get('status')}")
    except Exception as e:
        log.append(f"cleanup error: {e}")


def roundtrip(ex: BinanceExecutor, symbol: str, side: str, qty: float, log: List[str]) -> Dict[str, Any]:
    def step(msg: str) -> None:
        log.append(f"[{side}] {msg}")
        print(f"  [{side}] {msg}")

    price = mark_price(ex, symbol)
    stop = ex.format_price(symbol, price * (0.97 if side == "LONG" else 1.03))

    # 1. Atomic entry + stop
    res = ex.atomic_market_entry_with_stop(symbol, side, qty, stop)
    if not res.get("success"):
        raise RoundtripError(f"atomic entry failed: {res.get('error')} | stop={res.get('stop_order')}")
    sl_id = str(res["sl_order_id"])
    filled = float(res["executed_qty"])
    step(f"entry filled {filled} @ ~{price:,.2f}, stop {stop} id={sl_id}")
    settle(ex)

    # 2. Exchange truth
    pos = open_position(ex, symbol)
    if not pos or pos["side"] != side:
        raise RoundtripError(f"position not visible on exchange: {pos}")
    live = stops(ex, symbol)
    if [str(o.get("orderId")) for o in live] != [sl_id]:
        raise RoundtripError(f"expected exactly stop {sl_id}, exchange has {[o.get('orderId') for o in live]}")
    step(f"exchange shows {pos['side']} {pos['amount']} and 1 stop")

    # 3. Stop move through the runner's production code path
    trade = {"breakout_id": f"rt_{symbol}_{side}", "asset": symbol, "side": side, "timeframe": "4h",
             "entry_time": datetime.now(timezone.utc).isoformat(), "entry_price": float(pos["entry_price"]) or price,
             "stop_loss": stop, "initial_stop_loss": stop, "size": filled, "sl_order_id": sl_id,
             "ai_decision": "PASS", "breakeven_locked": False}
    incidents: List[str] = []
    stub = SimpleNamespace(executor=ex, log_incident=lambda t, d, affects_validity=False: incidents.append(t),
                           send_telegram_alert=lambda m: True)
    new_stop = ex.format_price(symbol, mark_price(ex, symbol) * (0.99 if side == "LONG" else 1.01))
    moved = LiveShadowRunner._move_stop_to_breakeven(stub, symbol, trade, side, new_stop)
    if not moved or trade.get("emergency_closed"):
        raise RoundtripError(f"stop move failed (incidents={incidents}, emergency={trade.get('emergency_closed')})")
    trade["stop_loss"] = new_stop
    settle(ex)
    live = stops(ex, symbol)
    if [str(o.get("orderId")) for o in live] != [str(trade["sl_order_id"])]:
        raise RoundtripError(f"after move expected only stop {trade['sl_order_id']}, exchange has {[o.get('orderId') for o in live]}")
    step(f"stop moved {stop} -> {new_stop} (id {sl_id} -> {trade['sl_order_id']}), old stop gone")

    # 4. Reconciliation against exchange truth
    with tempfile.TemporaryDirectory() as d:
        state_file = Path(d) / "live_runner_state.json"
        atomic_write_json(state_file, {"processed_signals": [], "active_trades": {f"{symbol}_4h": trade}})
        report = ReconciliationEngine(executor=ex, state_file=state_file, alert_fn=lambda m: True).reconcile()
    if not report.trading_permitted or report.status != "CLEAN_SYNCHRONIZED":
        raise RoundtripError(f"reconciliation not clean: {report.status} issues={report.issues_detected}")
    step(f"reconciliation {report.status}")

    # 5. Close
    cancel = ex.cancel_order(symbol, str(trade["sl_order_id"]))
    if cancel.get("status") not in ("CANCELED", "CANCELLED"):
        raise RoundtripError(f"stop cancel failed: {cancel}")
    close = ex.close_position_market(symbol, side, filled)
    if close.get("status") not in ("FILLED", "NEW"):
        raise RoundtripError(f"market close failed: {close}")
    settle(ex)
    if open_position(ex, symbol) or ex.get_open_orders(symbol):
        raise RoundtripError("not flat after close")
    step("closed; account flat with no open orders")
    return {"side": side, "qty": filled, "entry_stop": stop, "moved_stop": new_stop, "reconciliation": report.status}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true", help="use the in-memory simulator (no exchange orders)")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--max-notional", type=float, default=300.0)
    p.add_argument("--report-dir", type=Path, default=DEPLOY_DIR / "logs")
    p.add_argument("--use-stage2-account", action="store_true",
                   help="borrow the Stage 2 testnet account (refuses while Stage 2 is running)")
    args = p.parse_args(argv)

    log: List[str] = []
    report: Dict[str, Any] = {"started_at": datetime.now(timezone.utc).isoformat(),
                              "mode": "DRY_RUN" if args.dry_run else "TESTNET", "symbol": args.symbol}
    ex = None
    try:
        ex = build_executor(args.dry_run, load_env(), use_stage2_account=args.use_stage2_account)
        preflight(ex)
        qty = order_qty(ex, args.symbol, mark_price(ex, args.symbol), args.max_notional)
        print(f"Round-trip on {report['mode']} {args.symbol}, qty {qty}")
        report["results"] = [roundtrip(ex, args.symbol, side, qty, log) for side in ("LONG", "SHORT")]
        report["verdict"] = "PASS"
    except Exception as e:
        report["verdict"] = "FAIL"
        report["error"] = f"{type(e).__name__}: {e}"
        print(f"❌ {report['error']}")
        if ex is not None:
            cleanup(ex, args.symbol, log)
    report["log"] = log
    report["finished_at"] = datetime.now(timezone.utc).isoformat()

    args.report_dir.mkdir(parents=True, exist_ok=True)
    out = args.report_dir / f"testnet_roundtrip_{report['mode'].lower()}_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    atomic_write_json(out, report)
    print(f"{'✅' if report['verdict'] == 'PASS' else '❌'} {report['verdict']} — report: {out}")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
