#!/usr/bin/env bash
# One-click installer for the Feishu <-> agent bridge.
#
# Run from a clone of this repo:
#   git clone https://github.com/<owner>/feishu-bridge-skill.git
#   cd feishu-bridge-skill && bash install.sh
#
# What it does:
#   1. Copies the bridge into ~/workspace/custom-connectors/custom.feishu
#   2. Creates a venv and installs dependencies
#   3. Creates the Feishu app by QR scan (official scan-to-create flow):
#      bin/register_app.py prints a QR image path; the user scans it
#      with the Feishu mobile app, confirms on the page, and the App ID
#      and App Secret are written to config.json / credentials.json
#      (0600) automatically. No IDs are typed by hand. If the scan
#      fails or the company forbids it, the installer falls back to
#      manual entry of App ID / App Secret.
#   4. Verifies the credentials against Feishu's token endpoint
#   5. Installs + starts the systemd unit (if systemd is available)
#   6. Prints the console checklist and the hook wiring
#
# What it CANNOT do (read this before you start):
#   After the app is created, three console checks still need a human:
#   bot capability on, event im.message.receive_v1 subscribed with
#   long-connection receive mode, scopes im:message and
#   im:message:send_as_bot granted, then publish a version. The
#   scan-to-create flow cannot set the receive mode. The installer
#   prints the checklist at the end.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/workspace/custom-connectors/custom.feishu"

echo "== 1/6 copy bridge =="
mkdir -p "$DEST"
cp -r "$REPO_DIR/bridge/." "$DEST/"
mkdir -p "$HOME/hooks/scripts"
cp "$REPO_DIR/hooks/"*.sh "$HOME/hooks/scripts/"
echo "hook scripts copied to $HOME/hooks/scripts/"
echo "installed to $DEST"

echo "== 2/6 python venv =="
command -v python3 >/dev/null || { echo "python3 not found; install Python 3.10+ first" >&2; exit 1; }
python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/pip" install --quiet -r "$DEST/requirements.txt"
echo "dependencies installed"

echo "== 3/6 create the Feishu app =="
if [ -s "$DEST/credentials.json" ]; then
    echo "credentials.json already exists; keeping it"
else
    echo "Creating the app by QR scan. The script prints a QR image path:"
    echo "show that image to the user (one to one) to scan with Feishu."
    if ! "$DEST/.venv/bin/python" "$DEST/bin/register_app.py"; then
        echo "QR creation did not complete; falling back to manual entry."
        APP_ID="${FEISHU_APP_ID:-}"
        APP_SECRET="${FEISHU_APP_SECRET:-}"
        if [ -z "$APP_ID" ]; then
            printf 'Feishu App ID (cli_...): '
            read -r APP_ID
        fi
        if [ -z "$APP_SECRET" ]; then
            printf 'Feishu App Secret (never echoed, never stored elsewhere): '
            stty -echo; read -r APP_SECRET; stty echo; echo
        fi
        [ -n "$APP_ID" ] && [ -n "$APP_SECRET" ] || { echo "App ID and App Secret are both required" >&2; exit 1; }
        umask 077
        jq -n --arg app_id "$APP_ID" \
            '{allowed_sender_open_ids:[], app_id:$app_id, bot_open_id:"", domain:"https://open.feishu.cn", group_mention_only:true}' \
            > "$DEST/config.json"
        jq -n --arg secret "$APP_SECRET" '{app_secret:$secret}' > "$DEST/credentials.json"
        chmod 600 "$DEST/credentials.json" "$DEST/config.json"
        echo "config.json + credentials.json written (0600)"
    fi
fi

echo "== 4/6 verify credentials =="
APP_ID=$(jq -r '.app_id' "$DEST/config.json")
APP_SECRET=$(jq -r '.app_secret' "$DEST/credentials.json")
TOKEN_RESP=$(curl -sS -X POST "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal" \
    -H 'Content-Type: application/json; charset=utf-8' \
    -d "{\"app_id\":\"$APP_ID\",\"app_secret\":\"$APP_SECRET\"}")
echo "$TOKEN_RESP" | jq -e '.code == 0' >/dev/null || {
    echo "Feishu rejected the credentials: $TOKEN_RESP" >&2
    echo "Check App ID / App Secret in the open platform console and re-run." >&2
    exit 1
}
echo "credentials accepted by Feishu"

echo "== 5/6 start bridge =="
if command -v systemctl >/dev/null 2>&1; then
    bash "$DEST/bin/ensure-running.sh"
    systemctl is-active -q feishu-bridge.service && echo "bridge service active"
else
    echo "no systemd here; start the bridge manually:"
    echo "  $DEST/.venv/bin/python $DEST/bin/bridge.py"
fi

cat <<'EOF'
== 6/6 console checklist (manual, one time) ==
The app exists and the bridge is running, but confirm these in the
Feishu open platform console (https://open.feishu.cn), then publish:

  1. App features -> Bot: capability is ON.
  2. Events & callbacks -> subscribe im.message.receive_v1 with the
     receive mode set to long connection (not webhook).
  3. Permissions: im:message and im:message:send_as_bot are granted.
  4. Create a version and publish it.

Then open the bot in Feishu (the scan success page has an "open app"
button that drops you straight into the bot DM) and send it a message.
Expect a reply within ~1 minute. If the DM gets no reply, check first:
are you messaging the bot's real display name (it is often NOT the
app name you typed), and is the app actually published and installed?
Then check logs:
  journalctl -u feishu-bridge.service --since "10 minutes ago"

== Hook wiring (for your agent runtime) ==
Register the two hooks from hooks/ in your runtime so an agent answers
each inbox message and the bridge is auto-restarted when it dies:
  - feishu-inbox.sh          (poll ~20s, wake an agent per message)
  - feishu-bridge-health.sh  (poll ~10m, wake only when bridge is down)
Prompt text for the inbox worker is in hooks/feishu-inbox.json.
Paths inside the hook scripts assume the bridge lives at
~/workspace/custom-connectors/custom.feishu; adjust if you installed
elsewhere.

Done. See README.md "Pitfalls" before you blame the bridge.
EOF
