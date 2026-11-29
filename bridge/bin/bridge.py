#!/usr/bin/env python3
"""Feishu <-> Muse bridge daemon.

Receives Feishu messages over the official SDK's WebSocket long connection
and drops them into state/inbox/ as JSON files. A hook wakes an agent for
each message; the agent writes its reply to state/outbox/ and this daemon
sends it back to Feishu.

Credentials: config.json holds the non-secret app_id; credentials.json
(mode 0600) holds app_secret. The daemon refuses to start if
credentials.json is readable by anyone but its owner.

Queue protocol (see BRIDGE.md for the full picture):
  state/inbox/<message_id>.json   inbound, written atomically, deduped
  state/outbox/<message_id>.json  reply payloads {chat_id, text}
  state/sent/<message_id>.json    delivered replies
  state/failed/<message_id>.json  replies that failed to send
  state/done/<message_id>.json    inbound messages already handled
  state/history/<chat_id>.jsonl   per-chat transcript (user + assistant)
  state/chat_meta.json            chat_id -> chat_type, learned from events

The WebSocket long connection drops events sent while the process is down
(sandbox/VM replacement wipes /etc and kills the daemon; Feishu does not
redeliver). A polling thread therefore re-lists recent messages per known
chat every minute and queues any user text message that has no later app
reply and is not already queued/handled. Same dedup, same inbox path.
"""

import json
import logging
import os
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1.model.create_message_request import CreateMessageRequest
from lark_oapi.api.im.v1.model.create_message_request_body import CreateMessageRequestBody
from lark_oapi.api.im.v1.model.list_message_request import ListMessageRequest
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

BASE = Path(__file__).resolve().parent.parent
STATE = BASE / "state"
for _d in ("inbox", "outbox", "sent", "failed", "done", "history", "locks"):
    (STATE / _d).mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("feishu-bridge")

CONFIG: dict = {}
MAX_CHUNK = 3500
POLL_INTERVAL = 60
POLL_WINDOW_SECS = 24 * 3600
POLL_PAGE_SIZE = 50


def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)


def load_config() -> tuple[dict, str]:
    cfg_path = BASE / "config.json"
    cred_path = BASE / "credentials.json"
    if not cfg_path.exists():
        raise SystemExit(f"missing {cfg_path}; copy config.example.json and fill in app_id")
    if not cred_path.exists():
        raise SystemExit(f"missing {cred_path}; see BRIDGE.md for credential setup")
    mode = stat.S_IMODE(os.stat(cred_path).st_mode)
    if mode & 0o077:
        raise SystemExit(f"refusing to start: {cred_path} is too open (mode {oct(mode)}); chmod 600 it")
    cfg = json.loads(cfg_path.read_text())
    secret = json.loads(cred_path.read_text())["app_secret"]
    if not cfg.get("app_id") or not secret:
        raise SystemExit("app_id / app_secret must both be set")
    return cfg, secret


def atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def append_history(chat_id: str, role: str, text: str) -> None:
    line = json.dumps(
        {"ts": int(time.time()), "role": role, "text": text}, ensure_ascii=False
    )
    with open(STATE / "history" / f"{_safe_name(chat_id)}.jsonl", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def enqueue(message_id: str, chat_id: str, chat_type: str, sender_open_id,
            sender_type: str, text: str, create_time) -> bool:
    """Queue one inbound message for the reply hook. Deduped by message_id."""
    inbox_path = STATE / "inbox" / f"{message_id}.json"
    if inbox_path.exists() or (STATE / "done" / f"{message_id}.json").exists():
        return False  # redelivery; already queued/handled
    record = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "sender_open_id": sender_open_id,
        "sender_type": sender_type,
        "text": text,
        "create_time": create_time,
        "received_at": int(time.time()),
    }
    atomic_write(inbox_path, record)
    append_history(chat_id, "user", text)
    return True


