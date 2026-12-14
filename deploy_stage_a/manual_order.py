#!/usr/bin/env python3
"""
Manual Order Execution & Emergency Position Closer for Crypto-BE-AI.
Safely interacts with Binance (Testnet or Live) via BinanceExecutor,
updates live_runner_state.json, records trade outcome in telemetry,
and synchronizes DualPaperPortfolio state.
"""

import sys
import os
import time
import json
import argparse
from pathlib import Path

# Add deploy_stage_a to path
ROOT_DIR = Path(__file__).resolve().parent.parent
DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

from binance_executor import BinanceExecutor, credentials_from_env
from paper_portfolio import DualPaperPortfolio
from state_io import atomic_write_json, state_lock
from kill_switch import DrawdownKillSwitch, entries_allowed

RUNNER_STATE_FILE = DEPLOY_DIR / "logs" / "live_runner_state.json"
SL_PCT_BY_TIMEFRAME = {"4h": 0.04, "1h": 0.02, "15m": 0.01}


def _with_state_lock(fn):
    """Serialise manual orders with the daemon / reconciliation on live_runner_state.json."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with state_lock(RUNNER_STATE_FILE):
            return fn(*args, **kwargs)
    return wrapper


def load_env():
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        with open(env_file, "r") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k and (k not in os.environ or (v and not os.environ[k])):
                        os.environ[k] = v


def get_current_price(symbol: str) -> float:
    import urllib.request
    try:
        url = f"https://api.binance.com/api/v3/ticker/price?symbol={symbol}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            return float(data["price"])
    except Exception as e:
        print(f"⚠️ Warning: Could not fetch real-time price: {e}")
        return 0.0


def send_telegram(msg: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat_id:
        try:
            import requests
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                timeout=5
            )
        except Exception:
            pass



@_with_state_lock
def execute_sell(symbol: str, qty: float = None, reason: str = "MANUAL_CLOSE"):
    load_env()
    mode = os.environ.get("BINANCE_MODE", "DRY_RUN")
    api_key, api_secret = credentials_from_env(mode, os.environ.get("BINANCE_MARKET_TYPE", "FUTURES"))

    executor = BinanceExecutor(
        api_key=api_key, api_secret=api_secret, mode=mode,
        market_type=os.environ.get("BINANCE_MARKET_TYPE", "FUTURES"),
        max_order_usdt=float(os.environ.get("MAX_ORDER_USDT", "500.0")),
    )
    logs_dir = DEPLOY_DIR / "logs"
    runner_state_file = logs_dir / "live_runner_state.json"
    telemetry_file = logs_dir / "live_shadow_telemetry.jsonl"
    paper_state_file = logs_dir / "paper_portfolio_state.json"

    # Load active runner state
    active_trade = {}
    found_key = None
    runner_state = {"processed_signals": [], "active_trades": {}}
    if runner_state_file.exists():
        try:
            with open(runner_state_file, "r") as f:
                runner_state = json.load(f)
                trades = runner_state.get("active_trades", {})
                if symbol in trades:
                    found_key = symbol
                    active_trade = trades[symbol]
                else:
                    for k, v in trades.items():
                        if k == symbol or v.get("asset") == symbol:
                            found_key = k
                            active_trade = v
                            break
        except Exception as e:
            print(f"⚠️ Error reading runner state: {e}")

    # Determine quantity
    if qty is None or qty <= 0:
        if active_trade and "size" in active_trade:
            qty = float(active_trade["size"])
        else:
            print(f"❌ No active trade recorded for {symbol}, and no --qty specified.")
            return False

    is_short = (active_trade.get("side") == "SHORT")
    if is_short:
        print(f"🚀 Initiating COVER SHORT (BUY CLOSE) for {qty} {symbol} (Mode: {mode})...")
        res = executor.close_market_short(symbol, qty)
    else:
        print(f"🚀 Initiating MARKET SELL for {qty} {symbol} (Mode: {mode})...")
        res = executor.place_market_sell(symbol, qty)

    if res.get("status") not in ["FILLED", "SUCCESS"] and not res.get("is_dry_run"):
        print(f"❌ Order failed or rejected: {res}")
        return False

    # Extract fill price
    fills = res.get("fills", [])
    if fills:
        fill_price = float(fills[0].get("price", 0.0))
    else:
        fill_price = get_current_price(symbol)

    order_id = res.get("orderId", "MANUAL_CLOSE")

    # Cancel the now-orphaned protective stop so it cannot fire on a future position.
    old_sl_id = active_trade.get("sl_order_id")
    if old_sl_id:
        executor.cancel_order(symbol, old_sl_id)

    action_label = "Covered Short" if is_short else "Sold"
    print(f"✅ [ORDER FILLED] {action_label} {qty} {symbol} at ${fill_price:.2f} | Order ID: {order_id}")

    # Calculate trade metrics
    entry_price = float(active_trade.get("entry_price", fill_price))
    initial_risk = float(active_trade.get("initial_dollar_risk", (entry_price * 0.02 * qty)))
    pnl = (entry_price - fill_price) * qty if is_short else (fill_price - entry_price) * qty
    realized_r = pnl / initial_risk if initial_risk > 0 else 0.0
    tf = active_trade.get("timeframe", "1h")

    print(f"📊 Trade Summary: Entry: ${entry_price:.2f} -> Exit: ${fill_price:.2f}")
    print(f"💰 Realized PnL: {'+' if pnl >= 0 else ''}${pnl:.2f} ({'+' if realized_r >= 0 else ''}{realized_r:.2f}R)")

    exit_time = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    # 1. Update live_runner_state.json
    if found_key and found_key in runner_state.get("active_trades", {}):
        del runner_state["active_trades"][found_key]
        atomic_write_json(runner_state_file, runner_state)
        print(f"💾 Removed {found_key} from active trades in runner state.")

    # 2. Record trade outcome in live_shadow_telemetry.jsonl
    outcome_record = {
        "event_type": "TRADE_OUTCOME",
        "breakout_id": active_trade.get("breakout_id", f"MANUAL_{symbol}_{int(time.time())}"),
        "asset": symbol,
        "entry_time": active_trade.get("entry_time", exit_time),
        "outcome_timestamp": exit_time,
        "entry_price": entry_price,
        "exit_price": fill_price,
        "exit_reason": reason,
        "size": qty,
        "ai_decision": active_trade.get("ai_decision", "PASS"),
        "eventual_realized_r": realized_r,
        "baseline_counterfactual_pnl": pnl,
        "shadow_realized_pnl": pnl,
        "sell_order_id": order_id
    }
    with open(telemetry_file, "a") as f:
        f.write(json.dumps(outcome_record) + "\n")
    print(f"📝 Appended TRADE_OUTCOME to {telemetry_file.name}")

    # 3. Synchronize DualPaperPortfolio
    portfolio = DualPaperPortfolio(state_file=paper_state_file)
    portfolio.on_position_exit(symbol, exit_time, fill_price, reason)
    # Also ensure AI portfolio trade history includes this
    ai_hist = portfolio.ai_filtered.get("trade_history", [])
    ai_hist.append({
        "symbol": symbol,
        "entry_time": active_trade.get("entry_time", exit_time),
        "exit_time": exit_time,
        "entry_price": entry_price,
        "exit_price": fill_price,
        "size": qty,
        "exit_reason": reason,
        "pnl_usd": pnl,
        "realized_r": realized_r
    })
    portfolio.ai_filtered["realized_pnl"] += pnl
    portfolio.ai_filtered["equity"] += pnl
    portfolio.ai_filtered["cash"] += (qty * fill_price)
    portfolio.ai_filtered["total_trades"] += 1
    if pnl >= 0:
        portfolio.ai_filtered["winning_trades"] += 1
    else:
        portfolio.ai_filtered["losing_trades"] += 1
    portfolio.save_state()
    print("📈 DualPaperPortfolio state successfully synchronized.")

    # Send Telegram notification
    tele_msg = (
        f"🔔 <b>[BINANCE ORDER] MARKET SELL EXECUTED</b>\n\n"
        f"• <b>Asset:</b> #{symbol}\n"
        f"• <b>Quantity:</b> <code>{qty}</code>\n"
        f"• <b>Exit Price:</b> <code>${fill_price:,.2f}</code>\n"
        f"• <b>Realized PnL:</b> <code>{'+' if pnl >= 0 else ''}${pnl:.2f} ({'+' if realized_r >= 0 else ''}{realized_r:.2f}R)</code>\n"
        f"• <b>Reason:</b> <code>{reason}</code>\n"
        f"• <b>Order ID:</b> <code>{order_id}</code>\n"
    )
    send_telegram(tele_msg)

    return True


def _execute_entry(symbol: str, qty: float, timeframe: str, side: str) -> bool:
    """
    Manual LONG/SHORT entry through the same atomic path as the automated runner:
    market entry + native STOP_MARKET + verification, with emergency market close if
    the stop cannot be confirmed on the exchange. Never leaves a naked position.
    """
    side = side.upper()
    is_short = side == "SHORT"
    load_env()
    mode = os.environ.get("BINANCE_MODE", "DRY_RUN")
    api_key, api_secret = credentials_from_env(mode, os.environ.get("BINANCE_MARKET_TYPE", "FUTURES"))

    timeframe = timeframe.lower()
    if timeframe not in SL_PCT_BY_TIMEFRAME:
        print(f"❌ Unsupported timeframe {timeframe}; use one of {list(SL_PCT_BY_TIMEFRAME)}")
        return False

    executor = BinanceExecutor(
        api_key=api_key, api_secret=api_secret, mode=mode,
        market_type=os.environ.get("BINANCE_MARKET_TYPE", "FUTURES"),
        max_order_usdt=float(os.environ.get("MAX_ORDER_USDT", "500.0")),
    )
    logs_dir = DEPLOY_DIR / "logs"
    runner_state_file = RUNNER_STATE_FILE
    paper_state_file = logs_dir / "paper_portfolio_state.json"

    # Manual entries obey the same drawdown kill switch as the automated runner.
    ks = DrawdownKillSwitch(state_file=runner_state_file.parent / "kill_switch_state.json", alert_fn=send_telegram)
    allowed, ks_reason = entries_allowed(ks, executor)
    if not allowed:
        print(f"❌ Entry blocked: {ks_reason}")
        return False

    # ONE_WAY: one net position per symbol. A second entry would be refused its stop or,
    # in the opposite direction, silently net out the existing position.
    held = executor._position_amount(symbol)
    if held is None:
        print(f"❌ Entry blocked: cannot read the current {symbol} position on the exchange")
        return False
    if abs(held) > 0:
        print(f"❌ Entry blocked: {symbol} already has an open position ({held}); close it first")
        return False

    price = get_current_price(symbol)
    if price <= 0:
        print(f"❌ Failed to fetch current price for {symbol}")
        return False

    if qty is None or qty <= 0:
        # Default ~ $100 notional
        qty = executor.format_quantity(symbol, 100.0 / price)

    # Respect the executor's hard notional cap for manual orders too.
    if qty * price > executor.max_order_usdt:
        print(f"❌ Order notional ${qty * price:,.2f} exceeds MAX_ORDER_USDT ${executor.max_order_usdt:,.2f}")
        return False

    sl_pct = SL_PCT_BY_TIMEFRAME[timeframe]
    planned_stop = price * (1.0 + sl_pct) if is_short else price * (1.0 - sl_pct)
    planned_stop = executor.format_price(symbol, planned_stop)

    label = "SHORT" if is_short else "BUY"
    print(f"🚀 Initiating MARKET {label} + native stop for {qty} {symbol} [{timeframe.upper()}] "
          f"at ~${price:.2f}, stop ${planned_stop:.2f} (Mode: {mode})...")
    res = executor.atomic_market_entry_with_stop(symbol, side, qty, planned_stop)

    if not res.get("success"):
        print(f"❌ {label} failed: {res.get('error')}")
        if res.get("emergency_closed"):
            send_telegram(
                f"🚨 <b>[MANUAL {label} ABORTED]</b> #{symbol}: stop-loss could not be verified, "
                f"position was emergency-closed at market."
            )
        return False

    entry_res = res.get("entry_order", {})
    qty = float(res.get("executed_qty", qty))
    fills = entry_res.get("fills", [])
    avg_price = float(entry_res.get("avgPrice", 0) or 0)
    fill_price = float(fills[0].get("price", price)) if fills else (avg_price if avg_price > 0 else price)
    order_id = entry_res.get("orderId", f"MANUAL_{label}")
    entry_time = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    stop_loss = float(planned_stop)
    dollar_risk = abs(fill_price - stop_loss) * qty
    sign = 1.0 if is_short else -1.0  # TP direction: below entry for SHORT, above for LONG
    tp_2r = round(fill_price - sign * 2.0 * abs(fill_price - stop_loss), 2)
    tp_3r = round(fill_price - sign * 3.0 * abs(fill_price - stop_loss), 2)

    trade_key = f"{symbol}_{timeframe}"
    trade_info = {
        "breakout_id": f"MANUAL_{'SHORT_' if is_short else ''}{symbol}_{timeframe}_{int(time.time())}",
        "asset": symbol,
        "side": side,
        "timeframe": timeframe,
        "entry_time": entry_time,
        "entry_price": fill_price,
        "stop_loss": stop_loss,
        "initial_stop_loss": stop_loss,
        "take_profit_2r": tp_2r,
        "take_profit_3r": tp_3r,
        "initial_dollar_risk": dollar_risk,
        "breakeven_locked": False,
        "size": qty,
        "sl_order_id": res.get("sl_order_id"),
        "ai_decision": "PASS",
        "order_res": entry_res
    }

    runner_state = {"processed_signals": [], "active_trades": {}}
    if runner_state_file.exists():
        try:
            with open(runner_state_file, "r") as f:
                runner_state = json.load(f)
        except Exception as e:
            # Do not overwrite a state file we could not read: the position is open and
            # protected on the exchange; reconciliation will adopt it on next startup.
            print(f"⚠️ Could not read runner state ({e}); position left for reconciliation to adopt.")
            return True

    runner_state.setdefault("active_trades", {})[trade_key] = trade_info
    atomic_write_json(runner_state_file, runner_state)

    portfolio = DualPaperPortfolio(state_file=paper_state_file)
    signal_kwargs = dict(
        symbol=symbol,
        timestamp=entry_time,
        entry_price=fill_price,
        atr=(fill_price * 0.02),
        ai_decision="PASS",
        predicted_r=0.50,
    )
    if is_short:
        signal_kwargs["side"] = "SHORT"
    portfolio.on_breakout_signal(**signal_kwargs)
    portfolio.save_state()

    print(f"✅ [SUCCESS] {label} {qty} {symbol} at ${fill_price:.2f} | Stop ${stop_loss:.2f} "
          f"(OrderID {res.get('sl_order_id')}) | Entry Order ID: {order_id}")

    icon = "🔴" if is_short else "🛒"
    tele_msg = (
        f"{icon} <b>[BINANCE ORDER] MARKET {label} EXECUTED</b>\n\n"
        f"• <b>Asset:</b> #{symbol}{' [SHORT]' if is_short else ''}\n"
        f"• <b>Timeframe:</b> <code>{timeframe.upper()}</code>\n"
        f"• <b>Quantity:</b> <code>{qty}</code>\n"
        f"• <b>Entry Price:</b> <code>${fill_price:,.2f}</code>\n"
        f"• <b>Native Stop Loss:</b> <code>${stop_loss:,.2f}</code>\n"
        f"• <b>Take Profit (2R):</b> <code>${tp_2r:,.2f}</code>\n"
        f"• <b>Order ID:</b> <code>{order_id}</code>\n"
    )
    send_telegram(tele_msg)
    return True


@_with_state_lock
def execute_buy(symbol: str, qty: float = None, timeframe: str = "1h"):
    return _execute_entry(symbol, qty, timeframe, "LONG")


@_with_state_lock
def execute_short(symbol: str, qty: float = None, timeframe: str = "1h"):
    return _execute_entry(symbol, qty, timeframe, "SHORT")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manual Order Executor for Crypto-BE-AI")
    parser.add_argument("action", choices=["buy", "sell", "short"], help="Action: buy, sell, or short")
    parser.add_argument("symbol", type=str, help="Trading pair, e.g., ETHUSDT")
    parser.add_argument("--qty", type=float, default=None, help="Quantity to trade")
    parser.add_argument("--timeframe", type=str, default="1h", help="Timeframe (15m, 1h, 4h)")
    parser.add_argument("--reason", type=str, default="MANUAL_CLOSE", help="Exit reason")

    args = parser.parse_args()
    sym = args.symbol.upper()

    if args.action == "sell":
        execute_sell(sym, args.qty, args.reason)
    elif args.action == "buy":
        execute_buy(sym, args.qty, timeframe=args.timeframe)
    elif args.action == "short":
        execute_short(sym, args.qty, timeframe=args.timeframe)
