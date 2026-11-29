#!/usr/bin/env bash
# Poll Feishu bridge health; wake an agent only when the bridge is down.
# Healthy polls stay silent and cost no agent run. A sustained outage wakes
# at most once per 30 minutes (dedup via state file) so a failed recovery
# does not wake an agent on every poll.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

SERVICE="${FEISHU_HEALTH_SERVICE:-feishu-bridge.service}"
UNIT_DST="${FEISHU_HEALTH_UNIT:-/etc/systemd/system/feishu-bridge.service}"
STATE_DIR="${FEISHU_HEALTH_STATE_DIR:-$HOME/hooks/state/feishu-bridge-health}"
WAKE_COOLDOWN_SECS=1800

mkdir -p "$STATE_DIR"

unit_missing=0
[ -f "$UNIT_DST" ] || unit_missing=1

active=0
if systemctl is-active -q "$SERVICE" 2>/dev/null; then
    active=1
fi

if [ "$unit_missing" = "0" ] && [ "$active" = "1" ]; then
    # Healthy: clear any previous down-state so the next outage wakes at once.
    if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
        rm -f "$STATE_DIR/last_wake"
    fi
    silent "feishu bridge healthy"
    exit 0
fi

# Down: dedup wakes inside the cooldown window.
now=$(date +%s)
if [ -f "$STATE_DIR/last_wake" ]; then
    last_wake=$(cat "$STATE_DIR/last_wake")
    case "$last_wake" in ''|*[!0-9]*) last_wake=0;; esac
    if [ $(( now - last_wake )) -lt "$WAKE_COOLDOWN_SECS" ]; then
        log "down, wake cooldown" "{\"age_secs\":$(( now - last_wake ))}"
        silent "feishu bridge down, wake cooldown active"
        exit 0
    fi
fi

payload=$(jq -cn --argjson unit_missing "$unit_missing" --argjson active "$active" \
    '{unit_missing:$unit_missing, service_active:$active}')
if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
    printf '%s' "$now" > "$STATE_DIR/last_wake"
fi
wake "feishu bridge down" "$payload"
exit 0
