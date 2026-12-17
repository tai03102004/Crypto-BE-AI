#!/usr/bin/env python3
"""
Stage 2.1 — Testnet Reliability & Accounting Verification
=========================================================
1. Live Algo STOP_MARKET Trigger Test (waits for real Binance matching engine trigger).
2. Restart & Recovery Test with open position + active Algo SL (0 duplicate SLs/orders).
3. Full Ledger Reconciliation (/fapi/v1/income == availableBalance - 5000.00000000).
"""

import json
import shutil
import tempfile
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.reconciliation_engine import ReconciliationEngine


def load_creds():
    env = {
        k.strip(): v.strip().strip("\"'")
        for line in Path(".env").read_text().splitlines()
        if line.strip() and not line.startswith("#") and "=" in line
        for k, v in [line.split("=", 1)]
    }
    return env["FUTURES_TESTNET_API_KEY"], env["FUTURES_TESTNET_API_SECRET"]


def get_mark_price(base_url: str, symbol: str) -> float:
    with urllib.request.urlopen(f"{base_url}/fapi/v1/ticker/price?symbol={symbol}", timeout=10) as r:
        return float(json.loads(r.read().decode("utf-8"))["price"])


def main():
    key, sec = load_creds()
    ex = BinanceExecutor(key, sec, mode="TESTNET", market_type="FUTURES")
    symbol = "BTCUSDT"
    qty = 0.002
    tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_1_"))
    state_file = tmp_dir / "runner_state.json"

    try:
        # -----------------------------------------------------------------
        # 1. Live Algo STOP_MARKET Trigger Test
        # -----------------------------------------------------------------
        mark0 = get_mark_price(ex.base_url, symbol)
        # Place tight stop just $3 below mark for LONG so normal market noise triggers it
        tight_sl = ex.format_price(symbol, mark0 - 3.0)
        res_entry = ex.atomic_market_entry_with_stop(
            symbol, "LONG", qty, tight_sl, client_order_id=f"s21_trig_{int(time.time())}"
        )
        if not res_entry["success"]:
            # If -2021 immediate trigger occurred because price already dipped $3, retry with $8 buffer
            mark0 = get_mark_price(ex.base_url, symbol)
            tight_sl = ex.format_price(symbol, mark0 - 8.0)
            res_entry = ex.atomic_market_entry_with_stop(
                symbol, "LONG", qty, tight_sl, client_order_id=f"s21_trig2_{int(time.time())}"
            )
        assert res_entry["success"], f"Entry failed: {res_entry}"
        sl_id = res_entry["sl_order_id"]
        print(f"[STEP 1] Opened LONG {qty} BTC, tight Algo SL={sl_id} @ ${tight_sl:.2f} (mark=${mark0:.2f})")

        triggered = False
        for sec_i in range(45):
            time.sleep(1.5)
            pos = ex.get_exchange_positions().get(symbol)
            amt = abs(pos["amount"]) if pos else 0.0
            if amt < 1e-8:
                triggered = True
                print(f"[PASS 1] Algo STOP_MARKET {sl_id} TRIGGERED by Binance Matching Engine in ~{(sec_i+1)*1.5:.1f}s! Position is FLAT.")
                break
            if sec_i in (10, 20):
                # Tighten slightly via Place-Before-Cancel if market drifted up
                cur_m = get_mark_price(ex.base_url, symbol)
                if cur_m - tight_sl > 6.0:
                    new_tight = ex.format_price(symbol, cur_m - 3.0)
                    rep = ex.replace_stop_loss_safe(symbol, "LONG", qty, new_tight, old_sl_order_id=sl_id)
                    if rep.get("success"):
                        sl_id = rep["sl_order_id"]
                        tight_sl = new_tight
                        print(f"  -> Tightened Algo SL to ${tight_sl:.2f} (id={sl_id})")

        if not triggered:
            # Cleanly close if market didn't dip during 67s window, and report honestly
            ex.safe_close_position(symbol, "LONG", qty, sl_order_id=sl_id)
            raise RuntimeError("Market did not touch tight SL within 67s window")

        assert len(ex.get_open_orders(symbol)) == 0, "Dangling open/algo orders remain after SL trigger!"
        trades_after = ex.get_recent_user_trades(symbol, limit=5)
        print(f"  -> Latest userTrade after SL trigger: side={trades_after[-1]['side']} qty={trades_after[-1]['qty']} price={trades_after[-1]['price']}")

        # -----------------------------------------------------------------
        # 2. Restart & Recovery with Open Position + Active Algo SL
        # -----------------------------------------------------------------
        mark1 = get_mark_price(ex.base_url, symbol)
        sl_rst = ex.format_price(symbol, mark1 * 1.02)
        res_sh = ex.atomic_market_entry_with_stop(
            symbol, "SHORT", qty, sl_rst, client_order_id=f"s21_rst_{int(time.time())}"
        )
        assert res_sh["success"], f"SHORT entry failed: {res_sh}"
        sl_rst_id = res_sh["sl_order_id"]

        state_file.write_text(json.dumps({
            "active_trades": {
                "BTCUSDT_4h": {
                    "asset": symbol,
                    "side": "SHORT",
                    "size": qty,
                    "entry_price": mark1,
                    "stop_loss": sl_rst,
                    "sl_order_id": sl_rst_id,
                }
            },
            "processed_signals": ["s21_rst"],
        }))

        # Simulate process restart: fresh BinanceExecutor + fresh ReconciliationEngine
        ex_restarted = BinanceExecutor(key, sec, mode="TESTNET", market_type="FUTURES")
        rec = ReconciliationEngine(executor=ex_restarted, state_file=state_file)
        rep = rec.reconcile()
        assert rep.success and rep.status == "CLEAN_SYNCHRONIZED", f"Expected CLEAN_SYNCHRONIZED, got {rep}"
        assert len(rep.issues_detected) == 0 and len(rep.actions_taken) == 0
        assert len(ex_restarted.get_open_orders(symbol)) == 1
        print(f"[PASS 2] Restart & Recovery CLEAN_SYNCHRONIZED: 1 active Algo SL ({sl_rst_id}), 0 duplicate orders.")

        # Clean close
        cls_res = ex_restarted.safe_close_position(symbol, "SHORT", qty, sl_order_id=sl_rst_id)
        assert cls_res["success"]
        time.sleep(0.5)
        assert abs(ex_restarted.get_exchange_positions()[symbol]["amount"]) < 1e-8
        assert len(ex_restarted.get_open_orders(symbol)) == 0

        # -----------------------------------------------------------------
        # 3. Full Ledger Reconciliation (/fapi/v1/income)
        # -----------------------------------------------------------------
        income_rows = ex_restarted.get_income_history(symbol, limit=100)
        by_type = defaultdict(float)
        for row in income_rows:
            by_type[row["incomeType"]] += float(row["income"])
        net_income = sum(by_type.values())
        avail_bal = ex_restarted.get_usdt_balance()
        expected_bal = 5000.0 + net_income
        diff = abs(avail_bal - expected_bal)
        assert diff < 1e-6, f"Ledger mismatch: avail={avail_bal}, expected={expected_bal}"
        print(f"[PASS 3] Ledger Reconciliation EXACT MATCH (diff=${diff:.10f}):")
        for k, v in sorted(by_type.items()):
            print(f"  - {k}: {v:+.8f} USDT")
        print(f"  - 5000.0 + Net Income ({net_income:+.8f}) == availableBalance ({avail_bal:.8f})")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