def record_chat_meta(chat_id: str, chat_type: str) -> None:
    """Remember each chat's type so the poller can apply the group rule."""
    try:
        meta_path = STATE / "chat_meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        if meta.get(chat_id) != chat_type:
            meta[chat_id] = chat_type
            atomic_write(meta_path, meta)
    except Exception:  # noqa: BLE001 - meta is best-effort, never break delivery
        pass


def on_message(data: P2ImMessageReceiveV1) -> None:
    try:
        ev = data.event
        msg, sender = ev.message, ev.sender
    except AttributeError:
        log.warning("malformed event payload")
        return
    record_chat_meta(msg.chat_id, msg.chat_type)
    if sender is not None and sender.sender_type == "app":
        return  # our own messages echoed back
    if msg.message_type != "text":
        log.info("skip non-text message %s type=%s", msg.message_id, msg.message_type)
        return
    try:
        text = json.loads(msg.content or "{}").get("text", "")
    except (json.JSONDecodeError, TypeError):
        text = msg.content or ""
    text = (text or "").strip()
    if not text:
        return
    sender_open_id = None
    if sender is not None and sender.sender_id is not None:
        sender_open_id = sender.sender_id.open_id
    allow = CONFIG.get("allowed_sender_open_ids") or []
    if allow and sender_open_id not in allow:
        log.info("skip sender %s not in allowlist", sender_open_id)
        return
    if msg.chat_type != "p2p":
        bot_open_id = CONFIG.get("bot_open_id") or ""
        mentioned = False
        for m in msg.mentions or []:
            mid = m.id.open_id if m.id is not None else None
            if mid and mid == bot_open_id:
                mentioned = True
                break
        if not mentioned:
            log.info("skip group message %s without bot mention", msg.message_id)
            return
    if enqueue(
        msg.message_id,
        msg.chat_id,
        msg.chat_type,
        sender_open_id,
        sender.sender_type if sender else None,
        text,
        msg.create_time,
    ):
        log.info("queued message %s from %s in %s", msg.message_id, sender_open_id, msg.chat_id)


def _chunks(text: str) -> list[str]:
    if len(text) <= MAX_CHUNK:
        return [text]
    parts, rest = [], text
    while len(rest) > MAX_CHUNK:
        cut = rest.rfind("\n", 0, MAX_CHUNK)
        if cut <= 0:
            cut = MAX_CHUNK
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        parts.append(rest)
    return parts


def send_text(client, chat_id: str, text: str, uuid_seed: str) -> tuple[bool, str]:
    for i, chunk in enumerate(_chunks(text)):
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": chunk}, ensure_ascii=False))
                .uuid(str(uuid.uuid5(uuid.NAMESPACE_URL, f"feishu-bridge:{uuid_seed}:{i}")))
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.create(req)
        ok = bool(getattr(resp, "success", lambda: resp.code == 0)())
        if not ok:
            return False, f"code={getattr(resp, 'code', '?')} msg={getattr(resp, 'msg', '?')}"
    return True, "ok"


def _poll_text(msg) -> str:
    try:
        content = msg.body.content if msg.body is not None else ""
        return (json.loads(content or "{}").get("text", "") or "").strip()
    except (json.JSONDecodeError, TypeError, AttributeError):
        return ""


def _poll_sender_open_id(sender):
    if sender is None:
        return None
    if getattr(sender, "id_type", None) == "open_id":
        return getattr(sender, "id", None)
    return None


def _poll_mentioned(msg) -> bool:
    bot_open_id = CONFIG.get("bot_open_id") or ""
    if not bot_open_id:
        return False
    for m in msg.mentions or []:
        mid_obj = getattr(m, "id", None)
        if isinstance(mid_obj, str):
            mid = mid_obj
        elif mid_obj is not None:
            mid = getattr(mid_obj, "open_id", None)
        else:
            mid = None
        if mid and mid == bot_open_id:
            return True
    return False


