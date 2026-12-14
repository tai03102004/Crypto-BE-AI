#!/usr/bin/env python3
"""
Controlled Futures Testnet Verification Suite for Stage 2 (stage2_dev/)
=======================================================================
- Uses FUTURES_TESTNET_API_KEY / FUTURES_TESTNET_API_SECRET from .env
- Connects ONLY to https://testnet.binancefuture.com (never Live, never Stage 1)
- Uses isolated temp state files; never touches deploy_stage_a/logs/
"""

import json
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.paper_portfolio import DualPaperPortfolio
from stage2_dev.reconciliation_engine import ReconciliationEngine


def load_testnet_creds():
    env = {}
    for line in Path(".env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("\"'")
    key = env.get("FUTURES_TESTNET_API_KEY")
    sec = env.get("FUTURES_TESTNET_API_SECRET")
    if not key or not sec:
        raise RuntimeError("FUTURES_TESTNET_API_KEY / FUTURES_TESTNET_API_SECRET missing in .env")
    return key, sec


def get_testnet_mark_price(base_url: str, symbol: str) -> float:
    url = f"{base_url}/fapi/v1/ticker/price?symbol={symbol}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return float(json.loads(resp.read().decode("utf-8"))["price"])


def main():
    key, sec = load_testnet_creds()
    ex = BinanceExecutor(api_key=key, api_secret=sec, mode="TESTNET", market_type="FUTURES")
    assert ex.base_url == "https://testnet.binancefuture.com"

    tmp_dir = Path(tempfile.mkdtemp(prefix="stage2_testnet_"))
    state_file = tmp_dir / "testnet_runner_state.json"
    paper_file = tmp_dir / "testnet_paper_state.json"

    symbol = "BTCUSDT"
    qty = 0.002
    results = {}

    try:
        start_bal = ex.get_usdt_balance()
        pos_mode = ex.get_position_mode()
        mark_p = get_testnet_mark_price(ex.base_url, symbol)
        print(f"=== TESTNET INIT === url={ex.base_url} mode={pos_mode} bal=${start_bal:.2f} BTC=${mark_p:.2f}")

        # Ensure clean starting state for BTCUSDT
        init_pos = ex.get_exchange_positions().get(symbol)
        if init_pos and abs(init_pos["amount"]) > 0:
            raise RuntimeError(f"BTCUSDT already has open position on Testnet: {init_pos}")

        # -----------------------------------------------------------------
        # 1. LONG Entry + Native Stop Loss + Verification
        # -----------------------------------------------------------------
        sl_1 = ex.format_price(symbol, mark_p * 0.97)
        cid_long = f"t2_long_{int(time.time())}"
        res_long = ex.atomic_market_entry_with_stop(symbol, "LONG", qty, sl_1, client_order_id=cid_long)
        assert res_long["success"] is True, f"LONG entry failed: {res_long}"
        sl_id_1 = res_long["sl_order_id"]

        pos_after_long = ex.get_exchange_positions().get(symbol)
        assert pos_after_long and abs(pos_after_long["amount"] - qty) < 1e-6, f"Unexpected pos: {pos_after_long}"
        open_ords_1 = ex.get_open_orders(symbol)
        assert any(str(o["orderId"]) == str(sl_id_1) for o in open_ords_1)
        results["1_long_entry_and_stop"] = {
            "pass": True, "qty": pos_after_long["amount"], "entry_price": pos_after_long["entry_price"], "sl_id": sl_id_1, "sl_price": sl_1
        }
        print(f"[PASS 1] LONG {qty} BTC @ ${pos_after_long['entry_price']:.2f}, SL={sl_id_1} @ ${sl_1:.2f}")

        # -----------------------------------------------------------------
        # 2. Breakeven Place-Before-Cancel (Coexistence + Rejected SL preserves old SL)
        # -----------------------------------------------------------------
        # 2A: Rejected replacement (-2021 immediate trigger: stop above current mark for LONG)
        bad_sl_price = ex.format_price(symbol, mark_p * 1.02)
        rep_bad = ex.replace_stop_loss_safe(symbol, "LONG", qty, bad_sl_price, old_sl_order_id=sl_id_1, client_order_id=f"t2_bad_{int(time.time())}")
        assert rep_bad["success"] is False and rep_bad["kept_old_stop"] is True
        assert ex.verify_order_status(symbol, sl_id_1) is True, "Old SL was lost on failed replacement!"

        # 2B: Valid Place-Before-Cancel tighter stop (-1.5%)
        sl_2 = ex.format_price(symbol, mark_p * 0.985)
        rep_ok = ex.replace_stop_loss_safe(symbol, "LONG", qty, sl_2, old_sl_order_id=sl_id_1, client_order_id=f"t2_be_{int(time.time())}")
        assert rep_ok["success"] is True, f"Place-Before-Cancel failed: {rep_ok}"
        sl_id_2 = rep_ok["sl_order_id"]
        assert ex.verify_order_status(symbol, sl_id_2) is True
        assert ex.verify_order_status(symbol, sl_id_1) is False
        results["2_breakeven_place_before_cancel"] = {
            "pass": True, "old_sl_preserved_on_reject": True, "new_sl_id": sl_id_2, "new_sl_price": sl_2
        }
        print(f"[PASS 2] Breakeven Place-Before-Cancel verified: old={sl_id_1} canceled AFTER new={sl_id_2} verified; reject kept old SL active.")

        # -----------------------------------------------------------------
        # 3. Partial Close + Mid-Close Position Shrink via safe_close_position
        # -----------------------------------------------------------------
        part_res = ex.place_market_sell(symbol, 0.001, client_order_id=f"t2_part_{int(time.time())}")
        assert part_res.get("status") in ["FILLED", "NEW"]
        time.sleep(0.5)
        # Now only 0.001 remains, but pass qty=0.002 to test live exchange shrink adaptation!
        close_res = ex.safe_close_position(symbol, "LONG", qty, sl_order_id=sl_id_2, client_order_id=f"t2_cls_{int(time.time())}")
        assert close_res["success"] is True, f"safe_close_position failed: {close_res}"
        time.sleep(0.5)
        pos_flat = ex.get_exchange_positions().get(symbol)
        assert not pos_flat or abs(pos_flat["amount"]) < 1e-8
        assert len(ex.get_open_orders(symbol)) == 0
        results["3_partial_close_and_sl_cleanup"] = {
            "pass": True, "closed_qty_adapted": close_res["closed_qty"], "sl_canceled": close_res["sl_canceled"]
        }
        print(f"[PASS 3] Partial close + safe_close_position adapted to 0.001 remaining, position flat, SL canceled.")

        # -----------------------------------------------------------------
        # 4. SHORT Entry + Orphan Adoption & Missing-SL Reconciliation
        # -----------------------------------------------------------------
        mark_p2 = get_testnet_mark_price(ex.base_url, symbol)
        sl_short = ex.format_price(symbol, mark_p2 * 1.03)
        res_short = ex.atomic_market_entry_with_stop(symbol, "SHORT", qty, sl_short, client_order_id=f"t2_sh_{int(time.time())}")
        assert res_short["success"] is True, f"SHORT entry failed: {res_short}"
        sl_short_id = res_short["sl_order_id"]

        # Cancel SL to simulate missing stop & run ReconciliationEngine with empty local state (orphan + missing SL!)
        ex.cancel_order(symbol, sl_short_id)
        time.sleep(0.5)
        state_file.write_text(json.dumps({"active_trades": {}, "processed_signals": []}))
        rec = ReconciliationEngine(executor=ex, state_file=state_file)
        rep = rec.reconcile()
        assert rep.success is True and rep.status == "ISSUES_HEALED" and rep.trading_permitted is True
        adopted = [t for t in rep.synced_trades.values() if t.get("asset") == symbol][0]
        healed_sl_id = adopted["sl_order_id"]
        assert ex.verify_order_status(symbol, healed_sl_id) is True

        # Clean close SHORT
        close_short = ex.safe_close_position(symbol, "SHORT", qty, sl_order_id=healed_sl_id, client_order_id=f"t2_shcls_{int(time.time())}")
        assert close_short["success"] is True
        time.sleep(0.5)
        pos_flat_2 = ex.get_exchange_positions().get(symbol)
        assert not pos_flat_2 or abs(pos_flat_2["amount"]) < 1e-8
        assert len(ex.get_open_orders(symbol)) == 0
        results["4_short_and_orphan_reconciliation"] = {
            "pass": True, "adopted_side": adopted["side"], "healed_sl_id": healed_sl_id, "closed_cleanly": True
        }
        print(f"[PASS 4] SHORT + Orphan adoption + Missing-SL auto-heal ({healed_sl_id}) + Clean close verified.")

        # -----------------------------------------------------------------
        # 5. userTrades & Funding Income Reconciliation
        # -----------------------------------------------------------------
        user_trades = ex.get_recent_user_trades(symbol, limit=10)
        funding_events = ex.get_funding_income(symbol, limit=10)
        pp = DualPaperPortfolio(initial_capital=1000.0, state_file=paper_file)
        applied_f = pp.reconcile_funding_events(funding_events)
        applied_f_again = pp.reconcile_funding_events(funding_events)
        assert applied_f_again == 0
        end_bal = ex.get_usdt_balance()
        results["5_user_trades_and_funding"] = {
            "pass": True,
            "recent_user_trades_count": len(user_trades),
            "funding_events_count": len(funding_events),
            "idempotent_reapply": applied_f_again == 0,
            "start_balance": start_bal,
            "end_balance": end_bal,
        }
        print(f"[PASS 5] userTrades={len(user_trades)}, funding_events={len(funding_events)}, idempotent=True, end_bal=${end_bal:.2f}")
        print("\n=== ALL 5 FUTURES TESTNET SCENARIOS PASSED ===")
        print(json.dumps(results, indent=2))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
