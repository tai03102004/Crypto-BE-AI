"""
Stage 1 Prospective Shadow Telemetry Observer
==============================================
Autonomous shadow observer for Stage 1 (Crypto-BE-AI Phase 2B).
Monitors closed 4H candles across BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT,
evaluates breakouts through frozen LONG Ridge_v1 and SHORT Baseline,
and applies PortfolioRiskGovernor (Policy B Candidate: Fixed Liquidity Proxy).

SAFETY INVARIANTS:
1. ZERO Order Execution: No Binance trading client, no order placement code.
2. 100% Telemetry Coverage: Logs every candidate signal to stage1_shadow_telemetry.jsonl.
3. Fixed Liquidity Proxy: BTC > ETH > SOL > BNB.
4. Capacity & Risk Caps: Max 2 concurrent SHORTs, Max 2.0% Aggregate Initial Risk.
5. Minimum observation SLA: 90 days / 30 SHORT signals.
"""

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional
import pandas as pd

# Ensure deploy_stage_a is in sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

from deploy_stage_a.portfolio_risk_governor import PortfolioRiskGovernor
from deploy_stage_a.shadow_engine import ShadowExecutionEngine
from deploy_stage_a.feature_extractor import FeatureExtractor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path(__file__).parent / "logs" / "stage1_shadow_observer.log")
    ]
)
logger = logging.getLogger("Stage1ShadowObserver")

