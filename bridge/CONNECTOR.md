# Feishu (Lark)

- `custom.feishu` connects Muse to Feishu through the official `lark-oapi` Python SDK and the Feishu Open Platform API at `open.feishu.cn`. It receives messages over the SDK WebSocket long connection and sends messages through the `im/v1/messages` API.

- Feishu authenticates with two values, an App ID and an App Secret, exchanged for a tenant access token. The Secure Vault API access flow declines this multi-secret scheme, so no `custom.feishu` connection is registered and the scaffold script does not apply. The App Secret lives in `credentials.json` with mode 0600, only after the user explicitly agrees to that storage.

- Helpers live in `~/workspace/custom-connectors/custom.feishu/bin/`. `bridge.py` runs the WebSocket daemon that queues inbound messages and sends queued replies. `send.py` sends one text message and prints a JSON result. `ensure-running.sh` installs the systemd unit and starts the bridge.

## Connect

- The user creates an enterprise self-built app at the Feishu Open Platform, enables the bot capability, opens the `im:message` and `im:message:send_as_bot` permissions, subscribes to `im.message.receive_v1` with the long connection mode, publishes a version, and installs the app to the enterprise.

- Copy `config.example.json` to `config.json` and set `app_id` to the App ID from the app page. The App ID is an identifier, not a secret.

- Create `credentials.json` with mode 0600 holding the App Secret, only after the user explicitly agrees to file storage. Never ask for the App Secret in chat before that agreement, and never repeat it in chat, memory, files, or logs.

```json
{
  "app_secret": "replaced by the real secret, never written here by hand in chat"
}
```

- Start the bridge with the helper script. It installs the unit file, reloads systemd, and starts the service.

```text
bash ~/workspace/custom-connectors/custom.feishu/bin/ensure-running.sh
```

- Prove access with a harmless send to a test chat only after the user names the chat. There is no read-only proof call in this connector, so the first real send is the proof. Untested live until credentials arrive.

```text
~/workspace/custom-connectors/custom.feishu/.venv/bin/python ~/workspace/custom-connectors/custom.feishu/bin/send.py --chat-id oc_xxx --text "bridge test"
```

## Credentials

- The App Secret lives in `credentials.json` with mode 0600 in the connector directory. The bridge and the send helper refuse to run when that file is readable by anyone but its owner.

- Never put the App Secret in this doc, a helper, a command argument, an environment variable, a log, memory, or chat. Never ask the user to paste it in chat except after they explicitly agree to file storage for this bridge.

- Keep redirects disabled on authenticated requests. The SDK handles token exchange internally and never logs the secret.

- On a 401 or 403, check the request first. Confirm that the App ID matches the app, that the App Secret is current, and that the bot capability and message permissions are published.

- Only when a request that carried a current credential is still rejected, ask the user to rotate the App Secret in the Feishu developer console and update `credentials.json`.

## Send a text message

- Send one text message to a chat or a user as the bot. This changes data in Feishu.

```text
~/workspace/custom-connectors/custom.feishu/.venv/bin/python ~/workspace/custom-connectors/custom.feishu/bin/send.py --chat-id oc_xxx --text "hello"
```

- Inputs are the receive ID and the text. `--receive-id-type` accepts `chat_id` or `open_id` and defaults to `chat_id`. Output is JSON with `ok`, `code`, `msg`, and `message_id` on success.

## Receive messages

- The bridge daemon holds the WebSocket long connection and writes each inbound text message to `state/inbox/<message_id>.json`. It skips messages sent by the bot itself, skips non-text messages, and skips group messages that do not mention the bot unless `bot_open_id` is set in `config.json`.

- A hook polls the inbox and wakes an agent for each message. The agent writes its reply to `state/outbox/<message_id>.json` and the daemon sends it. See `BRIDGE.md` beside this file for the queue protocol, the hook wiring, and the health hook.

## Recover from errors

- `Failed to connect to bus` from a transient service means the unit context cannot reach systemd. Run `ensure-running.sh` from an agent shell instead, where systemd is reachable.

- `app_id / app_secret must both be set` means `config.json` or `credentials.json` is missing or empty. Fill in the missing file and restart the service.

- A message stuck in `state/outbox/` means the daemon is down or the send failed. Check the service with `systemctl status feishu-bridge.service` and read `state/failed/` for the provider error.

- After a failed or timed-out send, check the current state with a read before trying again, because the first request may have completed. Sends carry a deterministic UUID, so a retry of the same outbox file does not duplicate the message.

## Limits

- The bridge handles text messages only. Images, files, cards, and reactions are skipped and logged.

- Group chats only get replies when the bot is mentioned and `bot_open_id` is set in `config.json`. One to one chats always get replies.

- The bridge answers only senders listed in `allowed_sender_open_ids` when that list is non-empty. An empty list answers every sender who can message the bot.

- Live API calls are untested until the user supplies credentials. The SDK builder chains, the event handler registration, and the message create request were verified offline against `lark-oapi` 1.6.1.

## Related skills

- [Custom Connector Setup](/opt/muse/skills/custom-connector-setup/SKILL.md)

- Use `muse.skill_search` to find other skills and `muse.connector_search` to find other connectors.
