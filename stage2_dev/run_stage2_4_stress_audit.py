#!/usr/bin/env python3
"""
Stage 2.4 — Autonomous E2E Multi-Position & Stress Verification on Futures Testnet
==================================================================================
Runs in an isolated temp directory (does not interfere with PID 7813 or Stage 1).
Verifies on live https://testnet.binancefuture.com:
  1. Multi-asset simultaneous Donchian 55 breakdown (BTC + ETH + SOL) -> opens BTC & ETH (max 2),
     rejects SOL (CAPACITY_EXCEEDED), verifies both Algo STOP_MARKETs on /fapi/v1/openAlgoOrders.
  2. Autonomous Donchian 20 exit on both positions -> safe_close_position() flattens to 0.0,
     cancels both Algo SLs, and reconciles /fapi/v1/income to $0.0000000000 diff.
"""

import json
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.stage2_autonomous_e2e import Stage2AutonomousE2E
from stage2_dev.stage2_supervised_e2e import load_testnet_creds


def get_mark_price(base_url: str, symbol: str) -> float:
    with urllib.request.urlopen(f"{base_url}/fapi/v1/ticker/price?symbol={symbol}", timeout=10) as r:
        return float(json.loads(r.read().decode("utf-8"))["price"])


def make_bars(mark_p: float, mode: str, ts_last: str) -> pd.DataFrame:
    rows = []
    for i in range(60):
        if i < 59:
            c, l, h = mark_p, mark_p * 0.995, mark_p * 1.005
        elif mode == "BREAKDOWN":
            c, l, h = mark_p * 0.985, mark_p * 0.980, mark_p * 1.001
        elif mode == "EXIT":
            c, l, h = mark_p * 1.020, mark_p * 0.999, mark_p * 1.022
        else:
            c, l, h = mark_p, mark_p * 0.996, mark_p * 1.004
        rows.append({
            "timestamp": f"2026-12-14 {i % 24:02d}:00:00" if i < 59 else ts_last,
            "open": mark_p,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
        })
    return pd.DataFrame(rows)


def main():
    env = load_testnet_creds()
    ex = BinanceExecutor(env["FUTURES_TESTNET_API_KEY"], env["FUTURES_TESTNET_API_SECRET"], mode="TESTNET", market_type="FUTURES")
    tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_4_"))
    try:
        runner = Stage2AutonomousE2E(executor=ex, logs_dir=tmp_dir, initial_testnet_bal=5000.0)
        p_btc = get_mark_price(ex.base_url, "BTCUSDT")
        p_eth = get_mark_price(ex.base_url, "ETHUSDT")
        p_sol = get_mark_price(ex.base_url, "SOLUSDT")
        p_bnb = get_mark_price(ex.base_url, "BNBUSDT")

        # Cycle 1: Cold-start anchor
        hb1 = runner.run_cycle({
            "BTCUSDT": make_bars(p_btc, "NEUTRAL", "2026-12-14 00:00:00"),
            "ETHUSDT": make_bars(p_eth, "NEUTRAL", "2026-12-14 00:00:00"),
            "SOLUSDT": make_bars(p_sol, "NEUTRAL", "2026-12-14 00:00:00"),
            "BNBUSDT": make_bars(p_bnb, "NEUTRAL", "2026-12-14 00:00:00"),
        }, 1)
        assert hb1["actions_count"] == 0 and hb1["ledger_diff_usd"] == 0.0

        # Cycle 2: Simultaneous 3 breakdowns -> opens BTC & ETH (max 2), rejects SOL
        hb2 = runner.run_cycle({
            "BTCUSDT": make_bars(p_btc, "BREAKDOWN", "2026-12-14 04:00:00"),
            "ETHUSDT": make_bars(p_eth, "BREAKDOWN", "2026-12-14 04:00:00"),
            "SOLUSDT": make_bars(p_sol, "BREAKDOWN", "2026-12-14 04:00:00"),
            "BNBUSDT": make_bars(p_bnb, "NEUTRAL", "2026-12-14 04:00:00"),
        }, 2)
        assert hb2["exchange_positions_count"] == 2 or hb2["actions_count"] == 3
        time.sleep(1.0)
        pos_map = {k: v for k, v in ex.get_exchange_positions().items() if abs(v.get("amount", 0.0)) > 1e-8}
        ords = ex.get_open_orders()
        assert set(pos_map.keys()) == {"BTCUSDT", "ETHUSDT"}, f"Unexpected positions: {pos_map}"
        assert len(ords) == 2, f"Expected 2 Algo SLs, got {len(ords)}"
        print("[PASS 2.4-1] Autonomous Multi-Entry (BTC + ETH SHORT, SOL CAPACITY_EXCEEDED) + 2 Algo SLs verified.")

        # Cycle 3: Autonomous Donchian 20 Exit on both -> flat & 0 Algo SLs & diff=0.0
        hb3 = runner.run_cycle({
            "BTCUSDT": make_bars(p_btc, "EXIT", "2026-12-14 08:00:00"),
            "ETHUSDT": make_bars(p_eth, "EXIT", "2026-12-14 08:00:00"),
            "SOLUSDT": make_bars(p_sol, "NEUTRAL", "2026-12-14 08:00:00"),
            "BNBUSDT": make_bars(p_bnb, "NEUTRAL", "2026-12-14 08:00:00"),
        }, 3)
        time.sleep(1.0)
        pos_flat = {k: v for k, v in ex.get_exchange_positions().items() if abs(v.get("amount", 0.0)) > 1e-8}
        assert len(pos_flat) == 0, f"Positions not flat: {pos_flat}"
        assert len(ex.get_open_orders()) == 0, "Open/Algo orders still remain!"

        # Final cycle to verify ledger diff after close
        hb4 = runner.run_cycle({
            "BTCUSDT": make_bars(p_btc, "NEUTRAL", "2026-12-14 08:00:00"),
        }, 4)
        assert hb4["ledger_diff_usd"] == 0.0, f"Ledger diff non-zero: {hb4['ledger_diff_usd']}"
        print(f"[PASS 2.4-2] Autonomous Multi-Exit flat, 0 open/algo orders, wallet=${hb4['wallet_balance']:.8f}, diff=$0.00000000")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
