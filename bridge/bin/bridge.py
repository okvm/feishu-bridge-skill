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
chat every minute and queues any user message that has no later app reply
and is not already queued/handled. Same dedup, same inbox path.

Attachments: images, files, videos (media), audio and rich-text (post)
messages are received too, not just text. Their content is parsed out of
the event (image_key / file_key / file_name / post body + embedded
images) and downloaded over plain REST with a tenant_access_token
(POST /open-apis/auth/v3/tenant_access_token/internal, cached until
300s before expiry) to state/incoming_attachments/<message_id>/; the
inbox record lists them under `attachments` (and any failure under
`attachment_errors`). Outbound attachments ride in the outbox file as
`attachments: [{"type": "file"|"image"|"video", "path": ...}]`: the
bridge sends the text first, then uploads each attachment over REST
(images POST /open-apis/im/v1/images, files POST /open-apis/im/v1/files)
and sends it with POST /open-apis/im/v1/messages. mp4 video must be
sent as msg_type "media", not "file" (Feishu rejects the latter with
230055). Attachments never go through the SDK; only text does.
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

import requests
import lark_oapi as lark
from lark_oapi.api.im.v1.model.create_message_request import CreateMessageRequest
from lark_oapi.api.im.v1.model.create_message_request_body import CreateMessageRequestBody
from lark_oapi.api.im.v1.model.list_message_request import ListMessageRequest
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

BASE = Path(__file__).resolve().parent.parent
STATE = BASE / "state"
ATTACH_DIR = STATE / "incoming_attachments"
for _d in ("inbox", "outbox", "sent", "failed", "done", "history", "locks"):
    (STATE / _d).mkdir(parents=True, exist_ok=True)
ATTACH_DIR.mkdir(parents=True, exist_ok=True)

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

# REST calls (attachments) bypass the SDK: they use a tenant_access_token
# and plain requests, which picks up the egress proxy and CA bundle from
# the environment (HTTP(S)_PROXY, REQUESTS_CA_BUNDLE) like the SDK does.
DOMAIN = "https://open.feishu.cn"
SECRET = ""
SESSION = requests.Session()
_TOKEN = {"token": None, "expires_at": 0.0}
_TOKEN_LOCK = threading.Lock()

# file_type for POST /open-apis/im/v1/files, by extension. Anything not
# listed uploads as "stream".
FILE_TYPE_BY_EXT = {
    ".mp4": "mp4",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
    ".opus": "opus",
}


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


def already_queued(message_id: str) -> bool:
    return (STATE / "inbox" / f"{message_id}.json").exists() or (
        STATE / "done" / f"{message_id}.json"
    ).exists()


def enqueue(message_id: str, chat_id: str, chat_type: str, sender_open_id,
            sender_type: str, text: str, create_time,
            attachments=None, attachment_errors=None) -> bool:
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
        "attachments": attachments or [],
        "attachment_errors": attachment_errors or [],
    }
    atomic_write(inbox_path, record)
    if text:
        hist_text = text
    elif attachments:
        names = [a.get("file_name") or a.get("type", "?") for a in attachments]
        hist_text = "[附件：" + "、".join(names) + "]"
    elif attachment_errors:
        hist_text = "[附件下载失败]"
    else:
        hist_text = ""
    append_history(chat_id, "user", hist_text)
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


def tenant_access_token() -> str:
    """Tenant token for the REST attachment APIs. Cached in memory and
    refreshed 300s before expiry; the secret never leaves this process."""
    with _TOKEN_LOCK:
        now = time.time()
        if _TOKEN["token"] and now < _TOKEN["expires_at"] - 300:
            return _TOKEN["token"]
        resp = SESSION.post(
            f"{DOMAIN}/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": CONFIG["app_id"], "app_secret": SECRET},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(
                f"tenant token failed: code={data.get('code')} msg={data.get('msg')}"
            )
        _TOKEN["token"] = data["tenant_access_token"]
        _TOKEN["expires_at"] = now + int(data.get("expire", 7200))
        return _TOKEN["token"]


def _safe_filename(name: str, default: str) -> str:
    """Basename-only, extension kept, anything unsafe becomes '_'."""
    base = os.path.basename(name or "").strip() or default
    stem, dot, ext = base.rpartition(".")
    if not stem:  # name was only an extension, or had no dot
        stem, ext, dot = base, "", ""
    safe_stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in stem)
    safe_ext = "".join(c for c in ext if c.isalnum())
    if not safe_stem:
        safe_stem = "file"
    return safe_stem + ("." + safe_ext if dot and safe_ext else "")


