#!/usr/bin/env python3
"""Read-only soak evidence report for the main-bot DRY_RUN soak (BOT_RELEASE_POLICY.md mục 1, quy tắc soak).

Checks, for the currently running soak process:
  - the soak window: process start -> now, and whether it meets the required hours;
  - code identity: no main-bot execution/risk file changed after the process started
    (otherwise the soak clock must restart);
  - incidents inside the window, classified P0/P1 (fail) vs expected/informational;
  - heartbeat freshness, kill-switch state, loop errors in stdout.

Usage: .venv/bin/python scripts/soak_evidence_report.py [--hours 72] [--out deploy_stage_a/logs/dryrun_soak/soak_evidence.json]
       --start/--end (ISO UTC) evaluate a completed past window instead of the running process
       (e.g. after a reboot restarted the soak). In that mode the live-heartbeat checks are
       skipped: process continuity inside the window must be evidenced separately.
Exit code 0 = soak satisfied, 1 = not (yet) satisfied.
"""
import argparse
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "deploy_stage_a" / "logs" / "dryrun_soak"
PATTERN = "live_shadow_runner.py --daemon"
CODE_FILES = [
    "deploy_stage_a/live_shadow_runner.py", "deploy_stage_a/binance_executor.py",
    "deploy_stage_a/reconciliation_engine.py", "deploy_stage_a/kill_switch.py",
    "deploy_stage_a/portfolio_risk_governor.py", "deploy_stage_a/state_io.py",
    "deploy_stage_a/paper_portfolio.py", "deploy_stage_a/feature_extractor.py",
    "deploy_stage_a/shadow_engine.py",
]
# Incident types that indicate a P0/P1 problem (BOT_RELEASE_POLICY.md mục 7).
FAIL_TYPES = {
    "EXIT_CLOSE_FAILED", "EMERGENCY_CLOSE", "EMERGENCY_CLOSE_FAILED", "STOP_PLACEMENT_FAILED",
    "UNPROTECTED_POSITION", "RECONCILIATION_MISMATCH", "RECONCILIATION_FAILED", "DUPLICATE_POSITION",
    "KILL_SWITCH_TRIPPED", "STATE_CORRUPTION",
}
# Expected by design: guards doing their job.
EXPECTED_TYPES = {"ENTRY_SKIPPED_SYMBOL_BUSY", "ENTRY_SKIPPED_STALE_SIGNAL", "EXIT_SUBSTEP_REMAINDER"}


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT).stdout.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=72.0)
    ap.add_argument("--out", default=str(LOG / "soak_evidence.json"))
    ap.add_argument("--start", help="ISO UTC start of a completed past window")
    ap.add_argument("--end", help="ISO UTC end of that window (default: start + hours)")
    a = ap.parse_args()
    now = datetime.now(timezone.utc)
    historical = a.start is not None

    pids = [p for p in sh("pgrep", "-f", PATTERN).split() if p]
    start = None
    if historical:
        start = datetime.fromisoformat(a.start).astimezone(timezone.utc)
    elif pids:
        lstart = sh("ps", "-p", pids[0], "-o", "lstart=")
        start = datetime.strptime(lstart, "%a %b %d %H:%M:%S %Y").astimezone(timezone.utc)

    problems, notes = [], []
    if start is None:
        problems.append("soak process not running")
        start = now
    end = now
    if historical:
        end = datetime.fromisoformat(a.end).astimezone(timezone.utc) if a.end else start + timedelta(hours=a.hours)
        if end > now:
            problems.append("window end is in the future")
    hours = (end - start).total_seconds() / 3600

    # The running process loaded the files as they were on disk at start. They are the code under
    # test if none was modified after start and the working tree equals HEAD for all of them.
    modified_after = [f for f in CODE_FILES
                      if datetime.fromtimestamp((ROOT / f).stat().st_mtime, tz=timezone.utc) > start]
    dirty = sh("git", "status", "--porcelain", "--", *CODE_FILES)
    if modified_after:
        problems.append(f"main-bot code modified after soak start (restart soak): {modified_after}")
    if dirty:
        problems.append(f"uncommitted main-bot code changes: {dirty.splitlines()}")

    counts, fails, unknown = {}, [], []
    inc = LOG / "infrastructure_incidents.jsonl"
    if inc.exists():
        for line in inc.read_text().splitlines():
            try:
                d = json.loads(line)
                ts = datetime.fromisoformat(d["timestamp"])
            except (ValueError, KeyError):
                continue
            if ts < start or ts > end:
                continue
            t = d.get("incident_type", "?")
            counts[t] = counts.get(t, 0) + 1
            if t in FAIL_TYPES:
                fails.append(f"{d['timestamp'][:19]} {t}")
            elif t not in EXPECTED_TYPES:
                unknown.append(t)
    if fails:
        problems.append(f"P0/P1 incidents in window: {fails}")
    if unknown:
        notes.append(f"unclassified incident types (review manually): {sorted(set(unknown))}")

    hb = json.loads((LOG / "live_runner_heartbeat.json").read_text()) if (LOG / "live_runner_heartbeat.json").exists() else {}
    hb_age = (now - datetime.fromisoformat(hb["timestamp_utc"])).total_seconds() if hb.get("timestamp_utc") else None
    if historical:
        notes.append("historical window: live heartbeat/kill-switch checks skipped; evidence process continuity separately")
    elif hb_age is None or hb_age > 15 * 60:
        problems.append(f"heartbeat stale or missing (age={hb_age})")
    if not historical and hb.get("kill_switch_tripped"):
        problems.append("kill switch tripped")
    if not historical and hb.get("status") not in (None, "OK"):
        problems.append(f"heartbeat status {hb.get('status')}")

    loop_errors = sum(1 for l in (LOG / "daemon_stdout.log").read_text(errors="replace").splitlines()
                      if "LOOP_ERROR" in l or "Traceback" in l) if (LOG / "daemon_stdout.log").exists() else 0
    if loop_errors:
        notes.append(f"{loop_errors} LOOP_ERROR/Traceback line(s) in stdout (whole file, not only window): review")

    met = hours >= a.hours and not problems
    report = {
        "generated_at_utc": now.isoformat(),
        "required_hours": a.hours,
        "soak_start_utc": start.isoformat(),
        "soak_end_utc": end.isoformat(),
        "historical_window": historical,
        "elapsed_hours": round(hours, 2),
        "eta_utc": (start + timedelta(hours=a.hours)).isoformat(),
        "code_commit_at_report": sh("git", "rev-parse", "--short", "HEAD"),
        "mode": hb.get("mode"),
        "incidents_in_window": counts,
        "problems": problems,
        "notes": notes,
        "satisfied": met,
    }
    Path(a.out).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if met else 1)


if __name__ == "__main__":
    main()
