#!/bin/bash
# launchd entry point for the main bot DRY_RUN soak (mock orders only).
# BINANCE_MODE is forced to DRY_RUN: .env may say TESTNET, which would trade the Stage 2 account.
set -euo pipefail
REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"
if pgrep -f "live_shadow_runner\.py --daemon" >/dev/null 2>&1; then
    echo "$(date -u '+%F %T UTC') [ABORT] DRY_RUN soak already running: $(pgrep -f 'live_shadow_runner\.py --daemon' | tr '\n' ' ')" >&2
    exit 0
fi
export BINANCE_MODE=DRY_RUN
export TELEGRAM_ALERTS=off
export LIVE_RUNNER_LOG_DIR="${REPO_ROOT}/deploy_stage_a/logs/dryrun_soak"
export PYTHONUNBUFFERED=1
mkdir -p "${LIVE_RUNNER_LOG_DIR}"
cd "${REPO_ROOT}/deploy_stage_a"
echo "$(date -u '+%F %T UTC') [LAUNCHD] starting DRY_RUN soak" >&2
exec "${REPO_ROOT}/.venv/bin/python3" live_shadow_runner.py --daemon
