import sys
import os
import time
import json
from pathlib import Path
from typing import Dict, Any, List, Optional
import pandas as pd
import requests

from shadow_engine import ShadowExecutionEngine
from feature_extractor import FeatureExtractor
from binance_executor import BinanceExecutor, credentials_from_env
from paper_portfolio import DualPaperPortfolio
from reconciliation_engine import ReconciliationEngine
from state_io import atomic_write_json, state_lock
from kill_switch import DrawdownKillSwitch, entries_allowed


def load_env_file():
    """Simple robust .env loader without third-party dependencies."""
    for env_path in [Path.cwd() / ".env", Path(__file__).parent / ".env", Path(__file__).parent.parent / ".env"]:
        if env_path.exists():
            with open(env_path, "r") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and (k not in os.environ or (v and not os.environ[k])):
                            os.environ[k] = v


class LiveShadowRunner:
    """
    Stage A: Live Shadow Execution Runner (Standalone VPS Deployment Edition).
    Listens for new 4h closed candles, extracts 23 features with zero lookahead,
    evaluates against the frozen AI Veto Filter, and records audit telemetry logs.
    """

    BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"

    def send_telegram_alert(self, message: str) -> bool:
        """Sends real-time HTML notification via Telegram Bot if credentials are configured."""
        if os.environ.get("TELEGRAM_ALERTS", "on").strip().lower() in ("0", "off", "false", "no"):
            return False  # e.g. a DRY_RUN soak that must not notify the real chat
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            return False
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = {
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }
            res = requests.post(url, json=payload, timeout=10)
            return res.status_code == 200
        except Exception as e:
            print(f"⚠️ [Telegram Alert Warning] Could not send notification: {e}")
            return False


    def __init__(
        self,
        symbols: List[str] = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"],
        interval: str = "4h",
        intervals: Optional[List[str]] = None,
        manifest_path: Optional[Path] = None,
        log_dir: Optional[Path] = None
    ):
        self.symbols = symbols
        self.interval = interval
        if intervals is not None:
            self.intervals = intervals
        elif interval != "4h":
            self.intervals = [interval]
        else:
            # Default to Multi-Timeframe: 15m, 1h, 4h
            self.intervals = ["15m", "1h", "4h"]
        if manifest_path is None:
            manifest_path = Path(__file__).parent / "models" / "model_manifest.json"

        self.engine = ShadowExecutionEngine(manifest_path=manifest_path)
        self.feature_extractor = FeatureExtractor(entry_period=55, exit_period=20, atr_multiplier=2.0)

        load_env_file()
        binance_mode = os.environ.get("BINANCE_MODE", "DRY_RUN")
        market_type = os.environ.get("BINANCE_MARKET_TYPE", "FUTURES")
        api_key, api_secret = credentials_from_env(binance_mode, market_type)
        risk_pct = float(os.environ.get("RISK_PER_TRADE_PCT", "0.01"))
        max_order = float(os.environ.get("MAX_ORDER_USDT", "500.0"))

        self.executor = BinanceExecutor(
            api_key=api_key,
            api_secret=api_secret,
            mode=binance_mode,
            market_type=market_type,
            risk_per_trade_pct=risk_pct,
            max_order_usdt=max_order
        )

        if log_dir is None:
            log_dir = Path(__file__).parent / "logs"
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.jsonl_log = self.log_dir / "live_shadow_telemetry.jsonl"
        self.incident_log = self.log_dir / "infrastructure_incidents.jsonl"
        self.state_file = self.log_dir / "live_runner_state.json"
        self.processed_signals: set = set()
        self.active_trades: Dict[str, Dict[str, Any]] = {}
        self.kill_switch = DrawdownKillSwitch(
            state_file=self.log_dir / "kill_switch_state.json",
            alert_fn=self.send_telegram_alert,
        )

        self.paper_portfolio = DualPaperPortfolio(
            initial_capital=10000.0,
            risk_per_trade_pct=risk_pct,
            state_file=self.log_dir / "paper_portfolio_state.json"
        )

        self._load_state()

        # Cache of recent candles: {symbol: DataFrame}
        self.candle_cache: Dict[str, pd.DataFrame] = {}
        # Clock used to reject late entries (injectable for tests).
        self.now_fn = lambda: pd.Timestamp.now(tz="UTC")

        # Position Reconciliation & Execution Safety
        self.reconciliation_engine = ReconciliationEngine(
            executor=self.executor,
            state_file=self.state_file,
            paper_portfolio=self.paper_portfolio,
            alert_fn=self.send_telegram_alert
        )
        self.trading_permitted = False
        self.run_startup_reconciliation()

    def run_startup_reconciliation(self, context: str = "STARTUP"):
        """Reconciles local state against the exchange; locks trading on failure.
        context: STARTUP (before trading) or PERIODIC (while running)."""
        print(f"\n🔍 [{context} RECONCILIATION] Reconciling local state against Exchange truth...")
        report = self.reconciliation_engine.reconcile()
        self.trading_permitted = report.trading_permitted
        if not self.trading_permitted:
            print(f"🛑 [TRADING LOCKED] {context.title()} reconciliation failed or triggered Circuit Breaker!")
            self.log_incident(f"{context}_RECONCILIATION_FAILED",
                              f"Circuit breaker triggered on {context.lower()} reconciliation", affects_validity=True)
        else:
            self._load_state()
            print(f"✅ [TRADING UNLOCKED] Startup reconciliation succeeded. Active trades synchronized ({len(self.active_trades)} active).")

    def log_incident(
        self,
        incident_type: str,
        description: str,
        signal_id: Optional[str] = None,
        affects_validity: bool = False,
        resolution: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Formally logs an infrastructure or data lineage incident.
        Maintains an unalterable audit trail for Stage A evaluation.
        """
        from datetime import datetime, timezone
        incident_entry = {
            "incident_id": f"INC_{int(datetime.now(timezone.utc).timestamp()*1000)}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "incident_type": incident_type,
            "signal_id": signal_id,
            "affects_validity": affects_validity,
            "description": description,
            "resolution": resolution
        }
        with open(self.incident_log, "a") as f:
            f.write(json.dumps(incident_entry) + "\n")
        print(f"⚠️ [INCIDENT LOGGED] {incident_type} (Affects Validity: {affects_validity}): {description}")
        return incident_entry

    def _load_state(self):
        """Loads persistent state to prevent duplicate executions across restarts."""
        if self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    state = json.load(f)
                    self.processed_signals = set(state.get("processed_signals", []))
                    self.active_trades = state.get("active_trades", {})
            except Exception as e:
                print(f"⚠️ [State Warning] Could not load state: {e}")

    def _save_state(self):
        """Saves persistent state to disk."""
        state = {
            "processed_signals": list(self.processed_signals),
            "active_trades": self.active_trades
        }
        with state_lock(self.state_file):
            atomic_write_json(self.state_file, state)

    def _close_position_on_exchange(
        self, symbol: str, trade: Dict[str, Any], side: str, size: float, reason: str
    ) -> "tuple[bool, Dict[str, Any]]":
        """
        Market-closes this trade's position and confirms it against the exchange position.
        The protective stop is cancelled only after the close is confirmed. If the position
        is already flat (stop filled on the exchange) nothing is sent.
        Returns (closed, order_result).
        """
        def held() -> Optional[float]:
            amt = self.executor._position_amount(symbol)
            if amt is None:
                return None
            return amt if side == "LONG" else -amt

        before = held()
        if before is None:
            self.log_incident("EXIT_POSITION_UNREADABLE",
                              f"{symbol}: cannot read exchange position; exit ({reason}) retried next cycle")
            return False, {"status": "POSITION_UNREADABLE"}

        res: Dict[str, Any] = {"status": "ALREADY_FLAT"}
        if before > 0 and self.executor.format_quantity(symbol, before) <= 0:
            # A remainder below one lot step cannot be closed by a market order; retrying would
            # loop forever. Treat it as flat but record it.
            self.log_incident("EXIT_SUBSTEP_REMAINDER",
                              f"{symbol} {side}: remainder {before} is below one lot step; treated as flat ({reason})")
            before = 0.0
        if before > 0:
            qty = min(float(size), before)
            res = self.executor.close_position_market(symbol, side, qty)
            after = held()
            step = self.executor.symbol_filters.get(symbol, {}).get("step_size", 0.0)
            if after is None or after > before - qty + step / 2:
                failures = int(trade.get("exit_close_failures", 0)) + 1
                trade["exit_close_failures"] = failures
                if failures > 1 and failures % 30:
                    return False, res  # already reported; avoid alert spam while retrying
                self.log_incident(
                    "EXIT_CLOSE_FAILED",
                    f"{symbol} {side}: market close for {reason} not confirmed (held {before} -> {after}, attempt {failures}). "
                    f"Stop kept, exit retried next cycle. Result: {res}",
                    affects_validity=True,
                )
                self.send_telegram_alert(
                    f"🚨 <b>[EXIT FAILED]</b> {symbol} {side}: market close not confirmed. "
                    f"Stop-loss kept on exchange; retrying next cycle.\n<code>{res}</code>"
                )
                return False, res

        if trade.get("sl_order_id"):
            self.executor.cancel_order(symbol, trade["sl_order_id"])
        return True, res

    def _move_stop_to_breakeven(self, symbol: str, trade: Dict[str, Any], side: str, new_stop: float) -> bool:
        """
        Moves the native exchange stop to `new_stop` without ever leaving the position
        unprotected:
          1. Try to place the new stop BEFORE cancelling the old one.
          2. If the exchange rejects a second stop (e.g. ONE_WAY closePosition -4130),
             cancel the old stop, place the new one, and if that fails re-place the old stop.
          3. If even the old stop cannot be restored, close the position at market.
        Returns True only when a verified stop at `new_stop` is live.
        """
        ok_status = ["NEW", "UNTRIGGERED", "FILLED"]
        pos_mode = self.executor.get_position_mode()
        position_side = side if pos_mode == "HEDGE" else None
        old_sl_id = trade.get("sl_order_id")
        old_stop = float(trade.get("stop_loss", 0.0))

        def place(price: float) -> Dict[str, Any]:
            return self.executor.place_native_stop_loss(
                symbol=symbol, side=side, quantity=trade["size"],
                stop_price=price, position_side=position_side
            )

        def live(res: Dict[str, Any]) -> bool:
            return res.get("status") in ok_status and self.executor.verify_order_status(
                symbol, res.get("orderId"), placed_ok=True)

        # Path 1: new stop first, then cancel old.
        new_sl = place(new_stop)
        if live(new_sl):
            if old_sl_id:
                self.executor.cancel_order(symbol, old_sl_id)
            trade["sl_order_id"] = new_sl.get("orderId")
            return True

        # Path 2: exchange refused a second stop -> swap with rollback.
        if old_sl_id:
            self.executor.cancel_order(symbol, old_sl_id)
        new_sl = place(new_stop)
        if live(new_sl):
            trade["sl_order_id"] = new_sl.get("orderId")
            return True

        restored = place(old_stop) if old_stop > 0 else {"status": "SKIPPED"}
        if live(restored):
            trade["sl_order_id"] = restored.get("orderId")
            self.log_incident(
                "BREAKEVEN_STOP_MOVE_FAILED",
                f"{symbol}: could not move stop to {new_stop}; original stop {old_stop} restored. Error: {new_sl}",
                affects_validity=False,
            )
            return False

        # Unprotected position: emergency close.
        panic = self.executor.close_position_market(symbol, side, trade["size"])
        self.log_incident(
            "BREAKEVEN_STOP_LOST_EMERGENCY_CLOSE",
            f"{symbol}: stop could not be moved or restored; emergency market close result: {panic}",
            affects_validity=True,
        )
        self.send_telegram_alert(
            f"🚨 <b>[EMERGENCY]</b> {symbol}: stop-loss could not be moved or restored. "
            f"Position market-closed. Result: <code>{panic}</code>"
        )
        trade["emergency_closed"] = True
        return False

    def write_heartbeat(self, status: str = "OK", error: Optional[str] = None):
        """Writes log_dir/live_runner_heartbeat.json so the watchdog can tell the daemon is alive."""
        hb = {
            "pid": os.getpid(),
            "timestamp_utc": pd.Timestamp.now(tz="UTC").isoformat(),
            "mode": self.executor.mode,
            "status": status,
            "trading_permitted": bool(getattr(self, "trading_permitted", False)),
            "active_trades": len(self.active_trades),
            "live_trades": sum(1 for t in self.active_trades.values()
                               if t.get("ai_decision") != "VETO" and not t.get("emergency_closed")),
            "kill_switch_tripped": self.kill_switch.is_tripped(),
            "last_error": error,
        }
        try:
            atomic_write_json(self.log_dir / "live_runner_heartbeat.json", hb)
        except Exception as e:  # a heartbeat failure must never stop trading logic
            print(f"⚠️ [Heartbeat Warning] {e}")

    KLINES_FETCH_ATTEMPTS = 3
    KLINES_RETRY_BASE_DELAY_S = 1.0

    def signal_lag_block_reason(self, sig_time: str, interval: str) -> Optional[str]:
        """
        Returns a reason string when a signal's candle closed too long ago to enter safely.

        Entries fill at the current market price while the stop is derived from the signal
        candle's close, so a late entry (e.g. after a restart mid-candle) takes a different
        risk than the strategy planned. Allowed lag: max(180s, fraction * interval).
        """
        try:
            bar_open = pd.Timestamp(sig_time)
            if bar_open.tzinfo is None:
                bar_open = bar_open.tz_localize("UTC")
            span = pd.Timedelta(interval)
        except Exception:
            return f"UNPARSEABLE_SIGNAL_TIME ({sig_time}, {interval})"
        frac = float(os.environ.get("LIVE_ENTRY_MAX_LAG_FRACTION", "0.25"))
        max_lag = max(pd.Timedelta(seconds=180), span * frac)
        lag = self.now_fn() - (bar_open + span)
        if lag > max_lag:
            return f"STALE_SIGNAL (candle closed {lag} ago > max {max_lag})"
        return None

    def fetch_recent_klines(self, symbol: str, interval: Optional[str] = None, limit: int = 150) -> pd.DataFrame:
        """
        Fetches the most recent closed candles from Binance Public REST API.
        Excludes the active unclosed candle (last row).
        """
        iv = interval if interval is not None else self.interval
        params = {"symbol": symbol, "interval": iv, "limit": limit}
        data = None
        for attempt in range(self.KLINES_FETCH_ATTEMPTS):
            try:
                resp = requests.get(self.BINANCE_KLINES_URL, params=params, timeout=10)
                resp.raise_for_status()
                data = resp.json()
                break
            except Exception as e:
                # Transient network errors (TLS handshake / read timeouts) are common; retry briefly.
                if attempt + 1 < self.KLINES_FETCH_ATTEMPTS:
                    time.sleep(self.KLINES_RETRY_BASE_DELAY_S * (2 ** attempt))
                    continue
                print(f"⚠️ [API Warning] Failed to fetch {symbol} ({iv}) klines after "
                      f"{self.KLINES_FETCH_ATTEMPTS} attempts: {e}")
                return pd.DataFrame()
        if not isinstance(data, list) or len(data) < 2:
            print(f"⚠️ [API Warning] Unexpected klines payload for {symbol} ({iv})")
            return pd.DataFrame()

        rows = []
        for kline in data[:-1]:
            rows.append({
                "timestamp": pd.to_datetime(kline[0], unit="ms"),
                "open": float(kline[1]),
                "high": float(kline[2]),
                "low": float(kline[3]),
                "close": float(kline[4]),
                "volume": float(kline[5])
            })

        df = pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)
        return df

    def update_data(self):
        """Fetches recent candles for all tracked assets across all active intervals."""
        curr_prices = {}
        for iv in self.intervals:
            for sym in self.symbols:
                df = self.fetch_recent_klines(sym, interval=iv, limit=120)
                if not df.empty:
                    self.candle_cache[f"{sym}_{iv}"] = df
                    if sym not in self.candle_cache or iv == self.interval:
                        self.candle_cache[sym] = df
                    if sym not in curr_prices:
                        curr_prices[sym] = float(df['close'].iloc[-1])

        # Update mark-to-market valuations for Dual Paper Portfolio
        if curr_prices:
            self.paper_portfolio.update_mark_to_market(curr_prices)
            self.paper_portfolio.save_state()

    def check_active_trade_exits(self) -> List[Dict[str, Any]]:
        """
        Checks if any active trade has hit its Stop Loss or lower channel exit.
        Populates outcome_timestamp and realized metrics only upon exit.
        """
        exited_trades = []
        symbols_to_remove = []

        for trade_key, trade in list(self.active_trades.items()):
            symbol = trade.get("asset", trade_key.split("_")[0])
            tf = trade.get("timeframe", "4h")
            df = self.candle_cache.get(f"{symbol}_{tf}", self.candle_cache.get(symbol, None))
            if df is None or df.empty:
                continue

            latest_bar = df.iloc[-1]
            latest_time = str(latest_bar["timestamp"])
            entry_time = trade["entry_time"]

            if pd.to_datetime(latest_time, utc=True) <= pd.to_datetime(entry_time, utc=True):
                continue

            side = trade.get("side", "LONG")
            bar_low = float(latest_bar["low"])
            bar_high = float(latest_bar["high"])
            bar_close = float(latest_bar["close"])
            stop_loss = float(trade["stop_loss"])
            entry_p = float(trade["entry_price"])
            init_sl = float(trade.get("initial_stop_loss", trade["stop_loss"]))

            # Safeguard 3 (Option B): Breakeven Lock for 15M (move SL to entry when gain >= +1.0R)
            if tf == "15m" and not trade.get("breakeven_locked", False):
                if side == "LONG":
                    r_dist = entry_p - init_sl
                    if r_dist > 0 and bar_close >= entry_p + r_dist:
                        # Update Native Stop on Exchange (never leaves the position unprotected)
                        moved = self._move_stop_to_breakeven(symbol, trade, side, entry_p)
                        if moved:
                            trade["stop_loss"] = entry_p
                            trade["breakeven_locked"] = True
                            stop_loss = entry_p
                        self._save_state()
                        if not moved:
                            if not trade.get("emergency_closed"):
                                continue  # old stop restored; retry on next bar
                        else:
                            be_msg = (
                                f"🛡️ <b>[BREAKEVEN LOCKED - 15M LONG]</b>\n\n"
                                f"• <b>Asset:</b> #{symbol} [15M LONG]\n"
                                f"• <b>Gain Reached:</b> <code>+1.0R</code> (Price: <code>${bar_close:,.2f}</code>)\n"
                                f"• <b>New Stop Loss:</b> <code>${entry_p:,.2f}</code> (Breakeven)\n"
                                f"<i>(Lệnh LONG 15M đã khóa hòa vốn thành công, loại bỏ rủi ro thua lỗ!)</i>"
                            )
                            self.send_telegram_alert(be_msg)
                            print(f"🛡️ [BREAKEVEN LOCKED] {symbol} [15M LONG]: Stop Loss moved to Entry ${entry_p:.2f}")
                else:  # SHORT
                    r_dist = init_sl - entry_p
                    if r_dist > 0 and bar_close <= entry_p - r_dist:
                        # Update Native Stop on Exchange (never leaves the position unprotected)
                        moved = self._move_stop_to_breakeven(symbol, trade, side, entry_p)
                        if moved:
                            trade["stop_loss"] = entry_p
                            trade["breakeven_locked"] = True
                            stop_loss = entry_p
                        self._save_state()
                        if not moved:
                            if not trade.get("emergency_closed"):
                                continue  # old stop restored; retry on next bar
                        else:
                            be_msg = (
                                f"🛡️ <b>[BREAKEVEN LOCKED - 15M SHORT]</b>\n\n"
                                f"• <b>Asset:</b> #{symbol} [15M SHORT]\n"
                                f"• <b>Gain Reached:</b> <code>+1.0R</code> (Price: <code>${bar_close:,.2f}</code>)\n"
                                f"• <b>New Stop Loss:</b> <code>${entry_p:,.2f}</code> (Breakeven)\n"
                                f"<i>(Lệnh SHORT 15M đã khóa hòa vốn thành công, loại bỏ rủi ro thua lỗ!)</i>"
                            )
                            self.send_telegram_alert(be_msg)
                            print(f"🛡️ [BREAKEVEN LOCKED] {symbol} [15M SHORT]: Stop Loss moved to Entry ${entry_p:.2f}")

            exit_reason = None
            exit_price = None

            if trade.get("emergency_closed"):
                # Position was already market-closed by the stop-move safety circuit.
                exit_reason = "EMERGENCY_STOP_FAILURE"
                exit_price = bar_close
            elif side == "LONG":
                if len(df) >= 21:
                    prior_lows = df["low"].iloc[-21:-1]
                else:
                    prior_lows = df["low"].iloc[:-1]
                lower_channel_20 = float(prior_lows.min()) if not prior_lows.empty else float(latest_bar["low"])

                if bar_low <= stop_loss:
                    exit_reason = "STOP_LOSS"
                    exit_price = min(float(latest_bar["open"]), stop_loss)
                elif bar_close < lower_channel_20:
                    exit_reason = "LOWER_CHANNEL"
                    exit_price = bar_close
            else:  # SHORT
                if len(df) >= 21:
                    prior_highs = df["high"].iloc[-21:-1]
                else:
                    prior_highs = df["high"].iloc[:-1]
                upper_channel_20 = float(prior_highs.max()) if not prior_highs.empty else float(latest_bar["high"])

                if bar_high >= stop_loss:
                    exit_reason = "STOP_LOSS"
                    exit_price = max(float(latest_bar["open"]), stop_loss)
                elif bar_close > upper_channel_20:
                    exit_reason = "UPPER_CHANNEL"
                    exit_price = bar_close

            if exit_reason is not None and exit_price is not None:
                size = float(trade["size"])
                entry_price = float(trade["entry_price"])
                # Reconciliation-adopted orphans have no initial_dollar_risk; derive it
                # from the initial stop instead of crashing the daemon loop (KeyError).
                initial_risk = float(trade.get("initial_dollar_risk") or abs(entry_price - init_sl) * size)
                pnl = (exit_price - entry_price) * size if side == "LONG" else (entry_price - exit_price) * size
                realized_r = pnl / initial_risk if initial_risk > 0 else 0.0

                outcome_record = {
                    "event_type": "TRADE_OUTCOME",
                    "breakout_id": trade["breakout_id"],
                    "asset": symbol,
                    "side": side,
                    "timeframe": tf,
                    "entry_time": entry_time,
                    "outcome_timestamp": latest_time,
                    "exit_price": exit_price,
                    "exit_reason": exit_reason,
                    "ai_decision": trade["ai_decision"],
                    "eventual_realized_r": realized_r,
                    "baseline_counterfactual_pnl": pnl,
                    "shadow_realized_pnl": 0.0 if trade["ai_decision"] == "VETO" else pnl,
                    "avoided_loss": -pnl if (trade["ai_decision"] == "VETO" and pnl < 0) else 0.0,
                    "opportunity_cost": pnl if (trade["ai_decision"] == "VETO" and pnl > 0) else 0.0
                }

                if trade.get("ai_decision") == "PASS" and not trade.get("emergency_closed"):
                    # Close first and confirm on the exchange; only then drop the stop.
                    # On failure the trade and its stop stay in place and the exit is retried.
                    closed, exec_res = self._close_position_on_exchange(symbol, trade, side, size, exit_reason)
                    if not closed:
                        continue
                    outcome_record["sell_order_res"] = exec_res
                elif trade.get("sl_order_id"):
                    self.executor.cancel_order(symbol, trade["sl_order_id"])

                # Notify Dual Paper Portfolio
                self.paper_portfolio.on_position_exit(symbol, latest_time, exit_price, exit_reason)

                with open(self.jsonl_log, "a") as f:
                    f.write(json.dumps(outcome_record) + "\n")

                exited_trades.append(outcome_record)
                symbols_to_remove.append(trade_key)

                print(f"🔔 [TRADE OUTCOME RECORDED] {latest_time} | {symbol} [{tf.upper()}] exited via {exit_reason} at ${exit_price:.2f} (Realized R: {realized_r:+.2f}R)")

                outcome_msg = (
                    f"🔔 <b>[STAGE A TRADE OUTCOME RECORDED]</b>\n\n"
                    f"• <b>Asset:</b> #{symbol} (<code>{tf.upper()}</code>)\n"
                    f"• <b>Exit Time:</b> <code>{latest_time}</code>\n"
                    f"• <b>Reason:</b> <code>{exit_reason}</code> at <code>${exit_price:,.2f}</code>\n"
                    f"• <b>Realized R:</b> <code>{realized_r:+.2f}R</code>\n"
                    f"• <b>Baseline PnL:</b> <code>${pnl:+.2f}</code>\n"
                    f"• <b>Original AI Decision:</b> <b>{trade['ai_decision']}</b>\n"
                )
                if trade["ai_decision"] == "VETO":
                    if pnl < 0:
                        outcome_msg += f"• <b>Avoided Loss:</b> <code>${-pnl:.2f}</code> (Veto Successful!)\n"
                    else:
                        outcome_msg += f"• <b>Opportunity Cost:</b> <code>${pnl:.2f}</code>\n"
                self.send_telegram_alert(outcome_msg)

        for sym in symbols_to_remove:
            if sym in self.active_trades:
                del self.active_trades[sym]

        if symbols_to_remove:
            self._save_state()

        return exited_trades

    def scan_for_breakouts(self) -> List[Dict[str, Any]]:
        """
        Scans current bar across all assets and all active intervals for Donchian 55 triggers.
        """
        detections = []
        self.check_active_trade_exits()

        if not getattr(self, "trading_permitted", True):
            print("🛑 [TRADING PAUSED] Circuit breaker active. Reconciliation check required before accepting new signals.")
            return detections

        allowed, ks_reason = entries_allowed(self.kill_switch, self.executor)
        if not allowed:
            # Signals stay unprocessed on purpose: nothing is recorded or traded while blocked.
            print(f"🛑 [ENTRIES BLOCKED] {ks_reason}")
            if not getattr(self, "_last_kill_switch_reason", None) == ks_reason:
                self.log_incident("ENTRIES_BLOCKED_BY_RISK", ks_reason, affects_validity=False)
            self._last_kill_switch_reason = ks_reason
            return detections
        self._last_kill_switch_reason = None

        for iv in self.intervals:
            btc_df = self.candle_cache.get(f"BTCUSDT_{iv}", self.candle_cache.get("BTCUSDT", None))

            for symbol in self.symbols:
                df = self.candle_cache.get(f"{symbol}_{iv}", self.candle_cache.get(symbol, None))
                if df is None or len(df) < 60:
                    continue

                t_idx = len(df) - 1
                bar_t = df.iloc[t_idx]
                sig_time = str(bar_t["timestamp"])
                sig_key = f"{symbol}_{iv}_{sig_time}"
                trade_key = f"{symbol}_{iv}"

                if sig_key in self.processed_signals:
                    continue

                if trade_key in self.active_trades or symbol in self.active_trades:
                    continue

                prior_highs = df["high"].iloc[-56:-1]
                upper_channel = float(prior_highs.max())
                prior_lows = df["low"].iloc[-56:-1]
                lower_channel = float(prior_lows.min())
                close_t = float(bar_t["close"])

                # Check Long Breakout OR Short Breakdown
                trigger_side = None
                channel_level = None
                if close_t > upper_channel:
                    trigger_side = "LONG"
                    channel_level = upper_channel
                elif close_t < lower_channel:
                    trigger_side = "SHORT"
                    channel_level = lower_channel

                if trigger_side is not None:
                    sig_key = f"{symbol}_{iv}_{trigger_side}_{sig_time}"
                    if sig_key in self.processed_signals:
                        continue

                    self.processed_signals.add(sig_key)

                    features = self.feature_extractor.extract_features_at_t(
                        t_idx=t_idx,
                        df=df,
                        btc_df=btc_df if symbol != "BTCUSDT" else None,
                        direction=trigger_side
                    )

                    eval_res = self.engine.evaluate_candidate(
                        timestamp=sig_time,
                        asset=symbol,
                        breakout_id=sig_key,
                        features=features,
                        baseline_signal="BUY" if trigger_side == "LONG" else "SELL",
                        baseline_entry_price=close_t,
                        eventual_realized_r=None,
                        eventual_pnl=None,
                        outcome_timestamp=None
                    )
                    eval_res["timeframe"] = iv
                    eval_res["side"] = trigger_side

                    # Strict Runtime Invariant (Phase 2B):
                    # Ridge_LONG_v1 is frozen and applied ONLY to LONG positions.
                    # SHORT operates strictly in Baseline Only mode (zero AI veto).
                    if trigger_side == "SHORT":
                        eval_res["ai_decision"] = "PASS"
                        eval_res["runtime_policy"] = "SHORT_BASELINE_ONLY_ACTIVE"
                        tf_threshold = None
                        eval_res["tf_threshold"] = tf_threshold
                    else:
                        # Safeguard 1 (Option B): Stricter AI Threshold for 15M (R >= 1.0)
                        tf_threshold = 1.0 if iv == "15m" else self.engine.threshold
                        eval_res["tf_threshold"] = tf_threshold
                        if iv == "15m" and eval_res["ai_predicted_r"] < 1.0:
                            eval_res["ai_decision"] = "VETO"

                    with open(self.jsonl_log, "a") as f:
                        f.write(json.dumps(eval_res) + "\n")

                    atr_series = self.feature_extractor._compute_atr_series(df["high"], df["low"], df["close"], period=14)
                    atr_t = float(atr_series.iloc[-1])

                    # Safeguard 2 (Option B): Risk Halving for 15M (0.5% risk, max order cap $250)
                    max_cap = 250.0 if iv == "15m" else 500.0
                    risk_mult = 0.5 if iv == "15m" else 1.0
                    qty, price_risk_distance, total_cost = self.executor.calculate_position_size(
                        symbol, close_t, atr_t, max_cap=max_cap, risk_mult=risk_mult
                    )

                    sl_price = (close_t - price_risk_distance) if trigger_side == "LONG" else (close_t + price_risk_distance)
                    tp_2r = (close_t + 2.0 * price_risk_distance) if trigger_side == "LONG" else (close_t - 2.0 * price_risk_distance)
                    tp_3r = (close_t + 3.0 * price_risk_distance) if trigger_side == "LONG" else (close_t - 3.0 * price_risk_distance)

                    order_res = None
                    sl_order_id = None
                    actual_qty = qty
                    if eval_res["ai_decision"] == "PASS":
                        stale = self.signal_lag_block_reason(sig_time, iv)
                        if stale:
                            print(f"⏭️ [ENTRY SKIPPED] {symbol} {iv}: {stale}")
                            self.log_incident("ENTRY_SKIPPED_STALE_SIGNAL",
                                              f"{symbol} {iv} {trigger_side}: {stale}",
                                              signal_id=sig_key)
                            continue
                        # ONE_WAY accounts hold one net position per symbol with one closePosition
                        # stop: a second timeframe entry would be refused a stop (-4130) or, in the
                        # opposite direction, net out the existing position. One live trade per symbol.
                        busy = [k for k, t in self.active_trades.items()
                                if t.get("asset") == symbol and t.get("ai_decision") != "VETO"
                                and not t.get("emergency_closed")]
                        if busy:
                            print(f"⏭️ [ENTRY SKIPPED] {symbol} {iv}: symbol already has a live trade ({', '.join(busy)})")
                            self.log_incident("ENTRY_SKIPPED_SYMBOL_BUSY",
                                              f"{symbol} {iv} {trigger_side}: live trade(s) {busy} already open",
                                              signal_id=sig_key)
                            continue
                        block = self.executor.sizing_block_reason()
                        if block:
                            print(f"❌ [ENTRY SKIPPED] {symbol} {iv}: {block}")
                            self.log_incident("ENTRY_SKIPPED_SIZING", f"{symbol} {iv}: {block}", signal_id=sig_key)
                            continue
                        atomic_res = self.executor.atomic_market_entry_with_stop(
                            symbol=symbol,
                            side=trigger_side,
                            quantity=qty,
                            stop_price=sl_price
                        )
                        if not atomic_res.get("success"):
                            print(f"❌ [ORDER REJECTED OR EMERGENCY CLOSED] {atomic_res.get('error')}")
                            self.log_incident("ORDER_OR_STOP_FAILED", str(atomic_res.get("error")), signal_id=sig_key)
                            continue

                        order_res = atomic_res.get("entry_order")
                        sl_order_id = atomic_res.get("sl_order_id")
                        actual_qty = atomic_res.get("executed_qty", qty)

                    self.active_trades[trade_key] = {
                        "breakout_id": sig_key,
                        "asset": symbol,
                        "side": trigger_side,
                        "timeframe": iv,
                        "entry_time": sig_time,
                        "entry_price": close_t,
                        "stop_loss": sl_price,
                        "initial_stop_loss": sl_price,
                        "take_profit_2r": tp_2r,
                        "take_profit_3r": tp_3r,
                        "price_risk_distance": price_risk_distance,
                        "initial_dollar_risk": actual_qty * price_risk_distance,
                        "breakeven_locked": False,
                        "size": actual_qty,
                        "sl_order_id": sl_order_id,
                        "ai_decision": eval_res["ai_decision"],
                        "order_res": order_res
                    }
                    self._save_state()

                    # Notify Dual Paper Portfolio
                    self.paper_portfolio.on_breakout_signal(
                        symbol=symbol,
                        timestamp=sig_time,
                        entry_price=close_t,
                        atr=atr_t,
                        ai_decision=eval_res["ai_decision"],
                        predicted_r=eval_res["ai_predicted_r"],
                        side=trigger_side
                    )

                    detections.append(eval_res)

                    side_icon = "🟢 LONG (BUY)" if trigger_side == "LONG" else "🔴 SHORT (SELL)"
                    status_icon = "🟢 PASS (TRADE)" if eval_res["ai_decision"] == "PASS" else "🔴 VETO (AVOID)"
                    print(f"\n🚨 [{trigger_side} SIGNAL DETECTED] [{iv.upper()}] {sig_time} | {symbol:<8}")
                    print(f"   • Close: ${close_t:.2f} | 55-Channel: ${channel_level:.2f}")
                    # SHORT runs baseline-only (no AI threshold): tf_threshold is None.
                    threshold_txt = "N/A (SHORT baseline)" if tf_threshold is None else f"{tf_threshold:>+7.3f}R"
                    print(f"   • Ridge Predicted R: {eval_res['ai_predicted_r']:>+7.3f}R (Threshold: {threshold_txt})")
                    print(f"   • Decision: {status_icon}")
                    print(f"   • Auto-Execution ({self.executor.mode}): {qty} {symbol} (~${total_cost:.2f})")

                    signal_msg = (
                        f"🚨 <b>[STAGE A SIGNAL DETECTED - {iv.upper()} {side_icon}]</b>\n\n"
                        f"• <b>Asset:</b> #{symbol}\n"
                        f"• <b>Direction:</b> <b>{side_icon}</b>\n"
                        f"• <b>Timeframe:</b> <code>{iv.upper()}</code>\n"
                        f"• <b>Candle Close:</b> <code>{sig_time}</code>\n"
                        f"• <b>Close Price:</b> <code>${close_t:,.2f}</code> (Channel: <code>${channel_level:,.2f}</code>)\n"
                        f"• <b>Stop Loss:</b> <code>${sl_price:,.2f}</code> | <b>TP (+2R):</b> <code>${tp_2r:,.2f}</code>\n"
                        f"• <b>Ridge Predicted R:</b> <code>{eval_res['ai_predicted_r']:>+7.3f}R</code>\n"
                        f"• <b>Threshold:</b> <code>{threshold_txt}</code> (Mode: {'Strict 15M R>=1.0' if iv == '15m' else 'Macro/Intraday'})\n"
                        f"• <b>AI Filter Decision:</b> <b>{status_icon}</b>\n"
                        f"• <b>Execution:</b> <code>{self.executor.mode}</code> (Size: <code>{qty} {symbol}</code> ~ <code>${total_cost:.2f}</code>)\n\n"
                        f"<i>(Bi-Directional Auto-Trading Active)</i>"
                    )
                    self.send_telegram_alert(signal_msg)

        return detections


def run_live_daemon(poll_interval_seconds: int = 60):
    """
    Continuous Live Shadow Runner Daemon.
    Monitors 4h candle closes across BTC, ETH, SOL, BNB continuously.
    """
    # LIVE_RUNNER_LOG_DIR keeps a separate run (e.g. a DRY_RUN soak) from sharing state files.
    log_dir_env = os.environ.get("LIVE_RUNNER_LOG_DIR")
    runner = LiveShadowRunner(log_dir=Path(log_dir_env) if log_dir_env else None)
    print("=" * 95)
    print("  LIVE SHADOW RUNNER DAEMON STARTED: MULTI-TIMEFRAME MODE")
    print(f"  Assets: {', '.join(runner.symbols)} | Timeframes: {', '.join(runner.intervals)}")
    print(f"  Polling Interval: Every {poll_interval_seconds}s for new closed candles")
    print("  Governance: Zero Model Interventions | Frozen Threshold = +0.356025R")
    print("=" * 95)

    last_candle_times: Dict[str, str] = {}
    # Back off reconciliation retries while trading is locked (60s doubling to 30min)
    # so an exchange outage does not trigger a circuit-breaker alert every minute.
    recon_retry_delay = poll_interval_seconds
    next_recon_retry = 0.0
    # Periodic reconciliation while trading is unlocked, so a position that lost its stop or
    # an unknown position on the account is found within minutes instead of at next restart.
    periodic_recon_s = int(os.environ.get("PERIODIC_RECONCILE_SECONDS", "900"))
    next_periodic_recon = time.time() + periodic_recon_s

    while True:
        try:
            # Trading stays locked after a failed reconciliation; keep retrying so a
            # transient exchange/API failure does not require a manual restart.
            if not runner.trading_permitted and time.time() >= next_recon_retry:
                runner.run_startup_reconciliation()
                if runner.trading_permitted:
                    recon_retry_delay = poll_interval_seconds
                else:
                    next_recon_retry = time.time() + recon_retry_delay
                    recon_retry_delay = min(recon_retry_delay * 2, 1800)

            if runner.trading_permitted and periodic_recon_s > 0 and time.time() >= next_periodic_recon:
                next_periodic_recon = time.time() + periodic_recon_s
                runner.run_startup_reconciliation(context="PERIODIC")
                if not runner.trading_permitted:
                    next_recon_retry = time.time() + recon_retry_delay

            runner.update_data()

            # Hold the state lock for the whole iteration and re-read state first, so
            # orders placed/closed from the dashboard are seen and never overwritten.
            with state_lock(runner.state_file):
                runner._load_state()

                # Check exits for any open positions
                exited_trades = runner.check_active_trade_exits()
                if exited_trades:
                    print(f"   🔔 Auto-closed {len(exited_trades)} positions.")

                new_candle_detected = False

                for cache_key, df in runner.candle_cache.items():
                    if df is not None and not df.empty:
                        latest_ts = str(df["timestamp"].iloc[-1])
                        if last_candle_times.get(cache_key) != latest_ts:
                            new_candle_detected = True
                            last_candle_times[cache_key] = latest_ts

                if new_candle_detected:
                    print(f"\n⏰ [{pd.Timestamp.now().strftime('%Y-%m-%d %H:%M:%S')}] New closed candle detected. Scanning multi-timeframe markets...")
                    detections = runner.scan_for_breakouts()
                    if not detections:
                        print("   ℹ️ No new breakouts triggered on this candle. Status: FLAT / WAITING.")

                runner._save_state()

            runner.write_heartbeat()
            time.sleep(poll_interval_seconds)

        except KeyboardInterrupt:
            print("\n🛑 Live Shadow Runner Daemon stopped by user.")
            break
        except Exception as e:
            runner.log_incident(
                incident_type="DAEMON_LOOP_ERROR",
                description=str(e),
                affects_validity=False,
                resolution="Retrying on next iteration"
            )
            runner.write_heartbeat(status="LOOP_ERROR", error=str(e)[:300])
            time.sleep(poll_interval_seconds)


def run_single_iteration():
    """
    Single observation cycle for Cron / GitHub Actions:
    1. Fetches latest closed 4h candles from Binance REST.
    2. Checks & updates exits for active positions.
    3. Scans for new 4h breakouts & scores via frozen Ridge filter.
    4. Persists state and logs to telemetry.
    """
    print("=" * 95)
    print("  STAGE A LIVE SHADOW RUNNER: SINGLE CYCLE (GITHUB ACTIONS / CRON)")
    print(f"  Timestamp: {pd.Timestamp.now(tz='UTC').strftime('%Y-%m-%d %H:%M:%S UTC')}")
    print("  Governance: Zero Interventions | Model & Scaler Frozen | Threshold = +0.356025R")
    print("=" * 95)

    runner = LiveShadowRunner()
    runner.update_data()

    print("\n[1] Closed Candle Scan:")
    for sym in runner.symbols:
        df = runner.candle_cache.get(sym, None)
        if df is not None and not df.empty:
            print(f"  • {sym:<8}: Latest closed candle {df['timestamp'].iloc[-1]} (Close: ${df['close'].iloc[-1]:.2f})")
        else:
            print(f"  • {sym:<8}: ⚠️ Unable to fetch candle")

    print("\n[2] Breakout Detection & Position Tracking:")
    with state_lock(runner.state_file):
        runner._load_state()
        exited = runner.check_active_trade_exits()
        if exited:
            print(f"  🔔 Auto-closed {len(exited)} positions.")
        detections = runner.scan_for_breakouts()
        runner._save_state()
    if not detections:
        print("  ℹ️ No new breakouts triggered on this candle. Status: FLAT / WAITING.")
    else:
        print(f"  🚨 Detected {len(detections)} breakout signals!")

    print("\n[3] Cycle Complete. State & Telemetry persisted cleanly.")
    return detections


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        run_single_iteration()
    elif len(sys.argv) > 1 and sys.argv[1] == "--daemon":
        run_live_daemon(poll_interval_seconds=60)
    else:
        # If no arguments provided, default to --once for safety in CLI/cron
        run_single_iteration()

