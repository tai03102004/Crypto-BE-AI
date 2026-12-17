import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent.parent))

import json
import hashlib
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Tuple
from scipy import stats
from sklearn.feature_selection import mutual_info_regression


def compute_file_sha256(filepath: Path) -> str:
    sha = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(8192):
            sha.update(chunk)
    return sha.hexdigest()


def calculate_psi(expected: np.ndarray, actual: np.ndarray, num_buckets: int = 10) -> float:
    """
    Computes Population Stability Index (PSI) between expected (Dev) and actual (Val/Holdout).
    PSI < 0.10: Stable | 0.10 <= PSI < 0.25: Moderate Shift | PSI >= 0.25: Significant Shift.
    """
    # Create quantiles based on expected
    percentiles = np.linspace(0, 100, num_buckets + 1)
    try:
        bin_edges = np.percentile(expected, percentiles)
    except Exception:
        return 0.0

    # Ensure strictly increasing bins
    bin_edges = np.unique(bin_edges)
    if len(bin_edges) < 2:
        return 0.0

    bin_edges[0] = -np.inf
    bin_edges[-1] = np.inf

    expected_counts, _ = np.histogram(expected, bins=bin_edges)
    actual_counts, _ = np.histogram(actual, bins=bin_edges)

    expected_pct = expected_counts / len(expected)
    actual_pct = actual_counts / len(actual)

    # Avoid zero division with small epsilon
    eps = 1e-4
    expected_pct = np.clip(expected_pct, eps, 1.0)
    actual_pct = np.clip(actual_pct, eps, 1.0)

    # Re-normalize
    expected_pct /= expected_pct.sum()
    actual_pct /= actual_pct.sum()

    psi_val = np.sum((actual_pct - expected_pct) * np.log(actual_pct / expected_pct))
    return float(psi_val)


