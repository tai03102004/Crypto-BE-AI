"""
Drawdown kill switch for Stage A live execution.

Blocks NEW entries when account equity (wallet + unrealized PnL, read from the
exchange) falls too far, either:
  * from its all-time peak        (MAX_DRAWDOWN_PCT,   default 15%), or
  * from the start of the UTC day (MAX_DAILY_LOSS_PCT, default 5%).

Design rules:
  * Latching: once tripped it stays tripped across restarts until a human runs
    `python -m deploy_stage_a.kill_switch --reset`. It never re-arms by itself.
  * It never places, cancels or closes orders. Open positions keep their native
    exchange stops; exits keep running normally.
  * Fail-closed per cycle: if equity cannot be read, entries are blocked for that
    cycle (without latching).

Usage:
  python -m deploy_stage_a.kill_switch --status
  python -m deploy_stage_a.kill_switch --reset
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

try:  # same module object the runner uses (deploy_stage_a/ on sys.path)
    from state_io import atomic_write_json, state_lock
except ImportError:  # `python -m deploy_stage_a.kill_switch` from the repo root
    from deploy_stage_a.state_io import atomic_write_json, state_lock

DEFAULT_STATE_FILE = Path(__file__).parent / "logs" / "kill_switch_state.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DrawdownKillSwitch:
    def __init__(
        self,
        state_file: Optional[Path] = None,
        max_drawdown_pct: Optional[float] = None,
        max_daily_loss_pct: Optional[float] = None,
        alert_fn: Optional[Callable[[str], Any]] = None,
        now_fn: Callable[[], datetime] = _utc_now,
    ):
        self.state_file = Path(state_file or DEFAULT_STATE_FILE)
        self.max_drawdown_pct = float(
            max_drawdown_pct if max_drawdown_pct is not None
            else os.environ.get("MAX_DRAWDOWN_PCT", "0.15")
        )
        self.max_daily_loss_pct = float(
            max_daily_loss_pct if max_daily_loss_pct is not None
            else os.environ.get("MAX_DAILY_LOSS_PCT", "0.05")
        )
        if not (0 < self.max_drawdown_pct < 1) or not (0 < self.max_daily_loss_pct < 1):
            raise ValueError("MAX_DRAWDOWN_PCT and MAX_DAILY_LOSS_PCT must be between 0 and 1")
        self.alert_fn = alert_fn
        self.now_fn = now_fn

    # ------------------------------------------------------------------ state
    def _read(self) -> Dict[str, Any]:
        if not self.state_file.exists():
            return {}
        try:
            with open(self.state_file, "r") as f:
                return json.load(f)
        except Exception:
            # Corrupt state must not silently re-arm trading.
            return {"tripped": True, "reason": "STATE_FILE_UNREADABLE",
                    "tripped_at": self.now_fn().isoformat()}

    def status(self) -> Dict[str, Any]:
        return self._read()

    def is_tripped(self) -> bool:
        return bool(self._read().get("tripped"))

    # ------------------------------------------------------------------ logic
    def check(self, equity: float) -> Tuple[bool, str]:
        """Update peak/daily anchors with `equity`. Returns (entries_allowed, reason)."""
        if equity is None or equity <= 0:
            return False, "EQUITY_UNAVAILABLE"

        with state_lock(self.state_file):
            state = self._read()
            if state.get("tripped"):
                return False, f"KILL_SWITCH_TRIPPED:{state.get('reason', 'UNKNOWN')}"

            now = self.now_fn()
            today = now.strftime("%Y-%m-%d")
            peak = max(float(state.get("peak_equity", 0.0)), equity)
            if state.get("day") != today:
                state["day"] = today
                state["day_start_equity"] = equity
            day_start = float(state["day_start_equity"])

            drawdown = (peak - equity) / peak if peak > 0 else 0.0
            daily_loss = (day_start - equity) / day_start if day_start > 0 else 0.0

            state.update({
                "peak_equity": peak,
                "last_equity": equity,
                "last_drawdown_pct": round(drawdown, 6),
                "last_daily_loss_pct": round(daily_loss, 6),
                "last_check": now.isoformat(),
                "max_drawdown_pct": self.max_drawdown_pct,
                "max_daily_loss_pct": self.max_daily_loss_pct,
            })

            reason = None
            if drawdown >= self.max_drawdown_pct:
                reason = f"MAX_DRAWDOWN {drawdown:.2%} >= {self.max_drawdown_pct:.2%}"
            elif daily_loss >= self.max_daily_loss_pct:
                reason = f"DAILY_LOSS {daily_loss:.2%} >= {self.max_daily_loss_pct:.2%}"

            if reason:
                state.update({"tripped": True, "reason": reason, "tripped_at": now.isoformat()})
            atomic_write_json(self.state_file, state)

        if reason:
            self._alert(
                "🛑 <b>[KILL SWITCH TRIPPED]</b>\n\n"
                f"• <b>Reason:</b> <code>{reason}</code>\n"
                f"• <b>Equity:</b> <code>${equity:,.2f}</code> (peak ${peak:,.2f}, day start ${day_start:,.2f})\n"
                "• New entries are blocked. Open positions keep their exchange stops.\n"
                "• Reset manually: <code>python -m deploy_stage_a.kill_switch --reset</code>"
            )
            return False, f"KILL_SWITCH_TRIPPED:{reason}"
        return True, "OK"

    def reset(self, equity: Optional[float] = None) -> Dict[str, Any]:
        """Human-only re-arm. Peak/day anchors restart from `equity` (or next check)."""
        with state_lock(self.state_file):
            state: Dict[str, Any] = {
                "tripped": False,
                "reset_at": self.now_fn().isoformat(),
                "previous": self._read(),
            }
            if equity is not None and equity > 0:
                state.update({
                    "peak_equity": equity,
                    "day": self.now_fn().strftime("%Y-%m-%d"),
                    "day_start_equity": equity,
                })
            atomic_write_json(self.state_file, state)
        return state

    def _alert(self, msg: str) -> None:
        if self.alert_fn:
            try:
                self.alert_fn(msg)
            except Exception:
                pass


def entries_allowed(kill_switch: DrawdownKillSwitch, executor) -> Tuple[bool, str]:
    """Reads equity from the exchange and evaluates the kill switch. Fail-closed."""
    try:
        equity = executor.get_account_equity()
    except Exception as e:
        return False, f"EQUITY_UNAVAILABLE:{e}"
    return kill_switch.check(equity)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Stage A drawdown kill switch")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--reset", action="store_true")
    p.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    args = p.parse_args(argv)

    ks = DrawdownKillSwitch(state_file=args.state_file)
    if args.status:
        print(json.dumps(ks.status() or {"tripped": False, "note": "no state yet"}, indent=2))
        return 0
    state = ks.reset()
    print("Kill switch re-armed. Peak/day anchors restart at the next equity check.")
    print(json.dumps(state, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
