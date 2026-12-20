"""
Process watchdog for the long-running stages.

Checks each watched stage every run (launchd runs it every 5 minutes):
  * the process is alive (pgrep -f <pattern>), and
  * its heartbeat file was written recently.
Sends a Telegram alert when a stage goes DOWN, a reminder every REMIND_HOURS
while it stays down, and a RECOVERED message when it comes back. Read-only:
it never starts, stops or restarts anything.

  * For BOOT_GRACE_S after the machine boots, stages are not judged: heartbeats written
    before the reboot look stale until launchd has restarted everything.
  * A heartbeat that reports ``consecutive_cycle_errors`` >= its watch's
    ``max_cycle_errors`` is DEGRADED (alive but failing, e.g. network down).
  * An alert that could not be sent (e.g. no network yet) is retried on the next run.

Usage:
  python deploy_stage_a/process_watchdog.py            # check once, alert on change
  python deploy_stage_a/process_watchdog.py --status   # print status, no alerts
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO / "deploy_stage_a"
sys.path.insert(0, str(DEPLOY_DIR))
from state_io import atomic_write_json  # noqa: E402

DEFAULT_STATE_FILE = DEPLOY_DIR / "logs" / "watchdog_state.json"
REMIND_HOURS = 6
BOOT_GRACE_S = 10 * 60

# Stage A (mac_daemon) is not listed: it is intentionally stopped until it gets its own
# testnet account. Add it here when it is restarted.
WATCHES: List[Dict[str, Any]] = [
    {
        "name": "Stage 1 shadow observer",
        "pattern": "deploy_stage_a.stage1_shadow_observer",
        "heartbeat": DEPLOY_DIR / "logs" / "stage1_observer_heartbeat.json",
        "max_age_s": 15 * 60,
    },
    {
        "name": "Stage 1b LONG+AI shadow",
        "pattern": "deploy_stage_a.stage1b_long_ai_observer",
        "heartbeat": DEPLOY_DIR / "logs" / "stage1b" / "stage1b_heartbeat.json",
        "max_age_s": 15 * 60,
    },
    {
        "name": "Stage 2 testnet soak",
        "pattern": "stage2_dev.stage2_autonomous_e2e",
        "heartbeat": REPO / "stage2_dev" / "logs" / "stage2_3b_heartbeat.json",
        "max_age_s": 15 * 60,
        "max_cycle_errors": 10,  # ~10 min of failed 60s cycles
    },
    {
        "name": "Main bot DRY_RUN soak",
        "pattern": "live_shadow_runner.py --daemon",
        "heartbeat": DEPLOY_DIR / "logs" / "dryrun_soak" / "live_runner_heartbeat.json",
        "max_age_s": 15 * 60,
    },
]


def process_alive(pattern: str) -> bool:
    res = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    own = str(os.getpid())
    return any(pid.strip() and pid.strip() != own for pid in res.stdout.splitlines())


def system_boot_time() -> Optional[float]:
    """Unix time of the last boot (macOS ``sysctl kern.boottime``), or None if unknown."""
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True).stdout
        return float(out.split("sec =")[1].split(",")[0])
    except Exception:
        return None


def check_watch(w: Dict[str, Any], now: float,
                alive_fn: Callable[[str], bool] = process_alive) -> Dict[str, Any]:
    alive = alive_fn(w["pattern"])
    hb: Path = Path(w["heartbeat"])
    age = now - hb.stat().st_mtime if hb.exists() else None
    problems = []
    if not alive:
        problems.append("process not running")
    if age is None:
        problems.append("no heartbeat file")
    elif age > w["max_age_s"]:
        problems.append(f"heartbeat stale ({age / 60:.0f} min old)")
    elif w.get("max_cycle_errors"):
        try:
            hb_data = json.loads(hb.read_text())
        except Exception:
            hb_data = {}
        errs = int(hb_data.get("consecutive_cycle_errors") or 0)
        if errs >= w["max_cycle_errors"]:
            problems.append(f"DEGRADED: {errs} consecutive cycle errors "
                            f"({str(hb_data.get('last_cycle_error', ''))[:120]})")
    return {"ok": not problems, "problems": problems, "heartbeat_age_s": age}


def load_env_file(path: Path = REPO / ".env") -> Dict[str, str]:
    env: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def send_telegram(msg: str) -> bool:
    env = {**load_env_file(), **{k: v for k, v in os.environ.items() if k.startswith("TELEGRAM_")}}
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("(telegram not configured)")
        return None  # nothing to retry
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg, "parse_mode": "HTML"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10):
            return True
    except Exception as e:
        print(f"telegram send failed: {type(e).__name__}")
        return False


def run(state_file: Path = DEFAULT_STATE_FILE, watches: Optional[List[Dict[str, Any]]] = None,
        alert_fn: Callable[[str], Any] = send_telegram, now: Optional[float] = None,
        alive_fn: Callable[[str], bool] = process_alive, notify: bool = True,
        boot_time_fn: Callable[[], Optional[float]] = system_boot_time) -> Dict[str, Any]:
    watches = WATCHES if watches is None else watches
    now = time.time() if now is None else now
    boot = boot_time_fn()
    in_boot_grace = boot is not None and 0 <= now - boot < BOOT_GRACE_S
    try:
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
    except Exception:
        state = {}

    for w in watches:
        prev = state.get(w["name"], {"ok": True})
        if in_boot_grace:
            print(f"{w['name']}: (boot grace, {int(now - boot)}s since boot - not judged)")
            continue
        res = check_watch(w, now, alive_fn)
        entry = {"ok": res["ok"], "problems": res["problems"], "checked_at": now,
                 "down_since": prev.get("down_since"), "last_alert": prev.get("last_alert")}
        msg = None
        unsent = prev.get("unsent_alert")
        if not res["ok"]:
            if prev.get("ok", True):
                entry["down_since"] = now
                msg = f"🚨 <b>[WATCHDOG] {w['name']} DOWN</b>\n• " + "\n• ".join(res["problems"])
            elif now - (prev.get("last_alert") or 0) >= REMIND_HOURS * 3600:
                hours = (now - (prev.get("down_since") or now)) / 3600
                msg = (f"⏰ <b>[WATCHDOG] {w['name']} still DOWN</b> ({hours:.1f}h)\n• "
                       + "\n• ".join(res["problems"]))
        elif not prev.get("ok", True):
            hours = (now - (prev.get("down_since") or now)) / 3600
            msg = f"✅ <b>[WATCHDOG] {w['name']} RECOVERED</b> after {hours:.1f}h"
            entry["down_since"] = None

        if notify:
            if msg is None and unsent:
                msg = unsent  # retry an alert that could not be delivered last time
            if msg:
                if alert_fn(msg) is False:
                    entry["unsent_alert"] = msg
                else:
                    entry["last_alert"] = now
        state[w["name"]] = entry
        status = "OK" if res["ok"] else "DOWN: " + "; ".join(res["problems"])
        print(f"{w['name']}: {status}")

    if notify:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(state_file, state)
    return state


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Read-only watchdog for Stage 1 / Stage 2 processes")
    p.add_argument("--status", action="store_true", help="print status only, no alerts or state writes")
    p.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    args = p.parse_args(argv)
    state = run(state_file=args.state_file, notify=not args.status)
    return 0 if all(v.get("ok") for v in state.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
