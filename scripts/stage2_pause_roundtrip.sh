#!/usr/bin/env bash
# Pause Stage 2, run the Stage A testnet round-trip on the Stage 2 account, then
# ALWAYS restart Stage 2 (trap on EXIT), even if the round-trip fails.
#
#   bash scripts/stage2_pause_roundtrip.sh
#
# Output: deploy_stage_a/logs/stage2_pause_roundtrip_<UTC>.log
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
PY="$REPO/.venv/bin/python"
PATTERN="stage2_dev.stage2_autonomous_e2e"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="$REPO/deploy_stage_a/logs/stage2_pause_roundtrip_${STAMP}.log"
STAGE2_STDOUT="$REPO/stage2_dev/logs/stage2_3b_stdout.log"
exec > >(tee -a "$LOG") 2>&1

log() { echo "[$(date -u +%H:%M:%SZ)] $*"; }

# When launchd supervises Stage 2 a plain kill is restarted by launchd mid-run,
# so pause/resume it through launchctl instead.
AGENT_PLIST="$HOME/Library/LaunchAgents/com.cryptobeai.stage2.plist"
USE_LAUNCHD=0
if launchctl list com.cryptobeai.stage2 >/dev/null 2>&1; then
  USE_LAUNCHD=1
fi

restart_stage2() {
  if [ "$USE_LAUNCHD" = 1 ]; then
    log "Resuming Stage 2 via launchd..."
    launchctl load "$AGENT_PLIST"
    sleep 5
    if pgrep -f "$PATTERN" >/dev/null; then
      log "Stage 2 restarted: PID $(pgrep -f "$PATTERN" | tr '\n' ' ')"
    else
      log "ERROR: Stage 2 did not start - check launchctl list com.cryptobeai.stage2"
    fi
    return
  fi
  if pgrep -f "$PATTERN" >/dev/null; then
    log "Stage 2 already running (PID $(pgrep -f "$PATTERN" | tr '\n' ' ')) - not starting another"
    return
  fi
  log "Restarting Stage 2..."
  # Own session + no stdin so it is fully detached from this shell (like the original, PPID 1).
  "$PY" - "$PY" "$STAGE2_STDOUT" <<'PYEOF'
import subprocess, sys
py, out = sys.argv[1], sys.argv[2]
with open(out, "ab") as f:
    subprocess.Popen([py, "-m", "stage2_dev.stage2_autonomous_e2e", "--interval", "60"],
                     stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True)
PYEOF
  sleep 5
  if pgrep -f "$PATTERN" >/dev/null; then
    log "Stage 2 restarted: PID $(pgrep -f "$PATTERN" | tr '\n' ' ')"
  else
    log "ERROR: Stage 2 did not start - check $STAGE2_STDOUT"
  fi
}

PIDS="$(pgrep -f "$PATTERN" | tr '\n' ' ')"
if [ -z "$PIDS" ]; then
  log "Stage 2 is not running; nothing to pause (it will still be started at the end)"
else
  trap restart_stage2 EXIT
  if [ "$USE_LAUNCHD" = 1 ]; then
    log "Stopping Stage 2 (PID $PIDS) via launchctl unload"
    launchctl unload "$AGENT_PLIST"
  else
    log "Stopping Stage 2 (PID $PIDS) with SIGTERM"
    kill -TERM $PIDS
  fi
  for _ in $(seq 1 30); do
    pgrep -f "$PATTERN" >/dev/null || break
    sleep 1
  done
  if pgrep -f "$PATTERN" >/dev/null; then
    log "ERROR: Stage 2 still running after 30s; aborting without trading"
    exit 1
  fi
  log "Stage 2 stopped"
fi
trap restart_stage2 EXIT

log "Running Stage A round-trip on the Stage 2 testnet account"
"$PY" deploy_stage_a/testnet_roundtrip.py --use-stage2-account
RC=$?
log "Round-trip exit code: $RC"
exit $RC