def poll_once(client) -> None:
    """Catch messages the WebSocket missed: re-list each known chat and
    queue user text messages with no later app reply. Same filters and
    dedup as the live event path; never queues anything already handled."""
    meta_path = STATE / "chat_meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        meta = {}
    now = int(time.time())
    allow = CONFIG.get("allowed_sender_open_ids") or []
    for hist in sorted((STATE / "history").glob("*.jsonl")):
        chat_id = hist.stem
        try:
            req = (
                ListMessageRequest.builder()
                .container_id_type("chat")
                .container_id(chat_id)
                .page_size(POLL_PAGE_SIZE)
                .build()
            )
            resp = client.im.v1.message.list(req)
        except Exception as exc:  # noqa: BLE001 - log and move to next chat
            log.error("poll list failed for %s: %s", chat_id, exc)
            continue
        ok = bool(getattr(resp, "success", lambda: resp.code == 0)())
        if not ok or resp.data is None:
            log.error(
                "poll list failed for %s: code=%s msg=%s",
                chat_id, getattr(resp, "code", "?"), getattr(resp, "msg", "?"),
            )
            continue
        items = sorted(resp.data.items or [], key=lambda m: int(m.create_time or 0))
        app_times = [
            int(m.create_time or 0)
            for m in items
            if m.sender is not None and m.sender.sender_type == "app"
        ]
        chat_type = meta.get(chat_id, "p2p")
        for m in items:
            try:
                ct = int(m.create_time or 0)
            except (TypeError, ValueError):
                continue
            if now - ct // 1000 > POLL_WINDOW_SECS:
                continue
            if m.sender is None or m.sender.sender_type != "user":
                continue
            if m.msg_type != "text":
                continue
            text = _poll_text(m)
            if not text:
                continue
            if any(at > ct for at in app_times):
                continue
            sender_open_id = _poll_sender_open_id(m.sender)
            if allow and sender_open_id not in allow:
                continue
            if chat_type != "p2p" and not _poll_mentioned(m):
                continue
            if enqueue(m.message_id, chat_id, chat_type, sender_open_id, "user", text, str(ct)):
                log.info("poll queued missed message %s in %s", m.message_id, chat_id)


def poll_loop(client) -> None:
    log.info(
        "poll loop started (interval %ss, window %sh)", POLL_INTERVAL, POLL_WINDOW_SECS // 3600
    )
    while True:
        try:
            poll_once(client)
        except Exception as exc:  # noqa: BLE001 - never kill the poll thread
            log.exception("poll loop error: %s", exc)
        time.sleep(POLL_INTERVAL)


def sender_loop(client) -> None:
    while True:
        try:
            for path in sorted((STATE / "outbox").glob("*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    ok, detail = send_text(
                        client, payload["chat_id"], payload["text"], path.stem
                    )
                except Exception as exc:  # noqa: BLE001 - move to failed, keep looping
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                dest = STATE / ("sent" if ok else "failed") / path.name
                if not ok:
                    payload["error"] = detail
                    atomic_write(dest, payload)
                else:
                    os.replace(path, dest)
                    append_history(payload["chat_id"], "assistant", payload["text"])
                    log.info("sent reply for %s", path.stem)
                if not ok:
                    path.unlink(missing_ok=True)
                    log.error("failed to send %s: %s", path.stem, detail)
        except Exception as exc:  # noqa: BLE001 - never kill the sender thread
            log.exception("sender loop error: %s", exc)
        time.sleep(2)


def main() -> None:
    global CONFIG
    CONFIG, secret = load_config()
    domain = CONFIG.get("domain", "https://open.feishu.cn")
    client = (
        lark.Client.builder()
        .app_id(CONFIG["app_id"])
        .app_secret(secret)
        .domain(domain)
        .log_level(lark.LogLevel.INFO)
        .build()
    )
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )
    threading.Thread(target=sender_loop, args=(client,), daemon=True, name="sender").start()
    threading.Thread(target=poll_loop, args=(client,), daemon=True, name="poll").start()
    log.info("bridge starting, app_id=%s domain=%s", CONFIG["app_id"], domain)
    ws_client = lark.ws.Client(
        CONFIG["app_id"],
        secret,
        event_handler=handler,
        domain=domain,
        auto_reconnect=True,
    )
    ws_client.start()  # blocks until the process ends


if __name__ == "__main__":
    main()