def parse_message_content(msg_type: str, content: str) -> tuple[str, list[dict]]:
    """Split a message body into (text, resources). Resources are
    {"kind": "image"|"file", "key": <image_key|file_key>, "file_name": ...}.
    text: {"text"}. image: {"image_key"}. file/media/audio: {"file_key",
    "file_name"} (media may also carry a cover "image_key"). post:
    {"title", "content": [[{"tag": "text"|"md"|"a"|"img", ...}, ...]]} —
    text from the text-ish tags, images from the img tags."""
    try:
        data = json.loads(content or "{}")
    except (json.JSONDecodeError, TypeError):
        return content or "", []
    if not isinstance(data, dict):
        return content or "", []
    if msg_type == "text":
        return (data.get("text", "") or "").strip(), []
    if msg_type == "image":
        key = data.get("image_key")
        return "", ([{"kind": "image", "key": key, "file_name": None}] if key else [])
    if msg_type in ("file", "media", "audio"):
        resources = []
        if data.get("file_key"):
            resources.append(
                {"kind": "file", "key": data["file_key"], "file_name": data.get("file_name")}
            )
        if data.get("image_key"):
            resources.append({"kind": "image", "key": data["image_key"], "file_name": None})
        return "", resources
    if msg_type == "post":
        texts, resources = [], []
        for para in data.get("content") or []:
            for el in para or []:
                if not isinstance(el, dict):
                    continue
                tag = el.get("tag")
                if tag in ("text", "md", "a"):
                    texts.append(el.get("text", "") or "")
                elif tag == "img" and el.get("image_key"):
                    resources.append(
                        {"kind": "image", "key": el["image_key"], "file_name": None}
                    )
        title = data.get("title", "") or ""
        full = ((title + "\n") if title else "") + "".join(texts)
        return full.strip(), resources
    return "", []


