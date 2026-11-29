---
name: feishu-bridge
description: Install a Feishu <-> agent bridge so a user can chat with their AI agent from Feishu. Use when the user asks to set up Feishu messaging, connect an agent to Feishu, install the Feishu bridge, or fix a Feishu bot that does not reply.
---

# Feishu Bridge Skill

Give an agent a Feishu bot so the user can DM it from Feishu and get
answers back. One script installs everything; one QR-code scan creates
the app and saves its credentials. No IDs are typed by hand.

## How it works

```
Feishu user DM ──> bot (WebSocket long connection, lark-oapi)
  ──> bridge.py writes state/inbox/<message_id>.json
  ──> inbox hook wakes an agent, agent replies to state/outbox/<message_id>.json
  ──> bridge.py sends the reply to Feishu, moves it to state/sent/
```

`bridge.py` also runs a 60-second polling thread that re-lists recent
messages per known chat and queues anything missed while the bridge
was down (Feishu never redelivers WebSocket events). A health hook
reinstalls the systemd unit and restarts the bridge when the sandbox
or VM wipes `/etc`.

Attachments work both ways: incoming images, files, video, audio and
rich text are downloaded to `state/incoming_attachments/<message_id>/`
and listed in the inbox record, so the replying agent can see them;
a reply may carry `attachments` in its outbox file and the bridge
sends them after the text. Attachments go over plain REST with a
tenant token, never through the SDK — and mp4 video must be sent as
`media`, not `file` (Feishu error 230055).

## Install (one command)

```bash
git clone https://github.com/<owner>/feishu-bridge-skill.git
cd feishu-bridge-skill && bash install.sh
```

`install.sh` copies the bridge to
`~/workspace/custom-connectors/custom.feishu`, creates a venv, installs
`lark-oapi==1.6.1`, `websockets==17.4` and `qrcode[pil]`, creates the
Feishu app by QR scan (see below), verifies the credentials against
Feishu's token endpoint, and starts the systemd service.
Credentials are written to `config.json` (app_id) and
`credentials.json` (app_secret, mode 0600). Never print the secret,
never commit it, never copy it anywhere else.

### Create the Feishu app by QR scan (official scan-to-create flow)

`install.sh` runs `bridge/bin/register_app.py`, which calls
`lark.register_app` from the official SDK. The script renders the
verification URL as a QR image and prints its path. Show that image
to the user one to one; the user scans it with the Feishu mobile app
and confirms on the page. The app is created with the bridge's scopes
and events pre-filled, and the script writes `config.json` and
`credentials.json` itself. It also records the scanning user's open_id
in `allowed_sender_open_ids`, so the bridge only answers that user.
The QR code is single-use and expires (3600 seconds in practice);
re-run the script for a fresh one. Never forward the QR image or the
verification URL to anyone else.

The scan flow only creates a new app. It cannot bind an existing app
unless the SDK supports `--app-id` (lark-oapi 1.8.0+, see the SDK
version pitfall below). If the company forbids scan creation, the
installer falls back to manual entry: create the app in the console,
copy the App ID and App Secret, and type them when prompted (or set
`FEISHU_APP_ID` / `FEISHU_APP_SECRET` beforehand).

### After install.sh: console checklist (manual, one time)

The scan flow cannot set the event receive mode, so confirm these in
the developer console, then publish a version:

1. App features -> Bot: capability is ON.
2. Events & callbacks -> `im.message.receive_v1` subscribed, receive
   mode set to **long connection** (not webhook).
3. Permissions: `im:message` and `im:message:send_as_bot` granted.
4. Create a version and publish it.

Then open the bot in Feishu (the scan success page has an "open app"
button that drops you straight into the bot DM) and send it a message.
Expect a reply within ~1 minute.

## Hook wiring

Register both hooks in the agent runtime (scripts in `hooks/`):

- `feishu-inbox` — poll `state/inbox/` every ~20s, wake one agent per
  unclaimed message. Claims are atomic `mkdir` locks; locks older than
  10 minutes are stale and reclaimed; inbox files older than 2 hours
  are expired and skipped, never answered late. Worker prompt is in
  `hooks/feishu-inbox.json`: read the inbox file + last 20 lines of
  `state/history/<chat_id>.jsonl`, answer as the user's assistant,
  write `state/outbox/<message_id>.json` atomically
  (`{"chat_id": ..., "text": ...}`), append the reply to history, move
  the inbox file to `state/done/`, remove the lock. If
  `state/sent/<message_id>.json` already exists, the message was
  already answered: move to `done/`, remove the lock, stop. Never
  report a routine Feishu reply in the main chat.
- `feishu-bridge-health` — poll every ~10m, stay silent while healthy
  (no agent run, no token cost), wake one agent only when the unit file
  is missing or the service is down. The agent runs
  `bin/ensure-running.sh`. Dedup wakes to at most one per 30 minutes
  for a sustained outage.

