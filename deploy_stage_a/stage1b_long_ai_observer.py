"""
Stage 1b: LONG + Ridge AI shadow observer (4H, shadow only)
===========================================================

Purpose (BOT_RELEASE_POLICY.md, mục 3 + 10): collect prospective evidence for
the frozen LONG AI negative-veto filter, independently of Stage 1 (SHORT).

Every Donchian 55/20 LONG breakout signal of the BASELINE strategy is recorded
together with the frozen Ridge decision (PASS / VETO) BEFORE its outcome is
known. Each signal is then followed to its counterfactual baseline exit using
exactly the research rules, so PASS and VETO trades share the same entry, exit,
fee and slippage assumptions:

  - signal at close of bar t when close_t > max(high[t-55 .. t-1]) and the
    baseline track for that asset is flat                (DonchianBreakoutStrategy)
  - entry at OPEN of bar t+1 with slippage 0.03 %, fee 0.05 %   (ExecutionEngine)
  - initial stop = close_t - 2 * ATR14; stop checked on every bar's low,
    gap-through filled at min(open, stop)
  - exit at next OPEN after close_t < min(low[t-20 .. t-1])
  - realized R = net PnL per unit / (2 * ATR14_t)          (dataset_builder.py)

The baseline track is per asset and ignores the AI decision (Stage C "identical
signal stream"): a vetoed signal still occupies its asset's track until its
counterfactual exit, exactly like the training set.

SAFETY INVARIANTS
  1. No trading client, no API keys, no order code. Public klines only.
  2. Own process, state, logs (deploy_stage_a/logs/stage1b/). Never touches
     Stage 1 files or manifest.
  3. Frozen artifacts only (models/model_manifest.json); the hashes are
     verified at startup against STAGE1B_MANIFEST.json and the observer
     refuses to run on a mismatch.
  4. No lookahead: features and decision use bars <= t only; outcomes are
     filled in strictly later, in a separate OUTCOME record.

Run from repo root:  python -m deploy_stage_a.stage1b_long_ai_observer --interval 60
"""
import argparse
import hashlib
import json
import logging
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from backtest.engine.costs import TradingCosts  # noqa: E402
from backtest.strategies.donchian_breakout import DonchianBreakoutStrategy  # noqa: E402
from deploy_stage_a.feature_extractor import FeatureExtractor  # noqa: E402
from deploy_stage_a.shadow_engine import ShadowExecutionEngine  # noqa: E402

logger = logging.getLogger("Stage1bLongAIObserver")

BASE_DIR = Path(__file__).parent
DEFAULT_LOG_DIR = BASE_DIR / "logs" / "stage1b"
MANIFEST_PATH = BASE_DIR / "STAGE1B_MANIFEST.json"

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
INTERVAL = pd.Timedelta(hours=4)
KLINE_LIMIT = 1500          # long buffer so EMA200 / percentile features converge like training
WARMUP_BARS = 60            # dataset_builder.build_reconciled_dataset(warmup_bars=60)
HISTORY_WINDOW = 200        # Backtester: df.iloc[max(0, i - 200): i + 1]
RISK_PER_TRADE_USD = 10.0   # 1 % of the $1000 reference equity, for $ counterfactuals
FEE_RATE = 0.0005
SLIPPAGE_RATE = 0.0003


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frozen_component_paths() -> Dict[str, Path]:
    root = BASE_DIR.parent
    return {
        "deploy_stage_a/stage1b_long_ai_observer.py": BASE_DIR / "stage1b_long_ai_observer.py",
        "deploy_stage_a/feature_extractor.py": BASE_DIR / "feature_extractor.py",
        "deploy_stage_a/shadow_engine.py": BASE_DIR / "shadow_engine.py",
        "deploy_stage_a/models/model_manifest.json": BASE_DIR / "models" / "model_manifest.json",
        "deploy_stage_a/models/frozen_ridge_v1.joblib": BASE_DIR / "models" / "frozen_ridge_v1.joblib",
        "deploy_stage_a/models/frozen_scaler_v1.joblib": BASE_DIR / "models" / "frozen_scaler_v1.joblib",
        "backtest/strategies/donchian_breakout.py": root / "backtest" / "strategies" / "donchian_breakout.py",
        "backtest/engine/costs.py": root / "backtest" / "engine" / "costs.py",
    }


