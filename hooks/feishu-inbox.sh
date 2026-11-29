#!/usr/bin/env bash
# Poll the Feishu bridge inbox; wake an agent for the oldest unclaimed message.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="$HOME/workspace/custom-connectors/custom.feishu"
INBOX="$BRIDGE_DIR/state/inbox"
LOCK_ROOT="$HOME/hooks/state/feishu-inbox/locks"
STALE_LOCK_MIN=10
EXPIRE_MIN=120

mkdir -p "$LOCK_ROOT"

if [ ! -d "$INBOX" ]; then
    silent "feishu inbox missing (bridge not set up yet)"
    exit 0
fi

now=$(date +%s)

# Oldest first. Claim atomically with mkdir; reclaim locks older than 10 min.
for f in $(ls -tr "$INBOX"/*.json 2>/dev/null || true); do
    [ -f "$f" ] || continue
    mid=$(basename "$f" .json)
    mtime=$(stat -c %Y "$f")
    age_min=$(( (now - mtime) / 60 ))
    if [ "$age_min" -ge "$EXPIRE_MIN" ]; then
        log "expired" "{\"message_id\":\"$mid\",\"age_min\":$age_min}"
        continue
    fi
    lockdir="$LOCK_ROOT/$mid.lock"
    if [ -d "$lockdir" ]; then
        lock_age_min=$(( (now - $(stat -c %Y "$lockdir")) / 60 ))
        if [ "$lock_age_min" -lt "$STALE_LOCK_MIN" ]; then
            continue
        fi
        log "stale lock reclaimed" "{\"message_id\":\"$mid\",\"lock_age_min\":$lock_age_min}"
        rm -rf "$lockdir"
    fi
    chat_id=$(jq -r '.chat_id // ""' "$f")
    payload=$(jq -cn --arg mid "$mid" --arg chat "$chat_id" --arg file "$f" --arg lock "$lockdir" \
        '{message_id:$mid, chat_id:$chat, inbox_file:$file, lock_dir:$lock}')
    if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
        wake "feishu message waiting" "$payload"
        exit 0
    fi
    if mkdir "$lockdir" 2>/dev/null; then
        wake "feishu message waiting" "$payload"
        exit 0
    fi
    # lost the race on this file; try the next one
done

silent "no unclaimed feishu messages"
exit 0
