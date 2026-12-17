#!/bin/bash
# Installs the launchd agents so the bots restart after a reboot/login and after a crash.
#   bash scripts/launchd/install_agents.sh            # install / reload all
#   bash scripts/launchd/install_agents.sh --uninstall
# WARNING: reloading an agent that is loaded stops its bot first. To add one agent only:
#   cp deploy_stage_a/launchd/<label>.plist ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/<label>.plist
# Agents whose process is already running do not start a second copy (the wrappers check).
set -euo pipefail
REPO_ROOT="/Users/macbookpro14m1pro/Crypto-BE-AI"
DEST="$HOME/Library/LaunchAgents"
AGENTS=(com.cryptobeai.stage1observer com.cryptobeai.stage1b com.cryptobeai.stage2 com.cryptobeai.dryrunsoak com.cryptobeai.watchdog)
mkdir -p "$DEST"
for a in "${AGENTS[@]}"; do
    if launchctl list "$a" >/dev/null 2>&1; then
        launchctl unload "$DEST/$a.plist" 2>/dev/null || true
    fi
    if [[ "${1:-}" == "--uninstall" ]]; then
        rm -f "$DEST/$a.plist"
        echo "removed $a"
        continue
    fi
    cp "$REPO_ROOT/deploy_stage_a/launchd/$a.plist" "$DEST/$a.plist"
    launchctl load "$DEST/$a.plist"
    echo "loaded $a"
done
