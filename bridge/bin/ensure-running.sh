#!/usr/bin/env bash
# Install (or refresh) the feishu-bridge systemd unit and make sure the
# bridge is running. Safe to run repeatedly.
#
# Generic version of the installer: unlike the original sandbox setup,
# the egress proxy is OPTIONAL here. If proxy variables are present in
# the environment they are captured into proxy.env (mode 0600) and the
# bridge restarts when they change; if there is no proxy, the bridge
# simply runs without one (the unit file marks proxy.env optional with
# EnvironmentFile=-).
#
# Usage: bash bin/ensure-running.sh   (run from the bridge directory)
set -euo pipefail

BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="$BASE/feishu-bridge.service"
UNIT_DST="/etc/systemd/system/feishu-bridge.service"

umask 077
proxy_changed=0
if env | grep -qiE '^(https_proxy|http_proxy)='; then
    env | grep -iE '^(http_proxy|https_proxy|all_proxy|no_proxy|ssl_cert_file|ssl_cert_dir|requests_ca_bundle|curl_ca_bundle|git_ssl_cainfo|aws_ca_bundle|node_extra_ca_certs)=' | sort > "$BASE/proxy.env"
    chmod 600 "$BASE/proxy.env"
    new_hash=$(sha256sum "$BASE/proxy.env" | cut -d' ' -f1)
    old_hash=$(cat "$BASE/.proxy.env.sha256" 2>/dev/null || true)
    if [ "$new_hash" != "$old_hash" ]; then
        proxy_changed=1
    fi
    printf '%s' "$new_hash" > "$BASE/.proxy.env.sha256"
fi

unit_changed=0
if [ ! -f "$UNIT_DST" ] || ! cmp -s "$UNIT_SRC" "$UNIT_DST"; then
    cp "$UNIT_SRC" "$UNIT_DST"
    systemctl daemon-reload
    unit_changed=1
fi

if { [ "$proxy_changed" = "1" ] || [ "$unit_changed" = "1" ]; } && systemctl is-active -q feishu-bridge.service; then
    systemctl restart feishu-bridge.service
else
    systemctl enable --now feishu-bridge.service
fi
systemctl is-active feishu-bridge.service