class Stage1ShadowObserver:
    SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
    TIMEFRAMES = ["4h"]
    INITIAL_EQUITY = 1000.0

    def __init__(self, t0_anchor_timestamp: Optional[str] = None, log_dir: Optional[Path] = None):
        self.base_dir = Path(__file__).parent
        self.log_dir = Path(log_dir) if log_dir else (self.base_dir / "logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.telemetry_file = self.log_dir / "stage1_shadow_telemetry.jsonl"
        self.state_file = self.log_dir / "stage1_observer_state.json"
        self.heartbeat_file = self.log_dir / "stage1_observer_heartbeat.json"
        self.data_gap_log = self.log_dir / "stage1_data_gaps.jsonl"
        self.pid_file = self.log_dir / "stage1_observer.pid"
        
        # Pure computational shadow components
        manifest_path = self.base_dir / "models" / "model_manifest.json"
        self.engine = ShadowExecutionEngine(manifest_path=manifest_path)
        self.feature_extractor = FeatureExtractor(entry_period=55, exit_period=20, atr_multiplier=2.0)
        
        self.governor = PortfolioRiskGovernor(
            state_file=self.log_dir / "stage1_governor_state.json",
            telemetry_file=self.telemetry_file
        )
        self.governor.set_circuit_breaker(False) # Shadow admission active
        self.governor.set_reconciliation_status("OK")
        # True only while UNCERTAIN was caused by a transient candle-data gap.
        # Such a gap self-heals once a later fetch passes continuity checks;
        # UNCERTAIN from any other cause (e.g. unreadable state) stays latched.
        self._uncertain_from_data_gap: bool = False

        self.processed_candles: set = set()
        self.last_processed_candle_timestamp: Optional[str] = t0_anchor_timestamp
        self.active_shadow_positions: Dict[str, Dict[str, Any]] = {}
        self.wallet_balance: float = self.INITIAL_EQUITY
        self._load_state()

    def _load_state(self):
        if self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    state = json.load(f)
                    self.processed_candles = set(state.get("processed_candles", []))
                    self.active_shadow_positions = state.get("active_shadow_positions", {})
                    self.wallet_balance = float(state.get("wallet_balance", self.INITIAL_EQUITY))
                    if state.get("last_processed_candle_timestamp"):
                        self.last_processed_candle_timestamp = state.get("last_processed_candle_timestamp")
                logger.info(f"Loaded observer state: Wallet=${self.wallet_balance:.2f}, ActivePositions={len(self.active_shadow_positions)}, LastProcessed={self.last_processed_candle_timestamp}")
            except Exception as e:
                logger.error(f"Could not load state, failing-closed to UNCERTAIN: {e}")
                self.governor.set_reconciliation_status("UNCERTAIN")

    def _save_state(self):
        try:
            state = {
                "processed_candles": sorted(list(self.processed_candles)),
                "last_processed_candle_timestamp": self.last_processed_candle_timestamp,
                "active_shadow_positions": self.active_shadow_positions,
                "wallet_balance": self.wallet_balance,
                "updated_at": str(datetime.now(timezone.utc))
            }
            tmp_file = self.state_file.with_suffix(".tmp")
            bak_file = self.state_file.with_suffix(".bak")
            with open(tmp_file, "w") as f:
                json.dump(state, f, indent=2)
            if self.state_file.exists():
                import shutil
                shutil.copyfile(self.state_file, bak_file)
            os.replace(tmp_file, self.state_file)
        except Exception as e:
            logger.error(f"Failed to save observer state: {e}")

    def _write_heartbeat(self, cycle_count: int):
        try:
            heartbeat = {
                "pid": os.getpid(),
                "timestamp": str(datetime.now(timezone.utc)),
                "cycles_completed": cycle_count,
                "active_shadow_positions": len(self.active_shadow_positions),
                "wallet_balance_usd": round(self.wallet_balance, 2),
                "reconciliation_status": self.governor.reconciliation_status,
                "circuit_breaker": "LOCKED",
                "observer_status": "HEALTHY_SHADOW_MONITORING" if self.governor.reconciliation_status == "OK" else "DEGRADED_UNCERTAIN"
            }
            tmp_heartbeat = self.heartbeat_file.with_suffix(".tmp")
            with open(tmp_heartbeat, "w") as f:
                json.dump(heartbeat, f, indent=2)
            os.replace(tmp_heartbeat, self.heartbeat_file)
            # Write PID file as well
            with open(self.pid_file, "w") as f:
                f.write(str(os.getpid()))
        except Exception as e:
            logger.error(f"Failed to write observer heartbeat: {e}")

    def _log_data_gap(self, symbol: str, error_msg: str):
        try:
            record = {
                "event": "DATA_GAP_DETECTED",
                "timestamp": str(datetime.now(timezone.utc)),
                "symbol": symbol,
                "error": error_msg,
                "impact": "Cycle skipped for asset to prevent false-negative signals"
            }
            with open(self.data_gap_log, "a") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as e:
            logger.error(f"Failed to log data gap event: {e}")

    def _mark_data_gap_uncertain(self):
        """Fail closed on a candle-data gap, remembering that the gap is the cause."""
        if self.governor.reconciliation_status == "OK":
            self._uncertain_from_data_gap = True
        self.governor.set_reconciliation_status("UNCERTAIN")

    def _clear_data_gap_uncertain(self):
        """Restore OK after continuity verification passes, but only if a data gap caused UNCERTAIN."""
        if self._uncertain_from_data_gap and self.governor.reconciliation_status == "UNCERTAIN":
            self.governor.set_reconciliation_status("OK")
            self._uncertain_from_data_gap = False
            logger.warning("DATA GAP RECOVERED: continuity verification passed; reconciliation_status restored to OK.")
            try:
                with open(self.data_gap_log, "a") as f:
                    f.write(json.dumps({
                        "event": "DATA_GAP_RECOVERED",
                        "timestamp": str(datetime.now(timezone.utc)),
                        "symbol": "ALL",
                        "impact": "reconciliation_status restored to OK before processing pending candles",
                    }) + "\n")
            except Exception as e:
                logger.error(f"Failed to log data gap recovery: {e}")

    def poll_and_evaluate_cycle(self, candle_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Processes closed candles across all assets using Dynamic Backfill with Fail-Closed Recovery.
        Enforces strict data continuity checks and fail-closed transition to UNCERTAIN upon gaps.
        """
        cycle_results = []
        btc_df = candle_data.get("BTCUSDT")
        if btc_df is None or len(btc_df) < 60:
            return cycle_results

        all_timestamps = [str(ts) for ts in btc_df["timestamp"]]

        # Handle cold-start anchor if no candles have been processed yet
        if self.last_processed_candle_timestamp is None:
            if self.processed_candles:
                self.last_processed_candle_timestamp = max(self.processed_candles)
            else:
                # Cold start: Anchor at the latest available closed candle
                latest_closed_ts = all_timestamps[-1]
                self.last_processed_candle_timestamp = latest_closed_ts
                self.processed_candles.add(latest_closed_ts)
                self._save_state()
                logger.info(f"Observer cold-start anchored at candle {latest_closed_ts}. Waiting for new closed candles.")
                return cycle_results

        # Locate last processed candle in current buffer
        last_ts = self.last_processed_candle_timestamp
        if last_ts not in all_timestamps:
            first_ts = all_timestamps[0]
            # Check if last processed candle fell off the beginning of the buffer
            if pd.to_datetime(last_ts) < pd.to_datetime(first_ts):
                gap_msg = (f"UNBRIDGEABLE DATA GAP: Last processed candle {last_ts} is older "
                           f"than oldest buffered candle {first_ts} ({len(all_timestamps)} bars in buffer).")
                logger.error(gap_msg)
                self._log_data_gap("ALL", gap_msg)
                self._mark_data_gap_uncertain()
                return cycle_results
            else:
                gap_msg = (f"DATA DISCONTINUITY: Last processed candle {last_ts} not found in buffer "
                           f"range [{first_ts} -> {all_timestamps[-1]}].")
                logger.error(gap_msg)
                self._log_data_gap("ALL", gap_msg)
                self._mark_data_gap_uncertain()
                return cycle_results

        last_idx = all_timestamps.index(last_ts)
        if last_idx == len(all_timestamps) - 1:
            logger.info("No new closed candles detected. All candles up to latest already processed.")
            return cycle_results

        # Uncapped range of unprocessed candles
        unprocessed_indices = [(i, all_timestamps[i]) for i in range(last_idx + 1, len(all_timestamps))]
        logger.info(f"Detected {len(unprocessed_indices)} unprocessed candle(s) beyond {last_ts}. Performing pre-execution continuity verification...")

        # 1. Continuity Verification: 4-hour step between consecutive candles
        for idx in range(last_idx, len(all_timestamps) - 1):
            t_curr = pd.to_datetime(all_timestamps[idx])
            t_next = pd.to_datetime(all_timestamps[idx + 1])
            step_delta = t_next - t_curr
            if step_delta != pd.Timedelta(hours=4):
                gap_msg = (f"INTERMEDIATE DATA GAP: Missing candle between {all_timestamps[idx]} "
                           f"and {all_timestamps[idx + 1]} (step={step_delta}, expected 4h).")
                logger.error(gap_msg)
                self._log_data_gap("BTCUSDT", gap_msg)
                self._mark_data_gap_uncertain()
                return cycle_results

        # 2. Cross-Asset Alignment Verification
        for bar_idx, candle_ts in unprocessed_indices:
            for symbol in self.SYMBOLS:
                df_s = candle_data.get(symbol)
                if df_s is None or len(df_s) <= bar_idx or str(df_s.iloc[bar_idx]["timestamp"]) != candle_ts:
                    gap_msg = (f"CROSS_ASSET DATA GAP: Symbol {symbol} missing or misaligned candle at {candle_ts} (idx={bar_idx}).")
                    logger.error(gap_msg)
                    self._log_data_gap(symbol, gap_msg)
                    self._mark_data_gap_uncertain()
                    return cycle_results

        logger.info(f"Continuity verification PASSED for {len(unprocessed_indices)} candles. Catching up sequentially...")
        self._clear_data_gap_uncertain()

        # 3. Sequential Execution
        for bar_idx, candle_ts in unprocessed_indices:
            logger.info(f"Processing closed candle: {candle_ts} (idx={bar_idx})")
            
            # Slice each asset dataframe up to bar_idx + 1 to prevent lookahead
            sliced_data = {}
            for s in self.SYMBOLS:
                df_s = candle_data.get(s)
                if df_s is not None and len(df_s) > bar_idx:
                    sliced_data[s] = df_s.iloc[:bar_idx + 1]

            # A. Update exits for active shadow positions first
            for symbol, pos in list(self.active_shadow_positions.items()):
                df_sym = sliced_data.get(symbol)
                if df_sym is None or len(df_sym) < 21: continue
                close_t = float(df_sym.iloc[-1]["close"])
                high_t = float(df_sym.iloc[-1]["high"])
                
                # Check Stop Loss (2 ATR) or Donchian 20 Exit
                prior_highs_20 = df_sym["high"].iloc[-21:-1]
                exit_level = float(prior_highs_20.max())
                
                stopped_out = (high_t >= pos["stop_loss_price"])
                channel_exit = (close_t >= exit_level)
                
                if stopped_out or channel_exit:
                    exit_price = pos["stop_loss_price"] if stopped_out else close_t
                    exit_reason = "STOP_LOSS" if stopped_out else "DONCHIAN_EXIT"
                    realized_pnl = pos["size"] * (pos["entry_price"] - exit_price)
                    fee_entry = pos["size"] * pos["entry_price"] * 0.0005
                    fee_exit = pos["size"] * exit_price * 0.0005
                    net_pnl = realized_pnl - fee_entry - fee_exit
                    
                    self.wallet_balance += net_pnl
                    self.governor.release_position(symbol)
                    del self.active_shadow_positions[symbol]
                    logger.info(f"Shadow position CLOSED: {symbol} via {exit_reason} at {exit_price:.2f}, Net PnL: ${net_pnl:+.2f}")

            # B. Compute current MtM Unrealized PnL
            u_pnl = 0.0
            for symbol, pos in self.active_shadow_positions.items():
                df_sym = sliced_data.get(symbol)
                if df_sym is not None and len(df_sym) > 0:
                    close_curr = float(df_sym.iloc[-1]["close"])
                    u_pnl += pos["size"] * (pos["entry_price"] - close_curr)
                    u_pnl -= pos["size"] * close_curr * 0.0005

            # C. Detect candidate breakdowns on this candle
            candidates = []
            for symbol in self.SYMBOLS:
                df = sliced_data.get(symbol)
                if df is None or len(df) < 56: continue

                prior_lows = df["low"].iloc[-56:-1]
                lower_55 = float(prior_lows.min())
                close_t = float(df.iloc[-1]["close"])

                if close_t < lower_55: # Short breakdown
                    sig_id = f"SHORT_{symbol}_{candle_ts.replace(' ', '_').replace(':', '')}"
                    candidates.append({
                        "symbol": symbol,
                        "signal_id": sig_id,
                        "candle_timestamp": candle_ts,
                        "entry_price": close_t,
                        "lower_channel": lower_55,
                        "df": df
                    })

            # D. Batch Evaluate through PortfolioRiskGovernor
            if candidates:
                logger.info(f"Detected {len(candidates)} candidate breakdown(s) at {candle_ts}. Evaluating via PortfolioRiskGovernor...")
                batch_results = self.governor.evaluate_candidate_batch(
                    candle_timestamp=candle_ts,
                    candidates=candidates,
                    wallet_balance=self.wallet_balance,
                    unrealized_pnl=u_pnl
                )
                
                for res, cand in zip(batch_results, self.governor.rank_candidates(candidates)):
                    cycle_results.append(res)
                    logger.info(f"Signal {res['symbol']} ({res['signal_id']}) -> {res['decision']} (Reason: {res['reject_reason']})")
                    
                    if res["decision"] == "ACCEPTED":
                        df_c = cand["df"]
                        atr_series = self.feature_extractor._compute_atr_series(df_c["high"], df_c["low"], df_c["close"], period=14)
                        atr_t = float(atr_series.iloc[-1])
                        price_risk_dist = 2.0 * atr_t
                        sl_price = cand["entry_price"] + price_risk_dist
                        qty = res["desired_risk_usd"] / price_risk_dist if price_risk_dist > 0 else 0.0
                        
                        self.active_shadow_positions[res["symbol"]] = {
                            "signal_id": res["signal_id"],
                            "symbol": res["symbol"],
                            "entry_price": cand["entry_price"],
                            "stop_loss_price": sl_price,
                            "size": qty,
                            "allocated_risk_usd": res["desired_risk_usd"],
                            "entry_time": candle_ts
                        }

            self.processed_candles.add(candle_ts)
            self.last_processed_candle_timestamp = candle_ts
            self._save_state()

        return cycle_results

    def fetch_live_public_candles(self) -> Dict[str, pd.DataFrame]:
        """
        Fetches the latest public 4H klines directly from Binance Futures public REST endpoint.
        Requires ZERO API keys. Read-only market data.
        """
        import urllib.request
        candle_data = {}
        for s in self.SYMBOLS:
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={s}&interval=4h&limit=100"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                    # Parse klines: [open_time, open, high, low, close, volume, close_time, ...]
                    rows = []
                    # Exclude the very last bar if it's currently open (unclosed)
                    for item in raw[:-1]:
                        open_t = datetime.fromtimestamp(item[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                        rows.append({
                            "timestamp": open_t,
                            "open": float(item[1]),
                            "high": float(item[2]),
                            "low": float(item[3]),
                            "close": float(item[4]),
                            "volume": float(item[5])
                        })
                    df = pd.DataFrame(rows)
                    candle_data[s] = df
            except Exception as e:
                logger.error(f"Failed to fetch public klines for {s}: {e}")
                self._log_data_gap(s, str(e))
        return candle_data

    def run_continuous(self, poll_interval_sec: int = 60, max_cycles: Optional[int] = None) -> None:
        """
        Runs autonomous shadow telemetry observation loop.
        Polls live public candles, detects new closed bars, and logs telemetry.
        """
        logger.info(f"Starting continuous Stage 1 shadow observation (poll interval: {poll_interval_sec}s, PID: {os.getpid()})...")
        cycles = 0
        while True:
            try:
                cycles += 1
                self._write_heartbeat(cycles)
                logger.info(f"--- Cycle {cycles} (PID {os.getpid()}): Polling live public market data ---")
                candle_data = self.fetch_live_public_candles()
                if len(candle_data) == len(self.SYMBOLS):
                    res = self.poll_and_evaluate_cycle(candle_data)
                    logger.info(f"Cycle {cycles} complete. Telemetry records emitted: {len(res)}, Active shadow positions: {len(self.active_shadow_positions)}")
                else:
                    logger.warning(f"Incomplete candle data fetched: {len(candle_data)}/{len(self.SYMBOLS)} assets")

                if max_cycles and cycles >= max_cycles:
                    logger.info(f"Reached max_cycles={max_cycles}. Exiting observation loop.")
                    break

                time.sleep(poll_interval_sec)
            except KeyboardInterrupt:
                logger.info("Observation loop stopped by user interrupt.")
                break
            except Exception as e:
                logger.error(f"Unexpected error in shadow observer loop: {e}", exc_info=True)
                time.sleep(poll_interval_sec)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Stage 1 Prospective Shadow Telemetry Observer")
    parser.add_argument("--cycles", type=int, default=None, help="Max cycles to run (None for indefinite)")
    parser.add_argument("--interval", type=int, default=60, help="Poll interval in seconds")
    parser.add_argument("--once", action="store_true", help="Run exactly one cycle and exit")
    args = parser.parse_args()

    observer = Stage1ShadowObserver()
    if args.once:
        observer.run_continuous(poll_interval_sec=1, max_cycles=1)
    else:
        observer.run_continuous(poll_interval_sec=args.interval, max_cycles=args.cycles)


