#!/usr/bin/env bash
# Safe Single-Instance Launcher for Stage 1 Prospective Shadow Observer
# - Refuses to start if another stage1_shadow_observer instance is already running.
# - Uses atomic lock directory (mkdir) with owner.pid tracking to distinguish:
#     1) Live lock owner -> abort
#     2) Dead lock owner (and no live observer) -> log & recover stale lock
#     3) Unknown lock owner (no owner.pid) -> fail-closed abort
# - Logs launch/recovery events to stage1_launchd_lifecycle.log.
# - Wraps execution with caffeinate -dimsu to prevent macOS sleep disconnects.

set -euo pipefail

REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"
LOG_DIR="${REPO_ROOT}/deploy_stage_a/logs"
PID_FILE="${LOG_DIR}/stage1_observer.pid"
LOCK_DIR="${LOG_DIR}/stage1_observer.lock"
LOCK_OWNER_FILE="${LOCK_DIR}/owner.pid"
LIFECYCLE_LOG="${LOG_DIR}/stage1_launchd_lifecycle.log"
PYTHON_BIN="${REPO_ROOT}/.venv/bin/python3"

mkdir -p "${LOG_DIR}"
cd "${REPO_ROOT}"

# After a reboot a PID recorded before it can belong to an unrelated process, so a
# recorded PID only counts as "alive" if it is still running the observer.
is_observer_pid() {
    [[ -n "$1" ]] && ps -p "$1" -o command= 2>/dev/null | grep -q "stage1_shadow_observer"
}

log_lifecycle() {
    printf "%s [LAUNCHD_WRAPPER] %s\n" "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "$1" >> "${LIFECYCLE_LOG}"
}

# 1. Check for any live observer process via pgrep
if pgrep -f "deploy_stage_a\.stage1_shadow_observer" >/dev/null 2>&1; then
    LIVE_PIDS="$(pgrep -f 'deploy_stage_a\.stage1_shadow_observer' | tr '\n' ' ')"
    echo "[ABORT] stage1_shadow_observer is already running: ${LIVE_PIDS}" >&2
    exit 0
fi

# 2. Check PID file guard
if [[ -f "${PID_FILE}" ]]; then
    EXISTING_PID="$(cat "${PID_FILE}" | tr -d '[:space:]')"
    if is_observer_pid "${EXISTING_PID}"; then
        echo "[ABORT] PID ${EXISTING_PID} from ${PID_FILE} is still alive." >&2
        exit 0
    fi
fi

# 3. Atomic lock directory with stale-lock owner verification
if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
    if [[ -f "${LOCK_OWNER_FILE}" ]]; then
        OWNER_PID="$(cat "${LOCK_OWNER_FILE}" | tr -d '[:space:]')"
        if is_observer_pid "${OWNER_PID}"; then
            echo "[ABORT] Lock held by live process PID ${OWNER_PID}." >&2
            exit 0
        else
            log_lifecycle "RECOVER_STALE_LOCK: Previous lock owner PID=${OWNER_PID:-empty} is dead and no observer is running. Cleaning stale lock."
            rm -f "${LOCK_OWNER_FILE}"
            rmdir "${LOCK_DIR}" 2>/dev/null || true
            if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
                echo "[ABORT] Could not re-acquire lock directory after stale lock cleanup." >&2
                exit 1
            fi
        fi
    else
        log_lifecycle "FAIL_CLOSED_LOCK: Lock directory ${LOCK_DIR} exists without owner.pid. Refusing blind removal."
        echo "[ABORT] Lock directory ${LOCK_DIR} has unknown owner (missing owner.pid). Manual inspection required." >&2
        exit 1
    fi
fi

echo "$$" > "${LOCK_OWNER_FILE}"
trap 'rm -f "${LOCK_OWNER_FILE}" 2>/dev/null || true; rmdir "${LOCK_DIR}" 2>/dev/null || true' EXIT

log_lifecycle "STARTING_OBSERVER: wrapper_pid=$$ python=${PYTHON_BIN}"

# 4. Run observer under caffeinate (prevents idle/system sleep while alive)
exec /usr/bin/caffeinate -dimsu "${PYTHON_BIN}" -m deploy_stage_a.stage1_shadow_observer --interval 60
