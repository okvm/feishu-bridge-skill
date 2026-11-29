# Feishu bridge: how the pieces fit

Goal: the user chats with Muse from Feishu. The user messages the Feishu
bot, an agent answers, and the answer goes back to Feishu.

## Parts

1. `bin/bridge.py` (systemd service `feishu-bridge.service`)
   Holds the WebSocket long connection via `lark-oapi`. Inbound text
   messages become `state/inbox/<message_id>.json`. Replies written to
   `state/outbox/<message_id>.json` are sent to Feishu, then moved to
   `state/sent/`. Failures go to `state/failed/` with the error.
   Every inbound and outbound message is appended to
   `state/history/<chat_id>.jsonl` as `{"ts", "role", "text"}`.
   A polling thread (`poll_loop`, every 60s) re-lists recent
   messages for each chat with a history file and queues any user
   message from the last 24h that has no later app reply and is
   not already in `inbox/` or `done/` — this recovers messages sent
   while the WebSocket was down, which Feishu never redelivers.
   Same filters as the live path (allowlist, group @mention rule
   via `state/chat_meta.json`, learned from events). Text and
   attachments alike.
   Attachments (image, file, video/media, audio, post) are received
   as well as text: the content is parsed (image_key / file_key /
   file_name / post body + embedded images) and downloaded over
   plain REST with a tenant_access_token (cached, refreshed 300s
   before expiry) to `state/incoming_attachments/<message_id>/`.
   The inbox record lists them under `attachments` and any failure
   under `attachment_errors`. The poller checks `inbox/`/`done/`
   before downloading, so it never re-downloads a handled message.
   Outbound attachments ride in the outbox file as
   `attachments: [{"type": "file"|"image"|"video", "path": ...}]`;
   the bridge sends the text first, then uploads each attachment
   over REST (images POST `/open-apis/im/v1/images`, files POST
   `/open-apis/im/v1/files`) and sends it with POST
   `/open-apis/im/v1/messages`. mp4 video must be sent as msg_type
   `media`, not `file` (Feishu rejects the latter with 230055).
   Attachments never go through the SDK; only text does.

2. Hook `feishu-inbox` (`~/hooks/scripts/feishu-inbox.sh`, poll 20s)
   Wakes one agent per unclaimed inbox file. Claims are atomic
   `mkdir` locks under `~/hooks/state/feishu-inbox/locks/`. Locks older
   than 10 minutes are treated as stale and reclaimed. Inbox files
   older than 2 hours are skipped and logged as expired.

3. Worker agent (woken by the hook)
   Reads the inbox file and the last 20 lines of the chat history,
   answers as Muse in the user's language, writes
   `state/outbox/<message_id>.json` (`{"chat_id", "text"}`), appends the
   reply to the history, moves the inbox file to `state/done/`, and
   removes its lock. The reply goes to Feishu only. The worker must
   not ask the main agent to message the user in the main chat about a
   routine Feishu reply. If `state/sent/<message_id>.json` already
   exists, the message was already answered: move the inbox file to
   `state/done/`, remove the lock, and stop. When the inbox record has
   `attachments`, the worker reads the downloaded files under
   `state/incoming_attachments/<message_id>/` (images directly,
   video via ffmpeg frame extraction, files by content) and answers
   about what they show; a reply may itself carry `attachments`
   (absolute local paths, `type` file/image/video).

4. Health hook `feishu-bridge-health`
   (`~/hooks/scripts/feishu-bridge-health.sh`, poll 10m)
   Checks that the unit file exists and the service is active. Silent
   while healthy (no agent run, no token cost). Wakes one agent only
   when the bridge is down; the agent runs `bin/ensure-running.sh`,
   which reinstalls the unit file when `/etc` was reset by a VM
   replacement and starts the service. Wakes are deduped to at most
   one per 30 minutes for a sustained outage. This replaced the
   former 10-minute watchdog cron on 2026-11-12: the user rarely
   uses Feishu, so polling must not wake an agent every 10 minutes.

## Wiring checklist (run once, after credentials exist)

- `config.json` has the real `app_id`. `credentials.json` is mode 0600.
- `bash bin/ensure-running.sh`, then `systemctl status feishu-bridge.service`.
- Register the hook with `hooks.add` (id `feishu-inbox`, script
  `~/hooks/scripts/feishu-inbox.sh`, poll 20s, prompt from the worker
  paragraph above with absolute paths). `hooks.dry_run`, then
  `hooks.enable`.
- Register the health hook with `hooks.add` (id
  `feishu-bridge-health`, script
  `~/hooks/scripts/feishu-bridge-health.sh`, poll 10m, prompt: run
  `ensure-running.sh` and report only when the bridge was down and
  had to be restarted). `hooks.dry_run`, then `hooks.enable`.
- Send a test DM to the bot. Expect an inbox file, a hook wake, an
  outbox file, and the reply in Feishu within about a minute.

## Credential storage

The Secure Vault API access flow declines Feishu: the provider needs
two distinct secrets per request and a connector deposits exactly one.
The App Secret therefore lives in `credentials.json` (mode 0600) in
this directory, only after the user explicitly agrees. Never copy the
secret anywhere else. Rotate it in the Feishu console if it is ever
exposed, then update the file and restart the service.

## Operations

- Logs: `journalctl -u feishu-bridge.service --since "1 hour ago"`.
- Restart: `systemctl restart feishu-bridge.service`.
- Stop: `systemctl stop feishu-bridge.service` and `hooks.disable`
  with ids `feishu-inbox` and `feishu-bridge-health` (otherwise the
  health hook will wake an agent to restart it).
- Queue inspection: list `state/inbox/`, `state/outbox/`,
  `state/failed/` for stuck work. Downloaded attachments live in
  `state/incoming_attachments/<message_id>/`.

## Limits

- Images, files, video, audio and rich text are supported both ways (see part 1). No cards or reactions yet.
- Group chats need `bot_open_id` in `config.json` and an @mention.
- The bridge does not verify the sender beyond `allowed_sender_open_ids`
  when that list is set. Keep the list set to the user's open_id once
  it is known.
- Messages sent while the bridge is down used to be lost (Feishu does
  not redeliver WebSocket events). Since 2026-11-14 the polling
  thread recovers them within ~60s of the bridge coming back, for
  chats with a history file. The 2-hour inbox expiry in the inbox
  hook still applies, so a message missed for over 2 hours is
  skipped, not answered late.
