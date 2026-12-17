#!/bin/bash
# launchd entry point for Stage 1b (LONG + frozen Ridge AI shadow observer, 4h).
# Shadow only: public market data, no API keys, no orders. Refuses to start if
# frozen components do not match deploy_stage_a/STAGE1B_MANIFEST.json.
set -euo pipefail
REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"
PATTERN="deploy_stage_a\.stage1b_long_ai_observer"
if pgrep -f "${PATTERN}" >/dev/null 2>&1; then
    echo "$(date -u '+%F %T UTC') [ABORT] Stage 1b already running: $(pgrep -f "${PATTERN}" | tr '\n' ' ')" >&2
    exit 0
fi
# No credentials in this process, even if a parent environment has them.
unset BINANCE_API_KEY BINANCE_API_SECRET FUTURES_TESTNET_API_KEY FUTURES_TESTNET_API_SECRET || true
export PYTHONUNBUFFERED=1
mkdir -p "${REPO_ROOT}/deploy_stage_a/logs/stage1b"
cd "${REPO_ROOT}"
echo "$(date -u '+%F %T UTC') [LAUNCHD] starting Stage 1b" >&2
exec /usr/bin/caffeinate -ims "${REPO_ROOT}/.venv/bin/python3" -m deploy_stage_a.stage1b_long_ai_observer --interval 60