def download_resource(message_id: str, resource: dict) -> dict:
    """Download one parsed resource to state/incoming_attachments/
    <message_id>/ and return its attachment record."""
    kind, key = resource["kind"], resource["key"]
    rtype = "image" if kind == "image" else "file"
    url = (
        f"{DOMAIN}/open-apis/im/v1/messages/{message_id}/resources/{key}"
        f"?type={rtype}"
    )
    resp = SESSION.get(
        url,
        headers={"Authorization": f"Bearer {tenant_access_token()}"},
        timeout=180,
        stream=True,
    )
    resp.raise_for_status()
    if "application/json" in resp.headers.get("Content-Type", ""):
        data = resp.json()
        raise RuntimeError(
            f"download failed: code={data.get('code')} msg={data.get('msg')}"
        )
    default_name = f"{kind}_{_safe_name(str(key))[:16]}" + (".jpg" if kind == "image" else "")
    fname = _safe_filename(resource.get("file_name") or "", default_name)
    dest_dir = ATTACH_DIR / _safe_name(message_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / fname
    n = 1
    while path.exists():
        stem, dot, ext = fname.rpartition(".")
        path = dest_dir / (f"{stem}_{n}" + ("." + ext if dot else ""))
        n += 1
    size = 0
    with open(path, "wb") as f:
        for chunk in resp.iter_content(65536):
            if chunk:
                f.write(chunk)
                size += len(chunk)
    return {"type": kind, "path": str(path), "file_name": fname, "size_bytes": size}


def collect_attachments(message_id: str, msg_type: str, content: str):
    """Parse a message body and download its resources. Returns
    (text, attachments, errors); a failed download never blocks the
    message itself — it is reported in `errors` instead."""
    text, resources = parse_message_content(msg_type, content or "")
    attachments, errors = [], []
    for r in resources:
        try:
            attachments.append(download_resource(message_id, r))
        except Exception as exc:  # noqa: BLE001 - per-resource failure only
            errors.append(
                {"key": r["key"], "kind": r["kind"], "error": f"{type(exc).__name__}: {exc}"}
            )
            log.warning("attachment download failed %s %s: %s", message_id, r["key"], exc)
    return text, attachments, errors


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
    if already_queued(msg.message_id):
        return  # redelivery; check before downloading anything
    text, attachments, errors = collect_attachments(
        msg.message_id, msg.message_type, msg.content or ""
    )
    if msg.message_type == "text":
        if not text:
            return
    elif not text and not attachments and not errors:
        log.info("skip message %s type=%s (no content)", msg.message_id, msg.message_type)
        return
    if enqueue(
        msg.message_id,
        msg.chat_id,
        msg.chat_type,
        sender_open_id,
        sender.sender_type if sender else None,
        text,
        msg.create_time,
        attachments=attachments,
        attachment_errors=errors,
    ):
        log.info(
            "queued message %s from %s in %s (attachments=%d errors=%d)",
            msg.message_id, sender_open_id, msg.chat_id, len(attachments), len(errors),
        )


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
    queue user messages with no later app reply. Same filters and
    dedup as the live event path; never queues anything already handled.
    Text and attachments alike (see collect_attachments)."""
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
            if any(at > ct for at in app_times):
                continue
            if already_queued(m.message_id):
                continue  # check before downloading anything
            sender_open_id = _poll_sender_open_id(m.sender)
            if allow and sender_open_id not in allow:
                continue
            if chat_type != "p2p" and not _poll_mentioned(m):
                continue
            content = m.body.content if m.body is not None else ""
            text, attachments, errors = collect_attachments(
                m.message_id, m.msg_type, content
            )
            if m.msg_type == "text":
                if not text:
                    continue
            elif not text and not attachments and not errors:
                continue
            if enqueue(
                m.message_id, chat_id, chat_type, sender_open_id, "user", text, str(ct),
                attachments=attachments, attachment_errors=errors,
            ):
                log.info(
                    "poll queued missed message %s in %s (attachments=%d errors=%d)",
                    m.message_id, chat_id, len(attachments), len(errors),
                )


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


def _rest_json(method: str, path: str, timeout: int = 120, **kwargs) -> dict:
    """One REST call with the tenant token. Raises on HTTP or Feishu error."""
    url = f"{DOMAIN}{path}"
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Authorization"] = f"Bearer {tenant_access_token()}"
    resp = SESSION.request(method, url, headers=headers, timeout=timeout, **kwargs)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(
            f"REST {path} failed: code={data.get('code')} msg={data.get('msg')}"
        )
    return data.get("data") or {}


def upload_image(path: Path) -> str:
    """POST /open-apis/im/v1/images (image_type=message) -> image_key."""
    with open(path, "rb") as f:
        data = _rest_json(
            "POST",
            "/open-apis/im/v1/images",
            timeout=180,
            data={"image_type": "message"},
            files={"image": (path.name, f, "application/octet-stream")},
        )
    return data["image_key"]


def upload_file(path: Path) -> str:
    """POST /open-apis/im/v1/files -> file_key. file_type by extension,
    anything else as "stream"."""
    file_type = FILE_TYPE_BY_EXT.get(path.suffix.lower(), "stream")
    with open(path, "rb") as f:
        data = _rest_json(
            "POST",
            "/open-apis/im/v1/files",
            timeout=600,
            data={"file_type": file_type, "file_name": path.name},
            files={"file": (path.name, f, "application/octet-stream")},
        )
    return data["file_key"]


def send_attachment(chat_id: str, att: dict, uuid_seed: str) -> None:
    """Upload one outbox attachment over REST and send it. type "image"
    -> msg_type image; "video" -> msg_type media (mp4 as "file" is
    rejected by Feishu with 230055); anything else -> msg_type file."""
    p = Path(att.get("path") or "")
    if not p.is_absolute():
        p = BASE / p
    if not p.exists():
        raise RuntimeError(f"attachment not found: {att.get('path')}")
    atype = att.get("type", "file")
    if atype == "image":
        msg_type, content = "image", {"image_key": upload_image(p)}
    elif atype == "video":
        msg_type, content = "media", {"file_key": upload_file(p)}
    else:
        msg_type, content = "file", {"file_key": upload_file(p)}
    _rest_json(
        "POST",
        "/open-apis/im/v1/messages",
        params={"receive_id_type": "chat_id"},
        json={
            "receive_id": chat_id,
            "msg_type": msg_type,
            "content": json.dumps(content, ensure_ascii=False),
            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"feishu-bridge:{uuid_seed}")),
        },
    )


def sender_loop(client) -> None:
    while True:
        try:
            for path in sorted((STATE / "outbox").glob("*.json")):
                payload = None
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    text = payload.get("text") or ""
                    if text:
                        ok, detail = send_text(
                            client, payload["chat_id"], text, path.stem
                        )
                    else:
                        ok, detail = True, "ok"
                    att_errors = []
                    if ok:
                        for i, att in enumerate(payload.get("attachments") or []):
                            try:
                                send_attachment(payload["chat_id"], att, f"{path.stem}:{i}")
                            except Exception as exc:  # noqa: BLE001 - per-attachment only
                                att_errors.append(
                                    {
                                        "path": att.get("path"),
                                        "type": att.get("type"),
                                        "error": f"{type(exc).__name__}: {exc}",
                                    }
                                )
                                log.error("attachment send failed %s: %s", path.stem, exc)
                        if att_errors:
                            ok, detail = False, f"attachments failed: {att_errors}"
                            payload["attachment_errors"] = att_errors
                            payload["text_sent"] = True
                except Exception as exc:  # noqa: BLE001 - move to failed, keep looping
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                if payload is None:
                    # unparseable outbox file: park the raw file in failed/
                    os.replace(path, STATE / "failed" / path.name)
                    log.error("failed to send %s: %s", path.stem, detail)
                    continue
                dest = STATE / ("sent" if ok else "failed") / path.name
                if not ok:
                    payload["error"] = detail
                    atomic_write(dest, payload)
                else:
                    os.replace(path, dest)
                    append_history(payload["chat_id"], "assistant", payload.get("text") or "")
                    log.info("sent reply for %s", path.stem)
                if not ok:
                    path.unlink(missing_ok=True)
                    log.error("failed to send %s: %s", path.stem, detail)
        except Exception as exc:  # noqa: BLE001 - never kill the sender thread
            log.exception("sender loop error: %s", exc)
        time.sleep(2)


def main() -> None:
    global CONFIG, DOMAIN, SECRET
    CONFIG, secret = load_config()
    SECRET = secret
    domain = CONFIG.get("domain", "https://open.feishu.cn")
    DOMAIN = domain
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
