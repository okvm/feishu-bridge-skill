#!/usr/bin/env python3
"""Send one text message through the Feishu bot (agent helper / smoke test).

Usage:
    send.py --chat-id oc_xxx --text "hello"
    send.py --receive-id-type open_id --chat-id ou_xxx --text "hello"

Reads config.json + credentials.json from the connector directory, same as
the bridge daemon. Prints a JSON result on stdout.
"""

import argparse
import json
import os
import stat
import sys
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat-id", required=True, help="receive_id (chat_id or open_id)")
    ap.add_argument("--text", required=True)
    ap.add_argument("--receive-id-type", default="chat_id", choices=["chat_id", "open_id"])
    args = ap.parse_args()

    cfg = json.loads((BASE / "config.json").read_text())
    cred_path = BASE / "credentials.json"
    if stat.S_IMODE(os.stat(cred_path).st_mode) & 0o077:
        print(json.dumps({"ok": False, "error": "credentials.json is too open (chmod 600)"}))
        return 2
    secret = json.loads(cred_path.read_text())["app_secret"]

    import lark_oapi as lark
    from lark_oapi.api.im.v1.model.create_message_request import CreateMessageRequest
    from lark_oapi.api.im.v1.model.create_message_request_body import CreateMessageRequestBody

    client = (
        lark.Client.builder()
        .app_id(cfg["app_id"])
        .app_secret(secret)
        .domain(cfg.get("domain", "https://open.feishu.cn"))
        .build()
    )
    req = (
        CreateMessageRequest.builder()
        .receive_id_type(args.receive_id_type)
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(args.chat_id)
            .msg_type("text")
            .content(json.dumps({"text": args.text}, ensure_ascii=False))
            .uuid(str(uuid.uuid4()))
            .build()
        )
        .build()
    )
    resp = client.im.v1.message.create(req)
    ok = bool(getattr(resp, "success", lambda: resp.code == 0)())
    out = {"ok": ok, "code": getattr(resp, "code", None), "msg": getattr(resp, "msg", None)}
    if ok and getattr(resp, "data", None) is not None:
        out["message_id"] = getattr(resp.data, "message_id", None)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
