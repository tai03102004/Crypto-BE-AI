"""
Read-Only Healthcheck & Audit Script for Stage 1 Prospective Shadow Observer
===========================================================================
Strictly READ-ONLY:
- Never writes to state, telemetry, heartbeat, PID, or gap files.
- Never sends orders or mutates any Stage 1 frozen component.
- Serves as the single source of truth for both CLI healthcheck and Stage 1 Dashboard.
"""

import hashlib
import json
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
MANIFEST_PATH = BASE_DIR / "T0_INITIALIZATION_MANIFEST.json"
HEARTBEAT_PATH = LOGS_DIR / "stage1_observer_heartbeat.json"
STATE_PATH = LOGS_DIR / "stage1_observer_state.json"
GOV_STATE_PATH = LOGS_DIR / "stage1_governor_state.json"
TELEMETRY_PATH = LOGS_DIR / "stage1_shadow_telemetry.jsonl"
DATA_GAPS_PATH = LOGS_DIR / "stage1_data_gaps.jsonl"
PID_PATH = LOGS_DIR / "stage1_observer.pid"

COLD_START_ANCHOR = "2026-11-21 04:00:00"
HEARTBEAT_STALE_SEC = 180


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    for _ in range(3):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
    return None


def _find_observer_pids() -> List[int]:
    try:
        out = subprocess.check_output(
            ["pgrep", "-fl", "deploy_stage_a.stage1_shadow_observer"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        pids: List[int] = []
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit() and "caffeinate" not in parts[1]:
                pids.append(int(parts[0]))
        return pids
    except subprocess.CalledProcessError:
        return []


def _verify_manifest_hashes(manifest: Dict[str, Any]) -> Tuple[int, int]:
    hashes = manifest.get("component_sha256_digests", {})
    repo_root = BASE_DIR.parent
    checked = 0
    mismatches = 0
    for rel_path, expected in hashes.items():
        checked += 1
        p = repo_root / rel_path
        if not p.exists():
            mismatches += 1
            continue
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual != expected:
            mismatches += 1
    return checked, mismatches


def _check_candle_chain(candles: List[str]) -> Tuple[int, int, int, Optional[str], Optional[str]]:
    if not candles:
        return 0, 0, 0, None, None
    sorted_c = sorted(candles)
    duplicates = len(candles) - len(set(candles))
    non_4h_gaps = 0
    prev_dt = None
    for ts_str in sorted_c:
        dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        if prev_dt is not None and int((dt - prev_dt).total_seconds()) != 4 * 3600:
            non_4h_gaps += 1
        prev_dt = dt
    prospective_count = sum(1 for c in set(candles) if c > COLD_START_ANCHOR)
    return prospective_count, non_4h_gaps, duplicates, sorted_c[0], sorted_c[-1]


def collect_stage1_status(
    logs_dir: Optional[Path] = None,
    manifest_path: Optional[Path] = None,
    running_pids_override: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Collects all read-only Stage 1 operational metrics into a structured dict."""
    ldir = Path(logs_dir) if logs_dir else LOGS_DIR
    mpath = Path(manifest_path) if manifest_path else MANIFEST_PATH
    hb_path = ldir / "stage1_observer_heartbeat.json"
    st_path = ldir / "stage1_observer_state.json"
    tel_path = ldir / "stage1_shadow_telemetry.jsonl"
    gap_path = ldir / "stage1_data_gaps.jsonl"
    pid_path = ldir / "stage1_observer.pid"

    now_utc = datetime.now(timezone.utc)
    issues: List[str] = []

    manifest = _read_json_safe(mpath) or {}
    t0_str = manifest.get("t0_observation_start_utc", "2026-11-21T11:51:04Z")
    t0_dt = datetime.fromisoformat(t0_str.replace("Z", "+00:00"))
    days_elapsed = (now_utc - t0_dt).total_seconds() / 86400.0

    running_pids = running_pids_override if running_pids_override is not None else _find_observer_pids()
    pid_file_val = (
        int(pid_path.read_text().strip())
        if pid_path.exists() and pid_path.read_text().strip().isdigit()
        else None
    )

    if len(running_pids) == 0:
        issues.append("CRITICAL: No running stage1_shadow_observer process found.")
    elif len(running_pids) > 1:
        issues.append(f"CRITICAL: Multiple observer processes detected: {running_pids}")

    hb = _read_json_safe(hb_path)
    hb_age_sec: Optional[float] = None
    if hb is None:
        issues.append("CRITICAL: Heartbeat JSON missing or unreadable.")
    else:
        hb_ts_str = hb.get("timestamp", "")
        try:
            hb_dt = datetime.fromisoformat(hb_ts_str)
            hb_age_sec = (now_utc - hb_dt).total_seconds()
            if hb_age_sec > HEARTBEAT_STALE_SEC:
                issues.append(f"WARNING: Heartbeat is stale ({hb_age_sec:.1f}s > {HEARTBEAT_STALE_SEC}s).")
        except ValueError:
            issues.append(f"WARNING: Unparseable heartbeat timestamp: {hb_ts_str}")
        if hb.get("reconciliation_status") != "OK":
            issues.append(f"WARNING: reconciliation_status={hb.get('reconciliation_status')}")
        if hb.get("circuit_breaker") != "LOCKED":
            issues.append(f"CRITICAL: circuit_breaker={hb.get('circuit_breaker')} (expected LOCKED)")

    state = _read_json_safe(st_path)
    prospective_candles = 0
    non_4h_gaps = 0
    duplicates = 0
    first_c = last_c = None
    active_positions_detail: Dict[str, Any] = {}
    if state is None:
        issues.append("CRITICAL: Observer state JSON missing or unreadable.")
    else:
        prospective_candles, non_4h_gaps, duplicates, first_c, last_c = _check_candle_chain(
            state.get("processed_candles", [])
        )
        active_positions_detail = state.get("active_shadow_positions", {})
        if non_4h_gaps > 0:
            issues.append(f"CRITICAL: {non_4h_gaps} non-4h step(s) detected in processed_candles.")
        if duplicates > 0:
            issues.append(f"CRITICAL: {duplicates} duplicate candle(s) detected in processed_candles.")

    telemetry_records: List[Dict[str, Any]] = []
    if tel_path.exists():
        with open(tel_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    telemetry_records.append(json.loads(line))

    gap_counts: Counter = Counter()
    last_gap_ts: Optional[str] = None
    if gap_path.exists():
        with open(gap_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                err = rec.get("error", "")
                key = (
                    "DNS_OFFLINE"
                    if "nodename nor servname" in err
                    else ("CROSS_ASSET_LAG" if "CROSS_ASSET" in err else "OTHER")
                )
                gap_counts[key] += 1
                last_gap_ts = rec.get("timestamp")

    checked_hashes, hash_mismatches = _verify_manifest_hashes(manifest)
    if checked_hashes == 0:
        issues.append("CRITICAL: No component_sha256_digests found in manifest!")
    elif hash_mismatches > 0:
        issues.append(f"CRITICAL: {hash_mismatches}/{checked_hashes} manifest SHA256 mismatches!")

    return {
        "checked_at_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "t0_observation_start_utc": t0_str,
        "days_elapsed": round(days_elapsed, 2),
        "target_days": manifest.get("governed_parameters", {}).get("minimum_observation_period_days", 90),
        "target_short_signals": manifest.get("governed_parameters", {}).get("minimum_short_events_target", 30),
        "running_pids": running_pids,
        "pid_file": pid_file_val,
        "heartbeat": hb,
        "heartbeat_age_sec": round(hb_age_sec, 1) if hb_age_sec is not None else None,
        "state_updated_at": state.get("updated_at") if state else None,
        "prospective_candles": prospective_candles,
        "anchor_candle": first_c,
        "latest_candle": last_c,
        "non_4h_gaps": non_4h_gaps,
        "duplicates": duplicates,
        "active_positions_detail": active_positions_detail,
        "telemetry_count": len(telemetry_records),
        "recent_telemetry": telemetry_records[-20:],
        "data_gaps_summary": dict(gap_counts),
        "last_gap_timestamp": last_gap_ts,
        "manifest_version": manifest.get("manifest_version"),
        "previous_daemon_pids": manifest.get("previous_daemon_pids", []),
        "reconciled_after_incident": manifest.get("reconciled_after_incident"),
        "reconciled_at_utc": manifest.get("reconciled_at_utc"),
        "hashes_checked": checked_hashes,
        "hashes_matched": checked_hashes - hash_mismatches,
        "hash_mismatches": hash_mismatches,
        "verdict": "HEALTHY" if not issues else "ISSUES_DETECTED",
        "issues": issues,
    }


def run_healthcheck() -> int:
    s = collect_stage1_status()
    hb = s["heartbeat"]

    print("=== STAGE 1 READ-ONLY HEALTHCHECK ===")
    print(f"Checked At (UTC)    : {s['checked_at_utc']}")
    print(f"Days Elapsed        : {s['days_elapsed']:.2f} / {s['target_days']:.2f} days")
    print(f"Running PID(s)      : {s['running_pids']} (pidfile={s['pid_file']})")
    if hb:
        print(
            f"Heartbeat           : cycle={hb.get('cycles_completed')}, "
            f"age={s['heartbeat_age_sec']}s, status={hb.get('observer_status')}, "
            f"reconciliation={hb.get('reconciliation_status')}, "
            f"circuit_breaker={hb.get('circuit_breaker')}"
        )
        print(
            f"Portfolio           : wallet=${hb.get('wallet_balance_usd', 0.0):.2f}, "
            f"active_positions={hb.get('active_shadow_positions')}"
        )
    print(
        f"Prospective Candles : {s['prospective_candles']} post-T0 closed bars "
        f"(anchor={s['anchor_candle']}, latest={s['latest_candle']}, "
        f"non_4h_gaps={s['non_4h_gaps']}, duplicates={s['duplicates']})"
    )
    print(f"Telemetry Signals   : {s['telemetry_count']} / {s['target_short_signals']} SHORT events")
    print(f"Data Gaps Log       : {s['data_gaps_summary']} (last={s['last_gap_timestamp']})")
    print(f"Manifest Integrity  : {s['hashes_matched']}/{s['hashes_checked']} SHA256 MATCH")
    print(f"Overall Verdict     : {s['verdict']}")
    for iss in s["issues"]:
        print(f"  - {iss}")

    return 0 if s["verdict"] == "HEALTHY" else 1


if __name__ == "__main__":
    sys.exit(run_healthcheck())