def verify_frozen_components(manifest_path: Path = MANIFEST_PATH) -> List[str]:
    """Return a list of mismatches between files on disk and the Stage 1b manifest."""
    if not manifest_path.exists():
        return [f"manifest missing: {manifest_path}"]
    expected = json.loads(manifest_path.read_text())["component_sha256_digests"]
    problems = []
    for rel, path in frozen_component_paths().items():
        if rel not in expected:
            problems.append(f"{rel}: not in manifest")
        elif sha256_file(path) != expected[rel]:
            problems.append(f"{rel}: hash mismatch")
    return problems


class Stage1bLongAIObserver:
    def __init__(self, log_dir: Optional[Path] = None, engine: Optional[ShadowExecutionEngine] = None):
        self.log_dir = Path(log_dir) if log_dir else DEFAULT_LOG_DIR
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.log_dir / "stage1b_state.json"
        self.telemetry_file = self.log_dir / "stage1b_telemetry.jsonl"
        self.heartbeat_file = self.log_dir / "stage1b_heartbeat.json"
        self.gap_log = self.log_dir / "stage1b_data_gaps.jsonl"

        self.engine = engine or ShadowExecutionEngine(manifest_path=BASE_DIR / "models" / "model_manifest.json")
        self.features = FeatureExtractor(entry_period=55, exit_period=20, atr_multiplier=2.0)
        self.strategy = DonchianBreakoutStrategy(entry_period=55, exit_period=20, atr_multiplier=2.0)
        self.costs = TradingCosts(fee_rate=FEE_RATE, slippage_rate=SLIPPAGE_RATE)

        # Persistent state
        self.t0_candle: Optional[str] = None           # first candle eligible for recording
        self.last_processed: Optional[str] = None
        self.tracks: Dict[str, Dict[str, Any]] = {s: {"pending": None, "position": None} for s in SYMBOLS}
        self.recorded_signal_ids: set = set()
        self.data_status = "OK"                        # OK | DATA_GAP
        self._load_state()

    # ------------------------------------------------------------------ state
    def _load_state(self):
        if not self.state_file.exists():
            return
        state = json.loads(self.state_file.read_text())  # fail loudly on corruption; launchd restarts
        self.t0_candle = state.get("t0_candle")
        self.last_processed = state.get("last_processed")
        self.tracks.update(state.get("tracks", {}))
        self.recorded_signal_ids = set(state.get("recorded_signal_ids", []))

    def _save_state(self):
        state = {
            "t0_candle": self.t0_candle,
            "last_processed": self.last_processed,
            "tracks": self.tracks,
            "recorded_signal_ids": sorted(self.recorded_signal_ids),
            "updated_at": str(datetime.now(timezone.utc)),
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, default=str))
        os.replace(tmp, self.state_file)

    def _emit(self, record: Dict[str, Any]):
        with open(self.telemetry_file, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _log_gap(self, msg: str, event: str = "DATA_GAP_DETECTED"):
        with open(self.gap_log, "a") as f:
            f.write(json.dumps({"event": event, "timestamp": str(datetime.now(timezone.utc)), "detail": msg}) + "\n")

    def write_heartbeat(self, cycles: int, status: str = "OK", error: Optional[str] = None):
        hb = {
            "pid": os.getpid(),
            "timestamp": str(datetime.now(timezone.utc)),
            "cycles_completed": cycles,
            "status": status,
            "data_status": self.data_status,
            "t0_candle": self.t0_candle,
            "last_processed": self.last_processed,
            "open_baseline_positions": sorted(s for s, t in self.tracks.items() if t.get("position")),
            "signals_recorded": len(self.recorded_signal_ids),
            "error": error,
        }
        tmp = self.heartbeat_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(hb, indent=2))
        os.replace(tmp, self.heartbeat_file)

    # ----------------------------------------------------- per-bar simulation
    def _step_bar(self, symbol: str, df: pd.DataFrame, i: int, record: bool) -> List[Dict[str, Any]]:
        """Advance one asset's baseline track by bar i, mirroring backtest.engine.Backtester.run."""
        out: List[Dict[str, Any]] = []
        track = self.tracks[symbol]
        bar = df.iloc[i]
        ts = str(bar["timestamp"])

        # 1. pending order from previous close executes at this bar's OPEN
        pending = track["pending"]
        if pending is not None:
            if pending["action"] == "BUY" and track["position"] is None:
                exec_price, fee = self.costs.calculate_entry_execution(float(bar["open"]), "LONG")
                track["position"] = {
                    **pending["meta"],
                    "entry_time": ts,
                    "entry_price": exec_price,
                    "entry_fee_rate": fee,
                    "stop_loss": pending["stop_loss"],
                }
            elif pending["action"] == "CLOSE" and track["position"] is not None:
                rec = self._close(symbol, float(bar["open"]), ts, "SIGNAL_CLOSE")
                if rec:
                    out.append(rec)
            track["pending"] = None

        # 2. intra-bar stop on this bar's low (gap-through fills at open)
        pos = track["position"]
        if pos is not None and float(bar["low"]) <= pos["stop_loss"]:
            rec = self._close(symbol, min(float(bar["open"]), pos["stop_loss"]), ts, "STOP_LOSS")
            if rec:
                out.append(rec)

        # 3. strategy at this bar's close (same window as Backtester)
        window = df.iloc[max(0, i - HISTORY_WINDOW): i + 1]
        sig = self.strategy.on_bar(bar, window)
        if sig.action in ("BUY", "CLOSE"):
            pending = {"action": sig.action, "stop_loss": float(sig.stop_loss), "meta": {}}
            if sig.action == "BUY" and track["position"] is None:
                # This breakout becomes a baseline trade at the next open: decide with the frozen AI now.
                sid = f"LONG_{symbol}_{ts.replace(' ', '_').replace(':', '')}"
                atr_t = float(self.features._compute_atr_series(df["high"].iloc[: i + 1], df["low"].iloc[: i + 1],
                                                                df["close"].iloc[: i + 1], period=14).iloc[-1])
                pending["meta"] = {"signal_id": sid, "signal_time": ts, "signal_close": float(bar["close"]),
                                   "atr_t": atr_t, "recorded": False}
                if record and sid not in self.recorded_signal_ids:
                    out.append(self._decide(symbol, df, i, sid, ts, float(bar["close"]), float(sig.stop_loss), atr_t))
                    pending["meta"]["recorded"] = True
                    pending["meta"]["ai_decision"] = out[-1]["ai_decision"]
                    pending["meta"]["ai_predicted_r"] = out[-1]["ai_predicted_r"]
            track["pending"] = pending
        return out

    def _decide(self, symbol, df, i, sid, ts, close_t, stop_loss, atr_t) -> Dict[str, Any]:
        btc_df = None if symbol == "BTCUSDT" else self._btc_df
        feats = self.features.extract_features_at_t(t_idx=i, df=df, btc_df=btc_df, direction="LONG")
        res = self.engine.evaluate_candidate(timestamp=ts, asset=symbol, breakout_id=sid, features=feats,
                                             baseline_signal="BUY", baseline_entry_price=close_t)
        self.recorded_signal_ids.add(sid)
        rec = {
            "record_type": "SIGNAL",
            "stage": "1b",
            "signal_id": sid,
            "asset": symbol,
            "side": "LONG",
            "timeframe": "4h",
            "signal_time": ts,
            "decision_time_utc": res["prediction_timestamp"],
            "signal_close": close_t,
            "planned_stop": stop_loss,
            "atr_t": atr_t,
            "ai_predicted_r": res["ai_predicted_r"],
            "ai_decision": res["ai_decision"],
            "threshold": res["threshold"],
            "model_hash": res["model_hash"],
            "scaler_hash": res["scaler_hash"],
            "feature_schema_version": res["feature_schema_version"],
            "features": {k: (float(v) if isinstance(v, (int, float)) else str(v)) for k, v in feats.items()},
        }
        self._emit(rec)
        logger.info(f"SIGNAL {sid}: predicted_R={res['ai_predicted_r']:+.4f} -> {res['ai_decision']}")
        return rec

    def _close(self, symbol: str, base_price: float, ts: str, reason: str) -> Optional[Dict[str, Any]]:
        track = self.tracks[symbol]
        pos = track["position"]
        track["position"] = None
        exit_price, exit_fee = self.costs.calculate_exit_execution(base_price, "LONG")
        if not pos.get("recorded"):
            return None  # pre-T0 track position: occupies the track but is not part of the sample
        per_unit = (exit_price - pos["entry_price"]) - pos["entry_price"] * pos["entry_fee_rate"] - exit_price * exit_fee
        risk_per_unit = 2.0 * pos["atr_t"]
        realized_r = per_unit / risk_per_unit if risk_per_unit > 0 else 0.0
        baseline_pnl = realized_r * RISK_PER_TRADE_USD
        vetoed = pos.get("ai_decision") == "VETO"
        rec = {
            "record_type": "OUTCOME",
            "stage": "1b",
            "signal_id": pos["signal_id"],
            "asset": symbol,
            "ai_decision": pos.get("ai_decision"),
            "ai_predicted_r": pos.get("ai_predicted_r"),
            "entry_time": pos["entry_time"],
            "entry_price": pos["entry_price"],
            "exit_time": ts,
            "exit_price": exit_price,
            "exit_reason": reason,
            "realized_r": realized_r,
            "baseline_counterfactual_pnl": baseline_pnl,
            "shadow_realized_pnl": 0.0 if vetoed else baseline_pnl,
            "avoided_loss": -baseline_pnl if (vetoed and baseline_pnl < 0) else 0.0,
            "opportunity_cost": baseline_pnl if (vetoed and baseline_pnl > 0) else 0.0,
            "risk_per_trade_usd": RISK_PER_TRADE_USD,
            "fee_rate": FEE_RATE,
            "slippage_rate": SLIPPAGE_RATE,
        }
        self._emit(rec)
        logger.info(f"OUTCOME {pos['signal_id']} [{pos.get('ai_decision')}]: {reason} R={realized_r:+.3f}")
        return rec

    # -------------------------------------------------------------- cycle
    def _validate(self, data: Dict[str, pd.DataFrame]) -> Optional[str]:
        btc = data.get("BTCUSDT")
        if btc is None or len(btc) < WARMUP_BARS + 2:
            return "BTCUSDT buffer missing or too short"
        steps = btc["timestamp"].diff().dropna()
        if not (steps == INTERVAL).all():
            return "BTCUSDT buffer has non-4h steps"
        for s in SYMBOLS:
            df = data.get(s)
            if df is None or len(df) != len(btc) or not (df["timestamp"].values == btc["timestamp"].values).all():
                return f"{s} missing or misaligned with BTCUSDT"
        return None

    def process(self, data: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
        """Process every new closed bar in order. Returns emitted telemetry records."""
        problem = self._validate(data)
        if problem:
            if self.data_status == "OK":
                logger.error(f"DATA GAP: {problem}")
                self._log_gap(problem)
            self.data_status = "DATA_GAP"
            return []
        if self.data_status != "OK":
            logger.warning("DATA GAP RECOVERED: buffers aligned again")
            self._log_gap("buffers aligned again", event="DATA_GAP_RECOVERED")
            self.data_status = "OK"

        stamps = [str(t) for t in data["BTCUSDT"]["timestamp"]]
        self._btc_df = data["BTCUSDT"]
        out: List[Dict[str, Any]] = []

        if self.last_processed is None:
            # Cold start: replay history to reconstruct each asset's baseline track,
            # recording nothing. Signals from the next closed bar onward are recorded.
            for i in range(WARMUP_BARS, len(stamps)):
                for s in SYMBOLS:
                    self._step_bar(s, data[s], i, record=False)
            self.last_processed = stamps[-1]
            self.t0_candle = str(pd.Timestamp(stamps[-1]) + INTERVAL)
            self._save_state()
            logger.info(f"Cold start: tracks reconstructed through {self.last_processed}; T0 candle = {self.t0_candle}")
            self._emit({"record_type": "T0", "stage": "1b", "t0_candle": self.t0_candle,
                        "replayed_through": self.last_processed,
                        "pre_t0_open_tracks": sorted(s for s, t in self.tracks.items() if t["position"] or t["pending"]),
                        "timestamp_utc": str(datetime.now(timezone.utc))})
            return out

        if self.last_processed not in stamps:
            msg = f"last processed candle {self.last_processed} not in buffer [{stamps[0]} .. {stamps[-1]}]"
            if pd.Timestamp(self.last_processed) < pd.Timestamp(stamps[0]):
                msg = "UNBRIDGEABLE: " + msg
            logger.error(msg)
            self._log_gap(msg)
            self.data_status = "DATA_GAP"
            return out

        start = stamps.index(self.last_processed) + 1
        for i in range(start, len(stamps)):
            for s in SYMBOLS:
                out.extend(self._step_bar(s, data[s], i, record=True))
            self.last_processed = stamps[i]
            self._save_state()
        return out

    # ---------------------------------------------------------- live feed
    @staticmethod
    def fetch_public_klines(symbol: str, limit: int = KLINE_LIMIT) -> pd.DataFrame:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=4h&limit={limit}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        last_err = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(2 * (attempt + 1))
        else:
            raise ConnectionError(f"{symbol}: {last_err}")
        now_ms = time.time() * 1000
        rows = [{
            "timestamp": pd.Timestamp(int(k[0]), unit="ms", tz="UTC"),
            "open": float(k[1]), "high": float(k[2]), "low": float(k[3]),
            "close": float(k[4]), "volume": float(k[5]),
        } for k in raw if int(k[6]) < now_ms]  # closed candles only
        return pd.DataFrame(rows)

    def run(self, interval_s: int = 60, max_cycles: Optional[int] = None):
        problems = verify_frozen_components()
        if problems:
            for p in problems:
                logger.critical(f"FROZEN COMPONENT CHECK FAILED: {p}")
            self.write_heartbeat(0, status="FROZEN_CHECK_FAILED", error="; ".join(problems))
            raise SystemExit(2)
        logger.info(f"Stage 1b observer started (PID {os.getpid()}), frozen components verified")
        cycles = 0
        while True:
            cycles += 1
            try:
                data = {}
                for s in SYMBOLS:
                    try:
                        data[s] = self.fetch_public_klines(s)
                    except ConnectionError as e:
                        logger.warning(f"fetch failed, skipping cycle: {e}")
                        break
                if len(data) == len(SYMBOLS):
                    recs = self.process(data)
                    if recs:
                        logger.info(f"Cycle {cycles}: emitted {len(recs)} record(s)")
                self.write_heartbeat(cycles)
            except Exception as e:  # noqa: BLE001
                logger.error(f"cycle error: {e}", exc_info=True)
                self.write_heartbeat(cycles, status="LOOP_ERROR", error=str(e)[:300])
            if max_cycles and cycles >= max_cycles:
                return
            time.sleep(interval_s)


def main():
    ap = argparse.ArgumentParser(description="Stage 1b LONG + AI shadow observer")
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--cycles", type=int, default=None)
    args = ap.parse_args()
    DEFAULT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(DEFAULT_LOG_DIR / "stage1b_observer.log")],
    )
    Stage1bLongAIObserver().run(interval_s=args.interval, max_cycles=args.cycles)


if __name__ == "__main__":
    main()
