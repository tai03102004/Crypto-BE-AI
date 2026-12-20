#!/usr/bin/env python3
"""
One-screen, read-only status of every bot process (no exchange calls, no secrets).

    .venv/bin/python scripts/bot_status.py

Shows launchd agents, watchdog health, and the latest heartbeat / open trades of
Stage 1, Stage 2 and the main-bot DRY_RUN soak, plus incidents from the last 24h.
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOGS = REPO / "deploy_stage_a" / "logs"
AGENTS = ["com.cryptobeai.stage1observer", "com.cryptobeai.stage2",
          "com.cryptobeai.dryrunsoak", "com.cryptobeai.watchdog", "com.cryptobeai.stage1b"]


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def age(path: Path) -> str:
    if not path.exists():
        return "missing"
    secs = datetime.now().timestamp() - path.stat().st_mtime
    return f"{int(secs // 60)}m{int(secs % 60):02d}s ago"


def section(title: str):
    print(f"\n=== {title} ===")


def launchd():
    section("launchd agents (auto-start after reboot / crash)")
    for a in AGENTS:
        res = subprocess.run(["launchctl", "list", a], capture_output=True, text=True)
        if res.returncode:
            print(f"  {a:<32} NOT LOADED")
            continue
        pid = next((l.split("=")[1].strip(" ;") for l in res.stdout.splitlines() if '"PID"' in l), "-")
        last = next((l.split("=")[1].strip(" ;") for l in res.stdout.splitlines() if "LastExitStatus" in l), "?")
        print(f"  {a:<32} loaded  pid={pid:<7} last_exit={last}")


def watchdog():
    section("Watchdog")
    res = subprocess.run([sys.executable, str(REPO / "deploy_stage_a" / "process_watchdog.py"), "--status"],
                         capture_output=True, text=True, cwd=REPO)
    for line in (res.stdout or res.stderr).strip().splitlines():
        print(f"  {line}")


def stage1():
    section("Stage 1 shadow observer")
    hb_path = LOGS / "stage1_observer_heartbeat.json"
    hb = read_json(hb_path) or {}
    print(f"  heartbeat {age(hb_path)} | cycles={hb.get('cycles_completed')} | status={hb.get('observer_status')} "
          f"| shadow positions={hb.get('active_shadow_positions')} | paper wallet=${hb.get('wallet_balance_usd')}")
    print("  90-day window ends ~2027-02-19 20:51 JST")


def stage1b():
    section("Stage 1b LONG + AI shadow (4h)")
    d = LOGS / "stage1b"
    hb_path = d / "stage1b_heartbeat.json"
    hb = read_json(hb_path) or {}
    print(f"  heartbeat {age(hb_path)} | status={hb.get('status')} | data={hb.get('data_status')} "
          f"| T0={hb.get('t0_candle')} | last={hb.get('last_processed')}")
    tel = d / "stage1b_telemetry.jsonl"
    counts = {"PASS": 0, "VETO": 0}
    outcomes = 0
    if tel.exists():
        for line in tel.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("record_type") == "SIGNAL":
                counts[r.get("ai_decision")] = counts.get(r.get("ai_decision"), 0) + 1
            elif r.get("record_type") == "OUTCOME":
                outcomes += 1
    print(f"  signals: PASS={counts['PASS']} VETO={counts['VETO']} | closed outcomes={outcomes} "
          f"| baseline tracks open={hb.get('open_baseline_positions')}")


def stage2():
    section("Stage 2 testnet soak")
    logs = REPO / "stage2_dev" / "logs"
    hb_path = logs / "stage2_3b_heartbeat.json"
    hb = read_json(hb_path) or {}
    print(f"  heartbeat {age(hb_path)} | {hb.get('reconcile_status')} | trading={hb.get('trading_permitted')} "
          f"| positions={hb.get('exchange_positions_count')} stops={hb.get('active_stops_count')} "
          f"| wallet={hb.get('wallet_balance')} | ledger diff=${hb.get('ledger_diff_usd')}")
    if hb.get("blocked_reason"):
        print(f"  BLOCKED: {hb['blocked_reason']}")
    if hb.get("consecutive_cycle_errors"):
        print(f"  DEGRADED: {hb['consecutive_cycle_errors']} cycle error(s) in a row; last: {hb.get('last_cycle_error')}")
    state = read_json(logs / "stage2_3b_state.json") or {}
    trades = state.get("active_trades", {})
    for key, t in trades.items():
        print(f"  open: {t.get('side')} {t.get('asset')} size={t.get('size')} entry={t.get('entry_price')} "
              f"stop={t.get('stop_loss')} risk=${round(t.get('initial_dollar_risk') or 0, 2)}")
    print(f"  signals processed so far: {len(state.get('processed_signals', []))}")


def soak():
    section("Main bot DRY_RUN soak (mock orders)")
    d = LOGS / "dryrun_soak"
    hb_path = d / "live_runner_heartbeat.json"
    hb = read_json(hb_path) or {}
    print(f"  heartbeat {age(hb_path)} | mode={hb.get('mode')} | status={hb.get('status')} "
          f"| trading={hb.get('trading_permitted')} | active={hb.get('active_trades')} live={hb.get('live_trades')} "
          f"| kill switch tripped={hb.get('kill_switch_tripped')}")
    state = read_json(d / "live_runner_state.json") or {}
    for key, t in state.get("active_trades", {}).items():
        print(f"  open: {key} {t.get('side')} {t.get('ai_decision')} entry={t.get('entry_price')} stop={t.get('stop_loss')}")


def incidents():
    section("Incidents in the last 24h")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    for path in (LOGS / "infrastructure_incidents.jsonl", LOGS / "dryrun_soak" / "infrastructure_incidents.jsonl"):
        if not path.exists():
            continue
        counts = {}
        for line in path.read_text().splitlines():
            try:
                rec = json.loads(line)
                ts = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00"))
            except Exception:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
                counts[rec.get("incident_type")] = counts.get(rec.get("incident_type"), 0) + 1
        label = path.relative_to(REPO)
        print(f"  {label}: " + (", ".join(f"{k} x{v}" for k, v in sorted(counts.items())) or "none"))


if __name__ == "__main__":
    print(f"Bot status @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (local)")
    launchd()
    watchdog()
    stage1()
    stage2()
    stage1b()
    soak()
    incidents()
