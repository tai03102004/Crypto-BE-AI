#!/usr/bin/env python3
"""
Stage 2.3A Live Futures Testnet Validation (2 Full Supervised Round-Trips)
==========================================================================
1. Round-trip 1 (BTCUSDT): scan -> PENDING_APPROVAL -> approve -> SHORT + Algo SL -> exit scan -> approve -> flat.
2. Round-trip 2 (ETHUSDT): scan -> PENDING_APPROVAL -> approve -> SHORT + Algo SL -> exit scan -> approve -> flat.
3. Full /fapi/v1/income ledger reconciliation (diff == $0.0000000000).
"""

import json
import shutil
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from stage2_dev.binance_executor import BinanceExecutor
from stage2_dev.stage2_supervised_e2e import Stage2SupervisedE2E, load_testnet_creds


def get_mark_price(base_url: str, symbol: str) -> float:
    with urllib.request.urlopen(f"{base_url}/fapi/v1/ticker/price?symbol={symbol}", timeout=10) as r:
        return float(json.loads(r.read().decode("utf-8"))["price"])


def make_signal_df(mark_price: float, breakdown: bool, tag: str) -> pd.DataFrame:
    """Builds a 60-bar DataFrame that triggers Donchian 55 SHORT (breakdown=True) or Donchian 20 exit (breakdown=False)."""
    rows = []
    for i in range(60):
        if i < 59:
            c = mark_price
            l = mark_price * 0.995
            h = mark_price * 1.005
        else:
            if breakdown:
                c = mark_price * 0.985  # below 55-bar low
                l = mark_price * 0.980
                h = mark_price * 1.001
            else:
                c = mark_price * 1.020  # above 20-bar high
                l = mark_price * 0.999
                h = mark_price * 1.022
        rows.append({
            "timestamp": f"2026-12-06 {i % 24:02d}:{tag}:00",
            "open": mark_price,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
        })
    return pd.DataFrame(rows)


def run_roundtrip(runner: Stage2SupervisedE2E, ex: BinanceExecutor, symbol: str, tag: str) -> dict:
    mark_p = get_mark_price(ex.base_url, symbol)
    df_in = make_signal_df(mark_p, breakdown=True, tag=tag)

    # 1. Scan & Propose (0 orders sent)
    scan_in = runner.scan_and_propose({symbol: df_in})
    assert scan_in["status"] == "OK" and len(scan_in["new_proposals"]) == 1, f"Scan failed: {scan_in}"
    prop_in = scan_in["new_proposals"][0]
    assert prop_in["action"] == "OPEN_SHORT" and prop_in["symbol"] == symbol

    # 2. Approve & Execute Entry + Algo SL
    res_in = runner.approve_and_execute(prop_in["proposal_id"])
    assert res_in["success"] is True, f"Entry failed: {res_in}"
    time.sleep(0.8)

    # Verify position & Algo SL on Testnet
    pos = ex.get_exchange_positions().get(symbol)
    assert pos and pos["side"] == "SHORT" and abs(pos["amount"]) > 0, f"Position missing: {pos}"
    prot_ok, unprot = runner.verify_all_open_positions_protected()
    assert prot_ok is True, f"Unprotected: {unprot}"

    # 3. Scan Exit (Donchian 20) & Approve Close
    df_out = make_signal_df(mark_p, breakdown=False, tag=f"{int(tag)+1:02d}")
    scan_out = runner.scan_and_propose({symbol: df_out})
    cls_props = [p for p in scan_out["new_proposals"] if p["action"] == "CLOSE_POSITION"]
    assert len(cls_props) == 1, f"Close proposal missing: {scan_out}"
    res_out = runner.approve_and_execute(cls_props[0]["proposal_id"])
    assert res_out["success"] is True, f"Close failed: {res_out}"
    time.sleep(0.8)

    # Verify flat & 0 open/algo orders
    pos_after = ex.get_exchange_positions().get(symbol)
    assert not pos_after or abs(pos_after["amount"]) < 1e-8
    assert len(ex.get_open_orders(symbol)) == 0
    return {"symbol": symbol, "entry_qty": res_in["executed_qty"], "sl_id": res_in["sl_order_id"], "closed": True}


def main():
    env = load_testnet_creds()
    ex = BinanceExecutor(env["FUTURES_TESTNET_API_KEY"], env["FUTURES_TESTNET_API_SECRET"], mode="TESTNET", market_type="FUTURES")
    tmp_dir = Path(tempfile.mkdtemp(prefix="s23a_live_"))
    try:
        runner = Stage2SupervisedE2E(executor=ex, logs_dir=tmp_dir)
        r1 = run_roundtrip(runner, ex, "BTCUSDT", "10")
        print("[PASS 2.3A Round-Trip 1]", r1)
        r2 = run_roundtrip(runner, ex, "ETHUSDT", "20")
        print("[PASS 2.3A Round-Trip 2]", r2)

        # Full ledger reconciliation from Nov 29
        start_ms = int(datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        rows = ex.session.get(f"{ex.base_url}/fapi/v1/income", params=ex._sign_params({"startTime": start_ms, "limit": 1000}), timeout=10).json()
        by_type = defaultdict(float)
        for row in rows:
            by_type[row["incomeType"]] += float(row["income"])
        acct = ex.session.get(f"{ex.base_url}/fapi/v2/account", params=ex._sign_params({}), timeout=10).json()
        wallet_bal = float(acct["totalWalletBalance"])
        net_trading = sum(v for k, v in by_type.items() if k != "TRANSFER")
        diff = wallet_bal - (5000.0 + net_trading)
        assert abs(diff) < 1e-6, f"Ledger diff={diff}"
        print(f"[PASS 2.3A Ledger] wallet=${wallet_bal:.8f}, diff=${diff:.10f}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