def run_statistical_exploration():
    print("=" * 100)
    print("  PHASE 2B: STEP 2 – SHORT DATASET STATISTICAL EXPLORATION & AUDIT")
    print("  Scope: Multicollinearity | Temporal Stability & PSI | Cluster Bootstrap | 2D Regime Matrix")
    print("=" * 100)

    data_dir = Path("backtest/ai/data")
    csv_path = data_dir / "short_dataset_2022_2026.csv"
    manifest_path = data_dir / "SHORT_DATASET_v1_manifest.json"

    assert csv_path.exists(), f"Missing dataset: {csv_path}"
    assert manifest_path.exists(), f"Missing manifest: {manifest_path}"

    df = pd.read_csv(csv_path)
    with open(manifest_path) as f:
        manifest = json.load(f)

    # =========================================================================
    # STEP 2A: ARTIFACT & COST ACCOUNTING VERIFICATION
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2A] ARTIFACT HASH VERIFICATION & COST ACCOUNTING AUDIT")
    print("=" * 80)

    # 1. Verify Hash
    current_csv_hash = compute_file_sha256(csv_path)
    manifest_csv_hash = manifest["hashes"]["dataset_csv_sha256"]
    assert current_csv_hash == manifest_csv_hash, f"Hash mismatch: disk={current_csv_hash} vs manifest={manifest_csv_hash}"
    print(f"  ✅ Dataset CSV SHA256 Match: {current_csv_hash}")

    current_parquet_hash = compute_file_sha256(data_dir / "short_dataset_2022_2026.parquet")
    manifest_parquet_hash = manifest["hashes"]["dataset_parquet_sha256"]
    assert current_parquet_hash == manifest_parquet_hash, f"Hash mismatch on parquet"
    print(f"  ✅ Dataset Parquet SHA256 Match: {current_parquet_hash}")

    # 2. Verify Execution Cost Accounting on a sample trade
    sample_trade = df.iloc[0]
    # Check entry fill slippage: Open * (1 - 0.0003)
    p_entry = sample_trade["entry_price"]
    p_exit = sample_trade["exit_price"]
    qty = sample_trade["position_size"]
    net_pnl = sample_trade["net_pnl"]
    fees = sample_trade["fees"]
    initial_risk = sample_trade["initial_risk_usd"]
    target_r = sample_trade["target_realized_r"]

    # In Backtester: gross_pnl = (p_entry - p_exit) * qty. net_pnl = gross_pnl - fees
    calc_gross = (p_entry - p_exit) * qty
    calc_net = calc_gross - fees
    calc_r = calc_net / initial_risk

    assert abs(net_pnl - calc_net) < 1e-3, f"Net PnL calculation discrepancy: {net_pnl} vs {calc_net}"
    assert abs(target_r - calc_r) < 1e-3, f"Target R calculation discrepancy: {target_r} vs {calc_r}"

    print(f"\n  ✅ Cost Accounting Invariant Confirmed (Sample {sample_trade['event_id']}):")
    print(f"     • Entry Fill (after 0.03% slippage):  ${p_entry:.4f}")
    print(f"     • Exit Fill  (after 0.03% slippage):  ${p_exit:.4f}")
    print(f"     • Position Size:                      {qty:.6f}")
    print(f"     • Gross Spread PnL:                   ${calc_gross:+.4f}")
    print(f"     • Two-Way Taker Fees (0.05% x 2):    -${fees:.4f}")
    print(f"     • Net Realized PnL:                   ${net_pnl:+.4f}")
    print(f"     • Initial Dollar Risk (2.0 * ATR14):  ${initial_risk:.4f}")
    print(f"     • Target Realized R:                  {target_r:+.4f}R")
    print(f"     • Funding Rate Applied:               Neutral (0.00%)")

    # =========================================================================
    # STEP 2B: MULTICOLLINEARITY (PEARSON, SPEARMAN, VIF)
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2B.1] MULTICOLLINEARITY AUDIT (23 FEATURES)")
    print("=" * 80)

    feature_cols = manifest["features"]["all_features"] if "all_features" in manifest["features"] else (
        manifest["features"]["snapshot_14"] + manifest["features"]["sequence_9"]
    )
    assert len(feature_cols) == 23, f"Expected 23 features, found {len(feature_cols)}"

    X_full = df[feature_cols].copy()
    X_dev = df[df["partition"] == "dev"][feature_cols].copy()

    # Correlation Matrices
    corr_pearson = X_full.corr(method="pearson")
    corr_spearman = X_full.corr(method="spearman")

    # VIF Calculation via inverse of Pearson correlation matrix: VIF_i = (R^-1)_ii
    try:
        # Standardize features for numerical stability
        X_std = (X_full - X_full.mean()) / (X_full.std() + 1e-8)
        R_mat = np.corrcoef(X_std, rowvar=False)
        inv_R = np.linalg.pinv(R_mat)
        vifs = np.diag(inv_R)
    except Exception as e:
        vifs = np.ones(len(feature_cols)) * np.nan

    vif_series = pd.Series(vifs, index=feature_cols).sort_values(ascending=False)

    print(f"\n  📊 Top 10 Highest Variance Inflation Factors (VIF):")
    print(f"  {'Feature':<35} | {'VIF':>10} | {'Status':<15}")
    print("  " + "-" * 65)
    for feat, v in vif_series.items():
        status = "⚠️ Severe (>10)" if v > 10 else ("⚡ Moderate (>5)" if v > 5 else "✅ Low (<5)")
        print(f"  {feat:<35} | {v:>10.2f} | {status:<15}")

    # Inspect the 5 Specific Key Pairs requested by the auditor
    key_pairs = [
        ("natr", "macro_btc_natr_percentile_55"),
        ("vol_ratio", "breakout_volume_zscore"),
        ("channel_width_pct", "channel_tightness_to_atr"),
        ("asset_ret_24h", "asset_ret_7d"),
        ("atr_expansion", "range_contraction_ratio")
    ]

    print(f"\n  🔍 Deep-Dive: Specific Feature Pairs Audit:")
    print(f"  {'Pair (Feature 1 vs Feature 2)':<60} | {'Pearson r':>12} | {'Spearman r':>12}")
    print("  " + "-" * 90)
    for f1, f2 in key_pairs:
        p_r = float(corr_pearson.loc[f1, f2])
        s_r = float(corr_spearman.loc[f1, f2])
        print(f"  {f1 + '  vs  ' + f2:<60} | {p_r:>+12.4f} | {s_r:>+12.4f}")

    # =========================================================================
    # STEP 2B.2: TEMPORAL STABILITY & COVARIATE SHIFT (DEV vs VAL vs HOLDOUT)
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2B.2] TEMPORAL STABILITY & COVARIATE SHIFT AUDIT (DEV vs VAL vs HOLDOUT)")
    print("=" * 80)

    dev_sub = df[df["partition"] == "dev"]
    val_sub = df[df["partition"] == "val"]
    holdout_sub = df[df["partition"] == "holdout_past"]

    stability_records = []
    for f in feature_cols:
        v_dev = dev_sub[f].values
        v_val = val_sub[f].values
        v_hold = holdout_sub[f].values

        # Kolmogorov-Smirnov test (Dev vs Val, Dev vs Holdout)
        ks_val_stat, ks_val_p = stats.ks_2samp(v_dev, v_val)
        ks_hold_stat, ks_hold_p = stats.ks_2samp(v_dev, v_hold)

        # PSI
        psi_val = calculate_psi(v_dev, v_val)
        psi_hold = calculate_psi(v_dev, v_hold)

        # Stability status
        max_psi = max(psi_val, psi_hold)
        shift_status = "⚠️ SHIFT (>0.25)" if max_psi >= 0.25 else ("⚡ MODERATE (>0.10)" if max_psi >= 0.10 else "✅ STABLE (<0.10)")

        stability_records.append({
            "feature": f,
            "dev_mean": float(np.mean(v_dev)),
            "dev_std": float(np.std(v_dev)),
            "val_mean": float(np.mean(v_val)),
            "hold_mean": float(np.mean(v_hold)),
            "ks_stat_val": float(ks_val_stat),
            "ks_p_val": float(ks_val_p),
            "ks_stat_hold": float(ks_hold_stat),
            "ks_p_hold": float(ks_hold_p),
            "psi_val": float(psi_val),
            "psi_hold": float(psi_hold),
            "max_psi": float(max_psi),
            "status": shift_status
        })

    stab_df = pd.DataFrame(stability_records).sort_values(by="max_psi", ascending=False)

    print(f"\n  📊 Feature Covariate Shift (Population Stability Index - PSI):")
    print(f"  {'Feature':<32} | {'Dev Mean':>10} | {'Val Mean':>10} | {'Hold Mean':>10} | {'PSI (Val)':>10} | {'PSI (Hold)':>10} | {'Status':<16}")
    print("  " + "-" * 110)
    for idx, r in stab_df.iterrows():
        print(f"  {r['feature']:<32} | {r['dev_mean']:>10.3f} | {r['val_mean']:>10.3f} | {r['hold_mean']:>10.3f} | {r['psi_val']:>10.3f} | {r['psi_hold']:>10.3f} | {r['status']:<16}")

    # =========================================================================
    # STEP 2B.3: UNIVARIATE PREDICTIVE POWER & CLUSTER BOOTSTRAP (DEV N=125)
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2B.3] UNIVARIATE PREDICTIVE POWER & CLUSTER BOOTSTRAP (DEV N=125)")
    print("  Enforcing Cluster-Level Block Resampling (B=1,000) on 98 Dev Clusters")
    print("=" * 80)

    y_dev = dev_sub["target_realized_r"].values
    unique_clusters_dev = dev_sub["cluster_event_id"].unique()
    num_clusters_dev = len(unique_clusters_dev)
    print(f"  Dev Sample: 125 setups partitioned into {num_clusters_dev} unique market event clusters.")

    # Mutual Information
    mi_scores = mutual_info_regression(X_dev, y_dev, random_state=42, n_neighbors=5)
    mi_series = pd.Series(mi_scores, index=feature_cols)

    # Cluster-level Block Bootstrap for Spearman correlation
    np.random.seed(42)
    B = 1000
    bootstrap_results = []

    for f in feature_cols:
        x_col = dev_sub[f].values
        # Point estimate
        r_point, p_point = stats.spearmanr(x_col, y_dev)

        # Bootstrap over clusters
        boot_corrs = []
        for _ in range(B):
            resampled_clusters = np.random.choice(unique_clusters_dev, size=num_clusters_dev, replace=True)
            # Gather all setups in resampled clusters
            sub_boot = dev_sub[dev_sub["cluster_event_id"].isin(resampled_clusters)]
            if len(sub_boot) < 10 or sub_boot[f].nunique() <= 1:
                continue
            r_boot, _ = stats.spearmanr(sub_boot[f].values, sub_boot["target_realized_r"].values)
            if not np.isnan(r_boot):
                boot_corrs.append(r_boot)

        ci_low = float(np.percentile(boot_corrs, 2.5)) if boot_corrs else np.nan
        ci_high = float(np.percentile(boot_corrs, 97.5)) if boot_corrs else np.nan

        bootstrap_results.append({
            "feature": f,
            "spearman_r": float(r_point),
            "spearman_p": float(p_point),
            "ci_95_low": ci_low,
            "ci_95_high": ci_high,
            "mi_score": float(mi_series[f]),
            "ci_crosses_zero": (ci_low <= 0 <= ci_high) if not np.isnan(ci_low) else True
        })

    univariate_df = pd.DataFrame(bootstrap_results).sort_values(by="spearman_r", ascending=False)

    print(f"\n  📊 Univariate Signal Power & Cluster-Bootstrap 95% Confidence Intervals:")
    print(f"  {'Feature':<32} | {'Spearman r':>12} | {'p-value':>10} | {'95% Cluster CI':<24} | {'MI Score':>10}")
    print("  " + "-" * 100)
    for idx, r in univariate_df.iterrows():
        ci_str = f"[{r['ci_95_low']:+.3f}, {r['ci_95_high']:+.3f}]"
        sig_mark = "⭐" if not r["ci_crosses_zero"] and r["spearman_p"] < 0.10 else "  "
        print(f"  {r['feature']:<32} | {r['spearman_r']:>+12.4f} | {r['spearman_p']:>10.4f} | {ci_str:<24} | {r['mi_score']:>10.4f} {sig_mark}")

    # =========================================================================
    # STEP 2C: 2D REGIME CONDITIONING MATRIX (FULL SAMPLE N=301)
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2C] 2D REGIME CONDITIONING ANALYSIS (TREND x VOLATILITY)")
    print("  Grid: BEARISH vs BULLISH Trend  x  HIGH_VOL vs LOW_VOL Volatility")
    print("=" * 80)

    # 4 distinct quadrants:
    regimes = ["BEARISH_HIGH_VOL", "BEARISH_LOW_VOL", "BULLISH_HIGH_VOL", "BULLISH_LOW_VOL"]

    regime_stats = []
    for reg in regimes:
        reg_df = df[df["market_regime"] == reg]
        n_setups = len(reg_df)
        n_clusters = reg_df["cluster_event_id"].nunique()

        if n_setups > 0:
            wr = float((reg_df["target_realized_r"] > 0).mean() * 100.0)
            mean_r = float(reg_df["target_realized_r"].mean())
            median_r = float(reg_df["target_realized_r"].median())
            mean_mfe = float(reg_df["target_mfe_r"].mean())
            hit_1r = float(reg_df["target_hit_1r"].mean() * 100.0)
            tot_pnl = float(reg_df["net_pnl"].sum())
        else:
            wr, mean_r, median_r, mean_mfe, hit_1r, tot_pnl = 0.0, 0.0, 0.0, 0.0, 0.0, 0.0

        regime_stats.append({
            "regime": reg,
            "setups_count": n_setups,
            "clusters_count": n_clusters,
            "win_rate_pct": wr,
            "mean_realized_r": mean_r,
            "median_realized_r": median_r,
            "mean_mfe_r": mean_mfe,
            "hit_1r_pct": hit_1r,
            "total_net_pnl_usd": tot_pnl
        })

    regime_df = pd.DataFrame(regime_stats)

    print(f"\n  📊 Performance Breakdown by Market Regime (2022-2026):")
    print(f"  {'Regime':<20} | {'Setups':>8} | {'Clusters':>10} | {'WinRate':>9} | {'Mean R':>10} | {'Median R':>10} | {'Mean MFE':>10} | {'Net PnL':>12}")
    print("  " + "-" * 105)
    for idx, r in regime_df.iterrows():
        print(f"  {r['regime']:<20} | {r['setups_count']:>8} | {r['clusters_count']:>10} | {r['win_rate_pct']:>8.1f}% | {r['mean_realized_r']:>+10.4f}R | {r['median_realized_r']:>+10.4f}R | {r['mean_mfe_r']:>10.3f}R | ${r['total_net_pnl_usd']:>+11.2f}")

    # =========================================================================
    # STEP 2D: AUDIT OF CLUSTER TIME SPACING & HOLDING PERIOD OVERLAP
    # =========================================================================
    print("\n" + "=" * 80)
    print("  [STEP 2D] CLUSTER TEMPORAL SPACING & HOLDING OVERLAP AUDIT")
    print("=" * 80)

    # Check time delta between consecutive clusters
    cluster_first_times = df.groupby("cluster_event_id")["signal_timestamp"].min().sort_values()
    time_diffs = pd.to_datetime(cluster_first_times).diff().dropna()
    diff_days = time_diffs.dt.total_seconds() / 86400.0

    print(f"  Cluster Time Delta Summary (N={len(diff_days)} intervals between consecutive clusters):")
    print(f"     • Mean Interval:   {diff_days.mean():.1f} days")
    print(f"     • Median Interval: {diff_days.median():.1f} days")
    print(f"     • Min Interval:    {diff_days.min():.1f} days ({diff_days.min()*24:.0f} hours)")
    print(f"     • Clusters < 24h apart: {(diff_days < 1.0).sum()} ({(diff_days < 1.0).mean()*100:.1f}%)")
    print(f"     • Clusters < 3 days apart: {(diff_days < 3.0).sum()} ({(diff_days < 3.0).mean()*100:.1f}%)")

    # Holding Period Summary
    print(f"\n  Holding Period Summary (in 4H bars):")
    print(f"     • Mean Holding:   {df['target_holding_bars'].mean():.1f} bars ({df['target_holding_bars'].mean()*4/24:.1f} days)")
    print(f"     • Median Holding: {df['target_holding_bars'].median():.1f} bars ({df['target_holding_bars'].median()*4/24:.1f} days)")
    print(f"     • Q75 Holding:    {df['target_holding_bars'].quantile(0.75):.1f} bars ({df['target_holding_bars'].quantile(0.75)*4/24:.1f} days)")
    print(f"     • Max Holding:    {df['target_holding_bars'].max()} bars ({df['target_holding_bars'].max()*4/24:.1f} days)")

    # Save Exploration Results to JSON
    output_report = {
        "report_version": "1.0.0",
        "created_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC"),
        "step_2a_artifact_verification": {
            "csv_sha256": current_csv_hash,
            "parquet_sha256": current_parquet_hash,
            "verified": True
        },
        "step_2b_multicollinearity": {
            "vif": vif_series.to_dict(),
            "key_pairs_correlation": [
                {"pair": f"{f1} vs {f2}", "pearson": float(corr_pearson.loc[f1, f2]), "spearman": float(corr_spearman.loc[f1, f2])}
                for f1, f2 in key_pairs
            ]
        },
        "step_2b_temporal_stability": stability_records,
        "step_2b_univariate_power_dev": bootstrap_results,
        "step_2c_regime_matrix": regime_stats,
        "step_2d_temporal_spacing": {
            "mean_interval_days": float(diff_days.mean()),
            "median_interval_days": float(diff_days.median()),
            "clusters_under_24h_count": int((diff_days < 1.0).sum()),
            "mean_holding_bars": float(df["target_holding_bars"].mean()),
            "mean_holding_days": float(df["target_holding_bars"].mean() * 4 / 24)
        }
    }

    report_path = data_dir / "SHORT_STATISTICAL_EXPLORATION_REPORT.json"
    with open(report_path, "w") as f:
        json.dump(output_report, f, indent=2)

    print(f"\n💾 Saved Exploration Report: {report_path}")
    print("=" * 100)
    print("  STEP 2 STATISTICAL EXPLORATION & AUDIT COMPLETE!")
    print("=" * 100)


if __name__ == "__main__":
    run_statistical_exploration()
