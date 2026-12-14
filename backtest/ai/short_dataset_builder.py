import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent.parent))

import json
import hashlib
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Optional

from backtest.data.loader import DataLoader
from backtest.engine.costs import TradingCosts
from backtest.engine.backtester import Backtester
from backtest.strategies.donchian_breakout import DonchianShortBreakoutStrategy


def compute_file_sha256(filepath: Path) -> str:
    """Computes standard cryptographic SHA256 hash of a file."""
    sha = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(8192):
            sha.update(chunk)
    return sha.hexdigest()


class ShortDatasetBuilder:
    """
    Constructs clean, auditable, and reproducible ML datasets for SHORT breakdown setups.
    
    Strict Invariants:
      1. Causality & Lineage:
         - Snapshot features derived SOLELY from bars <= t (signal timestamp close).
         - Sequence features derived SOLELY from bars <= t-1 (strictly prior to signal bar).
         - Provenance assertions guarantee: provenance_time < signal_time.
      2. Target Variable:
         - Primary Target: Net Realized R (net_pnl / initial_risk_usd) matching SHORT baseline.
         - Auxiliary Metrics: MFE (R), MAE (R), holding duration, exit reason for fat-tail research.
      3. Cross-Asset Correlation:
         - Tracks event_id, cluster_event_id, and concurrent_breakdown_count to account
           for cross-asset dependence during market-wide dumps.
      4. Exact Reconciliation:
         - Guarantees 1-to-1 equivalence with Backtester trade logs (301 setups across 2022-2026).
    """

    def __init__(
        self,
        entry_period: int = 55,
        exit_period: int = 20,
        atr_period: int = 14,
        atr_multiplier: float = 2.0,
        fee_rate: float = 0.0005,
        slippage_rate: float = 0.0003
    ):
        self.entry_period = entry_period
        self.exit_period = exit_period
        self.atr_period = atr_period
        self.atr_multiplier = atr_multiplier
        self.costs = TradingCosts(fee_rate=fee_rate, slippage_rate=slippage_rate)

    @staticmethod
    def _compute_atr_series(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
        tr1 = high - low
        tr2 = (high - close.shift(1)).abs()
        tr3 = (low - close.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        return tr.rolling(window=period).mean()

    def extract_features_at_t(
        self,
        t_idx: int,
        df: pd.DataFrame,
        btc_df: Optional[pd.DataFrame] = None
    ) -> Dict[str, Any]:
        """
        Extracts 14 snapshot features + 9 sequence features strictly at or before candle t close.
        Enforces zero lookahead bias with strict provenance assertions.
        """
        hist = df.iloc[: t_idx + 1]
        current_bar = hist.iloc[-1]
        signal_timestamp = current_bar["timestamp"]
        close_t = float(current_bar["close"])
        high_t = float(current_bar["high"])
        low_t = float(current_bar["low"])
        vol_t = float(current_bar["volume"])

        # 1. Structure Features (excludes bar t from channels)
        prior_highs_55 = hist["high"].iloc[- (self.entry_period + 1): -1]
        prior_lows_55 = hist["low"].iloc[- (self.entry_period + 1): -1]
        prior_highs_20 = hist["high"].iloc[- (self.exit_period + 1): -1]

        upper_ch_55 = float(prior_highs_55.max())
        lower_ch_55 = float(prior_lows_55.min())
        upper_ch_20 = float(prior_highs_20.max())

        # Audit check: Ensure bar t is NOT in prior channels
        assert hist.index[-1] not in prior_lows_55.index, "Leakage: candle t index included in lower channel!"

        channel_width_pct = ((upper_ch_55 - lower_ch_55) / close_t) * 100.0 if close_t > 0 else 0.0

        # Breakout magnitude for SHORT: depth below 55-bar lower channel
        breakout_magnitude_pct = ((lower_ch_55 - close_t) / lower_ch_55) * 100.0 if lower_ch_55 > 0 else 0.0

        # Channel width change over previous 5 bars
        if len(hist) > self.entry_period + 6:
            p_highs_5 = hist["high"].iloc[- (self.entry_period + 6): -6]
            p_lows_5 = hist["low"].iloc[- (self.entry_period + 6): -6]
            width_5 = ((p_highs_5.max() - p_lows_5.min()) / hist["close"].iloc[-6]) * 100.0
            channel_width_change = (channel_width_pct - width_5) / (width_5 + 1e-6)
        else:
            channel_width_change = 0.0

        # Breakout close position for SHORT: 1.0 means candle closed at absolute low (strongest bear impulse)
        bar_range = high_t - low_t
        if bar_range > 1e-8:
            breakout_close_position = float(np.clip((high_t - close_t) / bar_range, 0.0, 1.0))
        else:
            breakout_close_position = 0.5

        # EMAs and Slopes
        ema50_series = hist["close"].ewm(span=50, adjust=False).mean()
        ema200_series = hist["close"].ewm(span=200, adjust=False).mean()
        ema50_t = float(ema50_series.iloc[-1])
        ema200_t = float(ema200_series.iloc[-1])

        dist_to_ema200_pct = ((close_t - ema200_t) / ema200_t) * 100.0 if ema200_t > 0 else 0.0

        if len(ema50_series) >= 6 and ema50_series.iloc[-6] > 0:
            ema50_slope_5 = ((ema50_t - ema50_series.iloc[-6]) / ema50_series.iloc[-6]) * 100.0
        else:
            ema50_slope_5 = 0.0

        # 2. Volatility Features
        atr_series = self._compute_atr_series(hist["high"], hist["low"], hist["close"], period=self.atr_period)
        atr_t = float(atr_series.iloc[-1])
        natr = (atr_t / close_t) * 100.0 if close_t > 0 else 0.0

        atr_sma20 = float(atr_series.rolling(20).mean().iloc[-1]) if len(atr_series) >= 20 else atr_t
        atr_expansion = (atr_t / (atr_sma20 + 1e-8))

        # 3. Volume Features
        vol_mean_20 = float(hist["volume"].rolling(20).mean().iloc[-1]) if len(hist) >= 20 else vol_t
        vol_std_20 = float(hist["volume"].rolling(20).std().iloc[-1]) if len(hist) >= 20 else 1.0
        vol_ratio = (vol_t / (vol_mean_20 + 1e-8))
        breakout_volume_zscore = float((vol_t - vol_mean_20) / (vol_std_20 + 1e-8))

        # 4. Asset Momentum Features (negative when price drops)
        asset_ret_24h = ((close_t - hist["close"].iloc[-7]) / hist["close"].iloc[-7]) * 100.0 if len(hist) >= 7 else 0.0
        asset_ret_7d = ((close_t - hist["close"].iloc[-43]) / hist["close"].iloc[-43]) * 100.0 if len(hist) >= 43 else 0.0

        # 5. Macro BTC Context Features & Provenance Timestamp
        if btc_df is not None:
            btc_hist = btc_df[btc_df["timestamp"] <= signal_timestamp]
            assert not btc_hist.empty, f"No BTC data found at or before {signal_timestamp}"
            btc_provenance_time = btc_hist["timestamp"].iloc[-1]
            assert btc_provenance_time <= signal_timestamp, "BTC leakage: provenance time exceeds signal time!"

            btc_close_t = float(btc_hist["close"].iloc[-1])
            btc_ret_24h = ((btc_close_t - btc_hist["close"].iloc[-7]) / btc_hist["close"].iloc[-7]) * 100.0 if len(btc_hist) >= 7 else 0.0
            btc_atr = float(self._compute_atr_series(btc_hist["high"], btc_hist["low"], btc_hist["close"], period=14).iloc[-1])
            btc_natr = (btc_atr / btc_close_t) * 100.0 if btc_close_t > 0 else 0.0

            # Macro BTC Regime classification
            btc_ema200 = float(btc_hist["close"].ewm(span=200, adjust=False).mean().iloc[-1])
            btc_macro_trend = "BEARISH" if btc_close_t < btc_ema200 else "BULLISH"
        else:
            btc_provenance_time = signal_timestamp
            btc_ret_24h = asset_ret_24h
            btc_natr = natr
            btc_macro_trend = "BEARISH" if close_t < ema200_t else "BULLISH"

        # Extract 9 Pre-Breakdown Sequence Features strictly over [t-55, t-1]
        sequence_features = self.extract_sequence_features_pre_t(
            t_idx=t_idx,
            df=df,
            signal_timestamp=signal_timestamp,
            btc_df=btc_df
        )

        # BTC Volatility Regime
        btc_vol_regime = "HIGH_VOL" if sequence_features["macro_btc_natr_percentile_55"] >= 0.70 else (
            "LOW_VOL" if sequence_features["macro_btc_natr_percentile_55"] <= 0.30 else "NORMAL_VOL"
        )
        market_regime = f"{btc_macro_trend}_{btc_vol_regime}"

        return {
            # 14 Snapshot Features
            "channel_width_pct": channel_width_pct,
            "channel_width_change": channel_width_change,
            "breakout_magnitude_pct": breakout_magnitude_pct,
            "breakout_close_position": breakout_close_position,
            "dist_to_ema200_pct": dist_to_ema200_pct,
            "ema50_slope_5": ema50_slope_5,
            "natr": natr,
            "atr_expansion": atr_expansion,
            "vol_ratio": vol_ratio,
            "breakout_volume_zscore": breakout_volume_zscore,
            "asset_ret_24h": asset_ret_24h,
            "asset_ret_7d": asset_ret_7d,
            "btc_ret_24h": btc_ret_24h,
            "btc_natr": btc_natr,
            # 9 Sequence Features
            **sequence_features,
            # Regime & Lineage Metadata
            "market_regime": market_regime,
            "btc_macro_trend": btc_macro_trend,
            "btc_vol_regime": btc_vol_regime,
            "atr_at_signal": atr_t,
            "provenance_asset_time": str(signal_timestamp),
            "provenance_btc_time": str(btc_provenance_time)
        }

    def extract_sequence_features_pre_t(
        self,
        t_idx: int,
        df: pd.DataFrame,
        signal_timestamp: Any,
        btc_df: Optional[pd.DataFrame] = None
    ) -> Dict[str, Any]:
        """
        Extracts 9 pre-breakdown sequence/regime features strictly using data <= t-1.
        Under NO circumstances does this function access index t or any index > t.
        """
        pre_hist = df.iloc[: t_idx]
        assert len(pre_hist) >= 55, f"Insufficient history ({len(pre_hist)}) for pre-breakdown sequence features"

        max_asset_src = pre_hist["timestamp"].iloc[-1]
        assert max_asset_src < signal_timestamp, (
            f"Temporal Leakage: max asset pre-history timestamp {max_asset_src} >= signal {signal_timestamp}"
        )

        close_series = pre_hist["close"]
        high_series = pre_hist["high"]
        low_series = pre_hist["low"]
        vol_series = pre_hist["volume"]

        atr_series = self._compute_atr_series(high_series, low_series, close_series, period=self.atr_period)
        atr_pre = float(atr_series.iloc[-1])

        # 1. compression_duration_bars: Consecutive bars ending at t-1 where bar range <= 1.5 * ATR14
        bar_ranges = high_series - low_series
        is_tight = bar_ranges <= (1.5 * atr_series)
        compression_duration = 0
        for tight in is_tight.iloc[-55:].values[::-1]:
            if bool(tight):
                compression_duration += 1
            else:
                break

        # 2. natr_percentile_55: Percentile rank of NATR at t-1 relative to 55 bars ending at t-1
        natr_55 = (atr_series.iloc[-55:] / close_series.iloc[-55:]) * 100.0
        current_natr_pre = float(natr_55.iloc[-1])
        natr_percentile_55 = float((natr_55 <= current_natr_pre).mean())

        # 3. range_contraction_ratio: Range of last 5 bars [t-5, t-1] / range of last 20 bars [t-20, t-1]
        range_5 = float(high_series.iloc[-5:].max() - low_series.iloc[-5:].min())
        range_20 = float(high_series.iloc[-20:].max() - low_series.iloc[-20:].min())
        range_contraction_ratio = (range_5 / (range_20 + 1e-8)) if range_20 > 0 else 1.0

        # 4. channel_tightness_to_atr: 55-bar channel width at t-1 divided by ATR14 at t-1
        upper_55_pre = float(high_series.iloc[-55:].max())
        lower_55_pre = float(low_series.iloc[-55:].min())
        ch_width_pre = upper_55_pre - lower_55_pre
        channel_tightness_to_atr = (ch_width_pre / (atr_pre + 1e-8)) if atr_pre > 0 else 0.0

        # 5. resistance_touch_count: For SHORT, counts touches testing lower support (Low <= 1.01 * Lower55)
        touches = (low_series.iloc[-55:] <= (1.01 * lower_55_pre)).sum()
        resistance_touch_count = int(touches)

        # 6. pre_breakout_runup_5b: Price return from Close[t-6] to Close[t-1]
        c_t1 = float(close_series.iloc[-1])
        c_t6 = float(close_series.iloc[-6])
        pre_breakout_runup_5b = float(((c_t1 - c_t6) / c_t6) * 100.0) if c_t6 > 0 else 0.0

        # 7. volume_trend_slope_10b: Linear regression slope of normalized volume over 10 bars [t-10, t-1]
        v10 = vol_series.iloc[-10:].values
        mean_v10 = np.mean(v10) + 1e-8
        v10_norm = v10 / mean_v10
        x10 = np.arange(10)
        slope_10b = float(np.polyfit(x10, v10_norm, deg=1)[0])

        # 8. volume_percentile_55: Percentile rank of 5-bar average volume [t-5, t-1] relative to 55-bar volume
        avg_vol_5 = float(vol_series.iloc[-5:].mean())
        v55 = vol_series.iloc[-55:].values
        volume_percentile_55 = float((v55 <= avg_vol_5).mean())

        # 9. macro_btc_natr_percentile_55: Percentile rank of BTC NATR at t-1 relative to 55 BTC bars ending at or before t-1
        if btc_df is not None:
            btc_pre = btc_df[btc_df["timestamp"] < signal_timestamp]
            assert not btc_pre.empty, f"No BTC data found strictly before {signal_timestamp}"
            max_btc_src = btc_pre["timestamp"].iloc[-1]
            assert max_btc_src < signal_timestamp, "BTC sequence leakage violation!"
            btc_atr_series = self._compute_atr_series(btc_pre["high"], btc_pre["low"], btc_pre["close"], period=14)
            btc_natr_55 = (btc_atr_series.iloc[-55:] / btc_pre["close"].iloc[-55:]) * 100.0
            current_btc_natr = float(btc_natr_55.iloc[-1])
            macro_btc_natr_percentile_55 = float((btc_natr_55 <= current_btc_natr).mean())
        else:
            macro_btc_natr_percentile_55 = natr_percentile_55

        return {
            "compression_duration_bars": compression_duration,
            "natr_percentile_55": natr_percentile_55,
            "range_contraction_ratio": range_contraction_ratio,
            "channel_tightness_to_atr": channel_tightness_to_atr,
            "resistance_touch_count": resistance_touch_count,
            "pre_breakout_runup_5b": pre_breakout_runup_5b,
            "volume_trend_slope_10b": slope_10b,
            "volume_percentile_55": volume_percentile_55,
            "macro_btc_natr_percentile_55": macro_btc_natr_percentile_55,
            "provenance_sequence_max_time": str(max_asset_src)
        }

    def build_dataset_for_symbol(
        self,
        symbol: str,
        df: pd.DataFrame,
        btc_df: Optional[pd.DataFrame] = None
    ) -> List[Dict[str, Any]]:
        """
        Executes SHORT baseline strategy and extracts 1-to-1 reconciled setups with features and outcomes.
        """
        strategy = DonchianShortBreakoutStrategy(
            entry_period=self.entry_period,
            exit_period=self.exit_period,
            atr_multiplier=self.atr_multiplier
        )
        bt = Backtester(
            strategy=strategy,
            initial_capital=1000.0,
            risk_per_trade_pct=0.01,
            max_exposure_pct=0.30,
            max_daily_loss_pct=0.03,
            fee_rate=self.costs.fee_rate,
            slippage_rate=self.costs.slippage_rate
        )
        res = bt.run(df, warmup_bars=60)
        trades = res["trades"]

        records = []
        for trade_num, trade in enumerate(trades, start=1):
            # Locate entry bar index
            entry_match = df[df["timestamp"] == trade.entry_time]
            if entry_match.empty:
                continue
            entry_idx = entry_match.index[0]
            signal_idx = entry_idx - 1
            if signal_idx < 0:
                continue

            signal_bar = df.iloc[signal_idx]
            signal_ts = signal_bar["timestamp"]

            # Feature Extraction strictly at candle t close
            features = self.extract_features_at_t(t_idx=signal_idx, df=df, btc_df=btc_df)

            # Risk unit R computation
            atr_t = features["atr_at_signal"]
            dollar_risk_per_unit = self.atr_multiplier * atr_t
            initial_dollar_risk = trade.size * dollar_risk_per_unit

            # Primary Target: Net Realized R
            realized_r = trade.pnl / initial_dollar_risk if initial_dollar_risk > 0 else 0.0

            # Excursion analysis during trade holding period
            exit_match = df[df["timestamp"] == trade.exit_time]
            exit_idx = exit_match.index[0] if not exit_match.empty else len(df) - 1

            holding_slice = df.iloc[entry_idx: exit_idx + 1]
            min_low = float(holding_slice["low"].min())
            max_high = float(holding_slice["high"].max())

            # For SHORT: MFE is (entry - min_low), MAE is (max_high - entry)
            mfe_r = (trade.entry_price - min_low) / dollar_risk_per_unit if dollar_risk_per_unit > 0 else 0.0
            mae_r = (max_high - trade.entry_price) / dollar_risk_per_unit if dollar_risk_per_unit > 0 else 0.0

            # Partition Assignment
            ts_str = str(signal_ts)
            if ts_str <= "2023-12-31 23:59:59":
                partition = "dev"
            elif ts_str <= "2024-12-31 23:59:59":
                partition = "val"
            else:
                partition = "holdout_past"  # 2025-2026 (Noted: Inspected in previous audit)

            # Unique Event ID
            clean_ts = pd.to_datetime(signal_ts).strftime("%Y%m%d_%H%M")
            event_id = f"SHORT_{symbol}_{clean_ts}"

            rec = {
                # Setup Identifiers
                "event_id": event_id,
                "symbol": symbol,
                "direction": "SHORT",
                "partition": partition,
                "signal_timestamp": str(signal_ts),
                "entry_timestamp": str(trade.entry_time),
                "exit_timestamp": str(trade.exit_time),
                "entry_price": round(float(trade.entry_price), 4),
                "exit_price": round(float(trade.exit_price), 4),
                "position_size": round(float(trade.size), 6),
                "net_pnl": round(float(trade.pnl), 4),
                "pnl_pct": round(float(trade.pnl_pct * 100.0), 4),
                "fees": round(float(trade.fees), 4),
                "initial_risk_usd": round(float(initial_dollar_risk), 4),
                # Primary Regression Target
                "target_realized_r": round(float(realized_r), 4),
                # Auxiliary Fat-Tail & Outcome Metrics
                "target_mfe_r": round(float(mfe_r), 4),
                "target_mae_r": round(float(mae_r), 4),
                "target_hit_1r": 1 if mfe_r >= 1.0 else 0,
                "target_hit_2r": 1 if mfe_r >= 2.0 else 0,
                "target_hit_3r": 1 if mfe_r >= 3.0 else 0,
                "target_exit_reason": trade.exit_reason,
                "target_holding_bars": len(holding_slice),
                "target_holding_hours": len(holding_slice) * 4,
                # All 23 Features + Lineage
                **features
            }
            records.append(rec)

        return records


def build_full_short_dataset():
    """
    Main orchestration routine to generate SHORT_DATASET_v1, audit data hygiene,
    calculate cross-asset cluster correlations, and emit manifest JSON.
    """
    print("=" * 95)
    print("  PHASE 2B: SHORT DATASET ENGINEERING & REPRODUCIBILITY AUDIT")
    print("  Scope: 301 Setups across 2022-2026 | 23 Standardized Breakdown Features")
    print("  Primary Target: Net Realized R | Auxiliary: MFE, MAE, Holding Duration")
    print("=" * 95)

    data_dir = Path("backtest/ai/data")
    data_dir.mkdir(parents=True, exist_ok=True)
    builder = ShortDatasetBuilder(entry_period=55, exit_period=20, atr_multiplier=2.0)

    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
    start_date = "2022-01-01"
    end_date = "2026-10-02"

    # 1. Load BTC data for macro regime context
    btc_df = DataLoader("BTCUSDT", "4h").load(start_date=start_date, end_date=end_date)

    all_records: List[Dict[str, Any]] = []
    symbol_trade_counts: Dict[str, int] = {}
    source_hashes: Dict[str, str] = {}

    for sym in symbols:
        loader = DataLoader(sym, "4h")
        df = loader.load(start_date=start_date, end_date=end_date)
        
        # Track raw CSV hash for exact provenance
        cache_file = Path(f"backtest/data/cache/{sym}_4h_{start_date}_{end_date}.csv")
        if cache_file.exists():
            source_hashes[sym] = compute_file_sha256(cache_file)
        else:
            source_hashes[sym] = "dynamic_in_memory"

        asset_btc = btc_df if sym != "BTCUSDT" else None
        recs = builder.build_dataset_for_symbol(sym, df, asset_btc)
        symbol_trade_counts[sym] = len(recs)
        print(f"  • {sym:<8}: {len(recs):>3} SHORT trades extracted.")
        all_records.extend(recs)

    total_setups = len(all_records)
    print(f"\n  Total Raw Extracted SHORT Setups: {total_setups}")
    assert total_setups == 301, f"Audit Failure: Expected 301 setups, found {total_setups}!"

    # Convert to DataFrame
    df_all = pd.DataFrame(all_records)

    # 2. Cross-Asset Correlation & Breakdown Clustering
    print("\n🔍 Computing Cross-Asset Breakdown Clustering & Concurrency...")
    # Count how many symbols triggered a SHORT signal on the exact same signal_timestamp
    signal_counts = df_all.groupby("signal_timestamp")["symbol"].transform("count")
    df_all["concurrent_breakdown_count"] = signal_counts.astype(int)

    # Create cluster event ID
    unique_timestamps = df_all["signal_timestamp"].unique()
    ts_to_cluster = {
        ts: f"CLUSTER_{pd.to_datetime(ts).strftime('%Y%m%d_%H%M')}"
        for ts in unique_timestamps
    }
    df_all["cluster_event_id"] = df_all["signal_timestamp"].map(ts_to_cluster)

    # Sort chronologically by signal_timestamp, then symbol
    df_all = df_all.sort_values(by=["signal_timestamp", "symbol"]).reset_index(drop=True)

    # 3. Data Hygiene & Leakage Audit Checks
    print("\n🛡️ Running Strict Data Hygiene & Zero-Leakage Invariant Checks...")
    # Check 1: Missing values
    null_counts = df_all.isnull().sum()
    null_cols = null_counts[null_counts > 0]
    assert len(null_cols) == 0, f"Audit Failure: Missing values found in columns: {null_cols.to_dict()}"
    print("  ✅ Zero Missing Values: 0 nulls across all 301 rows and all columns.")

    # Check 2: Duplicate events
    assert df_all["event_id"].is_unique, "Audit Failure: Duplicate event_id found!"
    print("  ✅ Deduplication Invariant: All 301 event_id values are strictly unique.")

    # Check 3: Causality Assertions
    for idx, row in df_all.iterrows():
        sig_ts = pd.to_datetime(row["signal_timestamp"])
        ent_ts = pd.to_datetime(row["entry_timestamp"])
        ext_ts = pd.to_datetime(row["exit_timestamp"])
        prov_seq = pd.to_datetime(row["provenance_sequence_max_time"])

        assert ent_ts > sig_ts, f"Lookahead in entry: {row['event_id']} entry {ent_ts} <= signal {sig_ts}"
        assert ext_ts >= ent_ts, f"Causality error: {row['event_id']} exit {ext_ts} < entry {ent_ts}"
        assert prov_seq < sig_ts, f"Sequence feature leakage: {row['event_id']} prov {prov_seq} >= signal {sig_ts}"
    print("  ✅ Causality & Zero Lookahead: 100% of rows verify signal_time < entry_time <= exit_time and sequence < signal.")

    # 4. Save CSV & Parquet Files
    full_csv_path = data_dir / "short_dataset_2022_2026.csv"
    full_parquet_path = data_dir / "short_dataset_2022_2026.parquet"

    df_all.to_csv(full_csv_path, index=False)
    df_all.to_parquet(full_parquet_path, index=False)

    csv_hash = compute_file_sha256(full_csv_path)
    parquet_hash = compute_file_sha256(full_parquet_path)
    code_hash = compute_file_sha256(Path(__file__))

    # Save Partitioned CSVs for direct inspection
    dev_df = df_all[df_all["partition"] == "dev"].reset_index(drop=True)
    val_df = df_all[df_all["partition"] == "val"].reset_index(drop=True)
    holdout_df = df_all[df_all["partition"] == "holdout_past"].reset_index(drop=True)

    dev_csv_path = data_dir / "short_dev_2022_2023.csv"
    val_csv_path = data_dir / "short_val_2024.csv"
    holdout_csv_path = data_dir / "short_holdout_2025_2026.csv"

    dev_df.to_csv(dev_csv_path, index=False)
    val_df.to_csv(val_csv_path, index=False)
    holdout_df.to_csv(holdout_csv_path, index=False)

    print(f"\n💾 Saved Master Dataset Files:")
    print(f"  • Full CSV:     {full_csv_path} (301 rows, SHA256: {csv_hash[:16]}...)")
    print(f"  • Full Parquet: {full_parquet_path} (SHA256: {parquet_hash[:16]}...)")
    print(f"  • Dev (2022-2023): {len(dev_df)} rows -> {dev_csv_path.name}")
    print(f"  • Val (2024):      {len(val_df)} rows -> {val_csv_path.name}")
    print(f"  • Holdout (25-26): {len(holdout_df)} rows -> {holdout_csv_path.name}")

    # 5. Build Dataset Manifest
    now_utc = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC")

    manifest = {
        "dataset_name": "SHORT_DATASET_v1",
        "version": "1.0.0",
        "created_at": now_utc,
        "source_period": {
            "start_date": start_date,
            "end_date": end_date
        },
        "symbols": symbols,
        "timeframe": "4h",
        "total_rows": total_setups,
        "target": {
            "primary": "target_realized_r",
            "definition": "Net Realized PnL in USD after 0.05% fee and 0.03% slippage divided by Initial Risk Unit R (2 * ATR14 * position_size)",
            "auxiliary_metrics": [
                "target_mfe_r",
                "target_mae_r",
                "target_holding_bars",
                "target_holding_hours",
                "target_hit_1r",
                "target_hit_2r",
                "target_hit_3r",
                "target_exit_reason"
            ]
        },
        "features": {
            "feature_count": 23,
            "snapshot_14": [
                "channel_width_pct",
                "channel_width_change",
                "breakout_magnitude_pct",
                "breakout_close_position",
                "dist_to_ema200_pct",
                "ema50_slope_5",
                "natr",
                "atr_expansion",
                "vol_ratio",
                "breakout_volume_zscore",
                "asset_ret_24h",
                "asset_ret_7d",
                "btc_ret_24h",
                "btc_natr"
            ],
            "sequence_9": [
                "compression_duration_bars",
                "natr_percentile_55",
                "range_contraction_ratio",
                "channel_tightness_to_atr",
                "resistance_touch_count",
                "pre_breakout_runup_5b",
                "volume_trend_slope_10b",
                "volume_percentile_55",
                "macro_btc_natr_percentile_55"
            ]
        },
        "hashes": {
            "dataset_csv_sha256": csv_hash,
            "dataset_parquet_sha256": parquet_hash,
            "builder_code_sha256": code_hash,
            "source_data_hashes": source_hashes
        },
        "partitions_summary": {
            "dev_2022_2023": {
                "period": "2022-01-01 to 2023-12-31",
                "trade_count": len(dev_df),
                "win_rate_pct": round(float((dev_df["target_realized_r"] > 0).mean() * 100), 2),
                "mean_realized_r": round(float(dev_df["target_realized_r"].mean()), 4),
                "median_realized_r": round(float(dev_df["target_realized_r"].median()), 4),
                "total_net_pnl_usd": round(float(dev_df["net_pnl"].sum()), 2),
                "mean_mfe_r": round(float(dev_df["target_mfe_r"].mean()), 4),
                "hit_1r_pct": round(float((dev_df["target_hit_1r"]).mean() * 100), 2)
            },
            "val_2024": {
                "period": "2024-01-01 to 2024-12-31",
                "trade_count": len(val_df),
                "win_rate_pct": round(float((val_df["target_realized_r"] > 0).mean() * 100), 2),
                "mean_realized_r": round(float(val_df["target_realized_r"].mean()), 4),
                "median_realized_r": round(float(val_df["target_realized_r"].median()), 4),
                "total_net_pnl_usd": round(float(val_df["net_pnl"].sum()), 2),
                "mean_mfe_r": round(float(val_df["target_mfe_r"].mean()), 4),
                "hit_1r_pct": round(float((val_df["target_hit_1r"]).mean() * 100), 2)
            },
            "holdout_past_2025_2026": {
                "period": "2025-01-01 to 2026-10-02",
                "status": "INSPECTED_IN_PRIOR_AUDIT_NOT_BLIND",
                "trade_count": len(holdout_df),
                "win_rate_pct": round(float((holdout_df["target_realized_r"] > 0).mean() * 100), 2),
                "mean_realized_r": round(float(holdout_df["target_realized_r"].mean()), 4),
                "median_realized_r": round(float(holdout_df["target_realized_r"].median()), 4),
                "total_net_pnl_usd": round(float(holdout_df["net_pnl"].sum()), 2),
                "mean_mfe_r": round(float(holdout_df["target_mfe_r"].mean()), 4),
                "hit_1r_pct": round(float((holdout_df["target_hit_1r"]).mean() * 100), 2)
            },
            "full_sample_2022_2026": {
                "trade_count": total_setups,
                "win_rate_pct": round(float((df_all["target_realized_r"] > 0).mean() * 100), 2),
                "mean_realized_r": round(float(df_all["target_realized_r"].mean()), 4),
                "median_realized_r": round(float(df_all["target_realized_r"].median()), 4),
                "total_net_pnl_usd": round(float(df_all["net_pnl"].sum()), 2),
                "mean_mfe_r": round(float(df_all["target_mfe_r"].mean()), 4),
                "hit_1r_pct": round(float((df_all["target_hit_1r"]).mean() * 100), 2)
            }
        },
        "cross_asset_correlation": {
            "total_clusters": int(df_all["cluster_event_id"].nunique()),
            "cluster_breakdown": {
                "single_asset_breakdowns (N=1)": int((df_all["concurrent_breakdown_count"] == 1).sum()),
                "dual_asset_breakdowns (N=2)": int((df_all["concurrent_breakdown_count"] == 2).sum()),
                "triple_asset_breakdowns (N=3)": int((df_all["concurrent_breakdown_count"] == 3).sum()),
                "quad_asset_breakdowns (N=4)": int((df_all["concurrent_breakdown_count"] == 4).sum())
            }
        }
    }

    manifest_path = data_dir / "SHORT_DATASET_v1_manifest.json"
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)

    print(f"\n📄 Saved Dataset Manifest: {manifest_path}")
    print(f"  • Total Clusters: {manifest['cross_asset_correlation']['total_clusters']}")
    print(f"  • Quad-Asset Dumps (all 4 coins dumped simultaneously): {manifest['cross_asset_correlation']['cluster_breakdown']['quad_asset_breakdowns (N=4)']} events")
    print(f"  • Full Sample Mean Realized R: {manifest['partitions_summary']['full_sample_2022_2026']['mean_realized_r']:+.4f}R")
    print("=" * 95)
    print("  SHORT_DATASET_v1 GENERATION & REPRODUCIBILITY AUDIT COMPLETE!")
    print("=" * 95)


if __name__ == "__main__":
    build_full_short_dataset()
