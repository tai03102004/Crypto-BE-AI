#!/usr/bin/env python3
"""
Stage 2.2 Initial Multi-Position (BTC + ETH) Recovery Test on Futures Testnet
=============================================================================
1. Opens tiny LONG 0.002 BTCUSDT + SHORT 0.02 ETHUSDT with native Algo STOP_MARKETs.
2. Persists state to stage2_dev/logs/stage2_soak_runner_state.json.
3. Simulates process restart (fresh BinanceExecutor + ReconciliationEngine) and verifies:
   - CLEAN_SYNCHRONIZED across BOTH positions and BOTH Algo SLs.
   - 0 duplicate orders / 0 duplicate SLs.
4. Leaves the two tiny hedged Testnet positions protected by Algo SLs so the Stage 2.2
   soak daemon can capture real 8H FUNDING_FEE events at 08:00 / 16:00 / 00:00 UTC.
"""

import json
import urllib.request
from pathlib import Path

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.reconciliation_engine import ReconciliationEngine
from stage2_dev.stage2_soak_daemon import LOGS_DIR, load_testnet_creds


def get_mark_price(base_url: str, symbol: str) -> float:
    with urllib.request.urlopen(f"{base_url}/fapi/v1/ticker/price?symbol={symbol}", timeout=10) as r:
        return float(json.loads(r.read().decode("utf-8"))["price"])


def main():
    env = load_testnet_creds()
    ex = BinanceExecutor(
        api_key=env["FUTURES_TESTNET_API_KEY"],
        api_secret=env["FUTURES_TESTNET_API_SECRET"],
        mode="TESTNET",
        market_type="FUTURES",
    )
    state_file = LOGS_DIR / "stage2_soak_runner_state.json"

    btc_p = get_mark_price(ex.base_url, "BTCUSDT")
    eth_p = get_mark_price(ex.base_url, "ETHUSDT")
    btc_sl = ex.format_price("BTCUSDT", btc_p * 0.95)
    eth_sl = ex.format_price("ETHUSDT", eth_p * 1.05)

    r_btc = ex.atomic_market_entry_with_stop("BTCUSDT", "LONG", 0.002, btc_sl, client_order_id="s22_btc_soak_01")
    assert r_btc["success"], f"BTC entry failed: {r_btc}"
    r_eth = ex.atomic_market_entry_with_stop("ETHUSDT", "SHORT", 0.02, eth_sl, client_order_id="s22_eth_soak_01")
    assert r_eth["success"], f"ETH entry failed: {r_eth}"

    state_file.write_text(json.dumps({
        "active_trades": {
            "BTCUSDT_soak": {
                "asset": "BTCUSDT", "side": "LONG", "size": 0.002,
                "entry_price": btc_p, "stop_loss": btc_sl, "sl_order_id": r_btc["sl_order_id"],
            },
            "ETHUSDT_soak": {
                "asset": "ETHUSDT", "side": "SHORT", "size": 0.02,
                "entry_price": eth_p, "stop_loss": eth_sl, "sl_order_id": r_eth["sl_order_id"],
            },
        },
        "processed_signals": ["s22_btc_soak_01", "s22_eth_soak_01"],
    }, indent=2))

    # Simulate process restart with fresh executor & reconciler
    ex2 = BinanceExecutor(
        api_key=env["FUTURES_TESTNET_API_KEY"],
        api_secret=env["FUTURES_TESTNET_API_SECRET"],
        mode="TESTNET",
        market_type="FUTURES",
    )
    rec = ReconciliationEngine(executor=ex2, state_file=state_file)
    rep = rec.reconcile()
    assert rep.success and rep.status == "CLEAN_SYNCHRONIZED", f"Multi-pos reconcile failed: {rep}"
    assert rep.exchange_positions_count == 2
    assert rep.active_stops_count == 2
    assert len(rep.issues_detected) == 0 and len(rep.actions_taken) == 0
    print(f"[PASS] Multi-Position Recovery CLEAN_SYNCHRONIZED: 2 positions (BTC LONG + ETH SHORT), 2 Algo SLs, 0 duplicates.")


if __name__ == "__main__":
    main()
