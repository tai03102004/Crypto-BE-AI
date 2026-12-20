#!/bin/bash
# Runs the full offline test suite (no network, no keys). Used locally and by CI.
#   bash scripts/run_all_tests.sh            # uses .venv/bin/python if present
#   PYTHON=python3 bash scripts/run_all_tests.sh
# Exit code is non-zero if any test file fails. A summary table is printed at the end.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# Runtime log dir is gitignored; some modules open a log file there on import.
mkdir -p deploy_stage_a/logs stage2_dev/logs
PY="${PYTHON:-$ROOT/.venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"
export BINANCE_MODE=DRY_RUN BINANCE_API_KEY= BINANCE_API_SECRET= FUTURES_TESTNET_API_KEY= FUTURES_TESTNET_API_SECRET=
export TELEGRAM_BOT_TOKEN= TELEGRAM_CHAT_ID= TELEGRAM_ALERTS=off
# Package-style tests: run as modules from the repo root.
PKG_TESTS=(test_backfill_and_isolation test_dynamic_risk_scenarios_and_accounting test_portfolio_risk_governor
           test_stage1_monitoring test_telemetry_durability_and_lifecycle test_stage1_data_gap_recovery
           test_stage1b_long_ai_observer)
# Script-style tests: run from deploy_stage_a/.
SCRIPT_TESTS=(test_algo_orders test_execution_hardening test_execution_safety test_feature_parity
              test_kill_switch test_process_watchdog test_safety_fixes test_testnet_roundtrip)
# Stage 2 (stage2_dev) unittest modules, run from the repo root.
STAGE2_TESTS=(test_stage2_3a_supervised_e2e test_stage2_3b_autonomous_e2e test_stage2_failure_modes
              test_stage2_hardening_port)
fail=0; summary=()
run() {  # name, cmd...
    local name="$1"; shift
    local out; out="$("$@" 2>&1)"; local rc=$?
    local ran; ran="$(echo "$out" | grep -E '^Ran [0-9]+ tests' | tail -1)"
    if [ $rc -eq 0 ]; then summary+=("PASS  $name  ${ran}"); else summary+=("FAIL  $name  ${ran}"); fail=1; echo "$out" | tail -40; fi
}
for t in "${PKG_TESTS[@]}"; do run "$t" "$PY" -m "deploy_stage_a.$t"; done
for t in "${SCRIPT_TESTS[@]}"; do run "$t" bash -c "cd deploy_stage_a && '$PY' $t.py"; done
for t in "${STAGE2_TESTS[@]}"; do run "stage2_dev.$t" "$PY" -m unittest "stage2_dev.$t"; done
echo "================ test summary ($("$PY" --version 2>&1)) ================"
printf '%s\n' "${summary[@]}"
[ $fail -eq 0 ] && echo "ALL PASSED" || echo "SOME FAILED"
exit $fail