## Pitfalls — all learned the hard way, do not skip

The full catalog with dates and evidence is in
[references/pitfalls.md](references/pitfalls.md). The short version:

1. **Sandbox/VM replacement wipes `/etc`.** The systemd unit file
   disappears and the bridge dies silently. This is the #1 outage
   cause (185 recoveries on the reference install by 2026-11-26). Fix: the health
   hook reinstalls the unit and restarts the service; `ensure-running.sh`
   is idempotent, run it on every recovery.
2. **Feishu never redelivers WebSocket events.** Any message sent
   while the bridge is down is lost unless the polling thread recovers
   it. The poller only covers chats with a history file and only the
   last 24h; the inbox hook still expires messages older than 2 hours,
   so a message missed for over 2 hours is gone for good.
3. **The bot's display name is not the app name.** On the reference
   install the bot shows as `MAC-muse`, not `Muse`. Users will DM the
   wrong conversation and report "no reply" while the bridge is
   healthy. Always check which conversation they are writing in
   before assuming an outage, and tell them the real display name
   up front.
4. **App Secret cannot use the Secure Vault one-secret flow.**
   Feishu needs two secrets (App ID + App Secret) per request and the
   vault flow deposits exactly one. The secret lives in
   `credentials.json` (0600) only after the user explicitly agrees.
   If it is ever exposed, rotate it in the console, update the file,
   restart the service.
5. **Egress proxy credentials rotate on sandbox replacement.**
   `ensure-running.sh` regenerates `proxy.env` from the live
   environment on every run — never hand-edit it, never print it. On a
   plain server with no proxy the bridge runs without it (the unit
   file marks `proxy.env` optional); the original script refused to
   start without proxy vars, this repo's version does not.
6. **Only text messages are supported.** Images, files, cards,
   reactions are ignored. Group chats need `bot_open_id` in
   `config.json` and an @mention (`group_mention_only: true`).
7. **Duplicate replies.** The inbox hook and the worker both guard
   with `state/sent/<message_id>.json`. Never answer a message whose
   sent-marker exists, and never write the outbox file non-atomically
   (temp file + rename).
8. **Hook registration is runtime-specific.** This repo ships the
   scripts and the worker prompt; the agent installing it must map
   them onto its own hook/scheduler system — there is no universal
   `hooks.add`.
9. **Pin the dependencies.** `lark-oapi==1.6.1`,
   `websockets==17.4`. `websockets` v13 has no proxy support and
   `lark-oapi` only uses `connect/recv/send/close`, so v17 works; do
   not float the versions.
10. **Do not upgrade the SDK for the daemon.** `lark-oapi` 1.8.0 and
    1.9.0 add `addons` / `app_preset` / `create_only` / `app_id` to
    `register_app`, but their WebSocket client forces `proxy=None`,
    which disables the egress proxy and breaks the long connection in
    a proxied sandbox. 1.6.1 leaves the proxy alone, so `websockets`
    discovers it from the environment. `register_app.py` detects
    which parameters the installed SDK supports and only passes the
    extras when they exist, so it runs on both; the daemon stays on
    1.6.1.

## Verify

1. `systemctl status feishu-bridge.service` — active.
2. DM the bot in Feishu — reply within ~1 minute.
3. `journalctl -u feishu-bridge.service --since "10 minutes ago"` —
   no errors; look for the inbox/outbox flow in `state/`.
4. Kill the service, wait for the health hook (≤10 min) — it must come
   back on its own.

## Available connectors

- [Feishu (Lark)](~/workspace/custom-connectors/custom.feishu/CONNECTOR.md) for the bridge daemon, the send helper, and the credential rules.
- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.
- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.

## Websites

- [Create an app in one click (Python)](https://open.feishu.cn/document/mcp_open_tools/scan-to-create-an-app-in-one-click) for the official scan-to-create flow. Carry the QR callback shape, the addons table, and the return fields into the helper script.
- [Feishu Open Platform](https://open.feishu.cn/) for the console checks after scan creation. Verify bot capability, the long connection receive mode, scopes, and the published version there.

## Files

- `bridge/bin/bridge.py` — WebSocket daemon + polling recovery thread
- `bridge/bin/send.py` — send one message manually
- `bridge/bin/ensure-running.sh` — install/refresh unit, restart bridge
- `bridge/bin/register_app.py` — create the app by QR scan, write credentials
- `bridge/feishu-bridge.service` — systemd unit
- `bridge/requirements.txt`, `bridge/config.example.json`
- `hooks/feishu-inbox.sh`, `hooks/feishu-bridge-health.sh`,
  `hooks/feishu-inbox.json` — hook scripts + worker prompt
- `bridge/BRIDGE.md`, `bridge/CONNECTOR.md` — full internals reference
- `references/pitfalls.md` — the full gotcha catalog with dates
