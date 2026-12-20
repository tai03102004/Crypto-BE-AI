#!/bin/bash
# launchd entry point for Stage 2 (testnet autonomous soak).
# Exits 0 without starting a second copy if Stage 2 is already running.
set -euo pipefail
REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"
cd "${REPO_ROOT}"
if pgrep -f "stage2_dev\.stage2_autonomous_e2e" >/dev/null 2>&1; then
    echo "$(date -u '+%F %T UTC') [ABORT] Stage 2 already running: $(pgrep -f 'stage2_dev\.stage2_autonomous_e2e' | tr '\n' ' ')" >&2
    exit 0
fi
echo "$(date -u '+%F %T UTC') [LAUNCHD] starting Stage 2" >&2
exec /usr/bin/caffeinate -ims "${REPO_ROOT}/.venv/bin/python3" -m stage2_dev.stage2_autonomous_e2e --interval 60
