import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

import pandas as pd
import numpy as np
from backtest.data.loader import DataLoader
from backtest.engine.backtester import Backtester
from backtest.strategies.donchian_breakout import DonchianShortBreakoutStrategy, DonchianBreakoutStrategy


def run_evaluation():
    print("=" * 95)
    print("  PHASE 2: INDEPENDENT SHORT BACKTEST & COMPARATIVE AUDIT (2022-2026)")
    print("  Baseline: Donchian 55 Lower Breakdown, 20 Upper Exit, 2 ATR Stop Loss")
    print("=" * 95)

    assets = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
    
    print("\n--- EXPERIMENT B: INDEPENDENT SHORT BASELINE (2022-01-01 -> 2026-10-02) ---")
    short_results = {}
    for sym in assets:
        loader = DataLoader(symbol=sym, interval="4h")
        df = loader.load(start_date="2022-01-01", end_date="2026-10-02", fill_missing=True)
        strat = DonchianShortBreakoutStrategy(entry_period=55, exit_period=20, atr_multiplier=2.0)
        bt = Backtester(strategy=strat, initial_capital=1000.0, risk_per_trade_pct=0.01)
        res = bt.run(df, warmup_bars=60)
        m = res["metrics"]
        short_results[sym] = res
        print(f"  {sym:<8} SHORT: Trades={m['total_trades']:>3} | WinRate={m['win_rate']:>5.1f}% | Net PnL=${m['net_pnl']:>+7.2f} ({m['net_pnl_pct']:>+6.1f}%) | PF={m['profit_factor']:>5.2f} | MaxDD={m['max_drawdown_pct']:>5.2f}%")

    print("\n--- EXPERIMENT A: INDEPENDENT LONG BASELINE (2022-01-01 -> 2026-10-02) ---")
    long_results = {}
    for sym in assets:
        loader = DataLoader(symbol=sym, interval="4h")
        df = loader.load(start_date="2022-01-01", end_date="2026-10-02", fill_missing=True)
        strat = DonchianBreakoutStrategy(entry_period=55, exit_period=20, atr_multiplier=2.0)
        bt = Backtester(strategy=strat, initial_capital=1000.0, risk_per_trade_pct=0.01)
        res = bt.run(df, warmup_bars=60)
        m = res["metrics"]
        long_results[sym] = res
        print(f"  {sym:<8} LONG:  Trades={m['total_trades']:>3} | WinRate={m['win_rate']:>5.1f}% | Net PnL=${m['net_pnl']:>+7.2f} ({m['net_pnl_pct']:>+6.1f}%) | PF={m['profit_factor']:>5.2f} | MaxDD={m['max_drawdown_pct']:>5.2f}%")

    print("\n--- TEMPORAL PARTITIONING BREAKDOWN (SHORT ONLY) ---")
    periods = [
        ("Dev (2022-2023)", "2022-01-01", "2023-12-31"),
        ("Val (2024)", "2024-01-01", "2024-12-31"),
        ("OOS (2025-2026)", "2025-01-01", "2026-10-02")
    ]
    for p_name, start_d, end_d in periods:
        print(f"\n  [{p_name}]: {start_d} -> {end_d}")
        for sym in assets:
            loader = DataLoader(symbol=sym, interval="4h")
            df = loader.load(start_date=start_d, end_date=end_d, fill_missing=True)
            strat = DonchianShortBreakoutStrategy(entry_period=55, exit_period=20, atr_multiplier=2.0)
            bt = Backtester(strategy=strat, initial_capital=1000.0, risk_per_trade_pct=0.01)
            res = bt.run(df, warmup_bars=60)
            m = res["metrics"]
            print(f"    {sym:<8}: Trades={m['total_trades']:>2} | WinRate={m['win_rate']:>5.1f}% | Net PnL=${m['net_pnl']:>+7.2f} ({m['net_pnl_pct']:>+5.1f}%) | PF={m['profit_factor']:>5.2f} | MaxDD={m['max_drawdown_pct']:>5.2f}%")


if __name__ == "__main__":
    run_evaluation()
