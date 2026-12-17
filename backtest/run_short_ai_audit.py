import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

import json
import joblib
import numpy as np
import pandas as pd
from backtest.data.loader import DataLoader
from deploy_stage_a.feature_extractor import FeatureExtractor
from backtest.strategies.donchian_breakout import DonchianShortBreakoutStrategy
from backtest.engine.backtester import Backtester


def run_short_ai_audit():
    print("=" * 95)
    print("  PHASE 2: SHORT AI-FILTERED AUDIT & RIDGE SCORE DISTRIBUTION")
    print("  Evaluating Parity Transform Inference on 2022-2026 Breakdown Trades")
    print("=" * 95)

    models_dir = Path("deploy_stage_a/models")
    scaler = joblib.load(models_dir / "frozen_scaler_v1.joblib")
    model = joblib.load(models_dir / "frozen_ridge_v1.joblib")
    with open(models_dir / "model_manifest.json") as f:
        manifest = json.load(f)

    features_list = manifest["features"]["all_features"]
    threshold = float(manifest["decision_rule"]["threshold_r"])

    extractor = FeatureExtractor(entry_period=55, exit_period=20, atr_period=14, atr_multiplier=2.0)
    assets = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]

    # Load BTC for macro context
    btc_loader = DataLoader(symbol="BTCUSDT", interval="4h")
    btc_df = btc_loader.load(start_date="2022-01-01", end_date="2026-10-02", fill_missing=True)

    all_short_trades = []

    for sym in assets:
        loader = DataLoader(symbol=sym, interval="4h")
        df = loader.load(start_date="2022-01-01", end_date="2026-10-02", fill_missing=True)
        strat = DonchianShortBreakoutStrategy(entry_period=55, exit_period=20, atr_multiplier=2.0)
        bt = Backtester(strategy=strat, initial_capital=1000.0, risk_per_trade_pct=0.01)
        res = bt.run(df, warmup_bars=60)
        trades = res["trades"]

        # For each trade, extract features at entry bar t
        for t in trades:
            # find index of bar prior to entry_time
            matching_idx = df[df["timestamp"] <= t.entry_time].index
            if len(matching_idx) < 60:
                continue
            t_idx = matching_idx[-1]

            feat_dict = extractor.extract_features_at_t(
                t_idx=t_idx,
                df=df,
                btc_df=btc_df,
                direction="SHORT"
            )

            feat_vec = np.array([[feat_dict[col] for col in features_list]])
            scaled_vec = scaler.transform(feat_vec)
            pred_r = float(model.predict(scaled_vec)[0])

            # compute realized R (1R = 1% of $1,000 capital = $10.00 risk budget)
            initial_risk_usd = 10.0
            realized_r = t.pnl / initial_risk_usd

            all_short_trades.append({
                "symbol": sym,
                "entry_time": str(t.entry_time),
                "exit_time": str(t.exit_time),
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "exit_reason": t.exit_reason,
                "pnl": t.pnl,
                "realized_r": realized_r,
                "pred_r": pred_r,
                "ai_decision": "PASS" if pred_r >= threshold else "VETO"
            })

    short_df = pd.DataFrame(all_short_trades)
    print(f"\nTotal Extracted SHORT Trades: {len(short_df)}")

    # Distribution of Ridge Scores
    print("\n--- RIDGE PREDICTED R DISTRIBUTION FOR SHORT ---")
    print(f"  Mean Score:   {short_df['pred_r'].mean():>+7.4f}R")
    print(f"  Std Dev:      {short_df['pred_r'].std():>7.4f}R")
    print(f"  Min Score:    {short_df['pred_r'].min():>+7.4f}R")
    print(f"  25th Pct:     {short_df['pred_r'].quantile(0.25):>+7.4f}R")
    print(f"  Median (50%): {short_df['pred_r'].median():>+7.4f}R")
    print(f"  75th Pct:     {short_df['pred_r'].quantile(0.75):>+7.4f}R")
    print(f"  Max Score:    {short_df['pred_r'].max():>+7.4f}R")
    print(f"  Threshold (theta): {threshold:>+7.4f}R")

    # Baseline vs AI Filtered on SHORT
    base_n = len(short_df)
    base_wr = (short_df["pnl"] > 0).mean() * 100
    base_pnl = short_df["pnl"].sum()
    base_r = short_df["realized_r"].mean()

    pass_df = short_df[short_df["ai_decision"] == "PASS"]
    veto_df = short_df[short_df["ai_decision"] == "VETO"]

    pass_n = len(pass_df)
    pass_wr = (pass_df["pnl"] > 0).mean() * 100 if pass_n > 0 else 0.0
    pass_pnl = pass_df["pnl"].sum()
    pass_r = pass_df["realized_r"].mean() if pass_n > 0 else 0.0

    veto_n = len(veto_df)
    veto_wr = (veto_df["pnl"] > 0).mean() * 100 if veto_n > 0 else 0.0
    veto_pnl = veto_df["pnl"].sum()
    veto_r = veto_df["realized_r"].mean() if veto_n > 0 else 0.0
    missed_profit = veto_df["realized_r"].sum()

    print("\n--- SHORT PERFORMANCE: BASELINE vs AI-FILTERED ---")
    print(f"  Baseline SHORT:    N = {base_n:>3} | WinRate = {base_wr:>5.1f}% | Net PnL = ${base_pnl:>+8.2f} | Exp R = {base_r:>+6.3f}R")
    print(f"  AI-Filtered SHORT: N = {pass_n:>3} | WinRate = {pass_wr:>5.1f}% | Net PnL = ${pass_pnl:>+8.2f} | Exp R = {pass_r:>+6.3f}R")
    print(f"  Vetoed SHORT:      N = {veto_n:>3} | WinRate = {veto_wr:>5.1f}% | Net PnL = ${veto_pnl:>+8.2f} | Exp R = {veto_r:>+6.3f}R")
    print(f"  Missed Profit (Sum of Vetoed R): {missed_profit:>+7.3f}R")

    # Out-of-sample breakdown (2025-2026 only)
    short_df["year"] = pd.to_datetime(short_df["entry_time"]).dt.year
    oos_short = short_df[short_df["year"] >= 2025]
    oos_pass = oos_short[oos_short["ai_decision"] == "PASS"]
    oos_veto = oos_short[oos_short["ai_decision"] == "VETO"]

    print("\n--- OOS (2025-2026) SHORT EVALUATION ---")
    print(f"  OOS Baseline:    N = {len(oos_short):>3} | WinRate = {(oos_short['pnl']>0).mean()*100:>5.1f}% | Net PnL = ${oos_short['pnl'].sum():>+8.2f} | Exp R = {oos_short['realized_r'].mean():>+6.3f}R")
    print(f"  OOS AI-Filtered: N = {len(oos_pass):>3} | WinRate = {(oos_pass['pnl']>0).mean()*100:>5.1f}% | Net PnL = ${oos_pass['pnl'].sum():>+8.2f} | Exp R = {oos_pass['realized_r'].mean():>+6.3f}R")
    print(f"  OOS Vetoed:      N = {len(oos_veto):>3} | WinRate = {(oos_veto['pnl']>0).mean()*100:>5.1f}% | Net PnL = ${oos_veto['pnl'].sum():>+8.2f} | Missed Profit = {oos_veto['realized_r'].sum():>+6.3f}R")


if __name__ == "__main__":
    run_short_ai_audit()
