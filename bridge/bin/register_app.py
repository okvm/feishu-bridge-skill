#!/usr/bin/env python3
"""Create a Feishu bot app by QR scan (official scan-to-create flow).

Runs ``lark.register_app`` from the official ``lark-oapi`` SDK (needs
>= 1.5.5; this bridge pins 1.6.1). The SDK returns a verification URL;
this script renders it as a QR PNG the user scans with the Feishu
mobile app. Scanning opens the app-creation confirm page with the
bridge's scopes and events pre-filled. After the user confirms, the
SDK returns the App ID and App Secret.

On success the script writes ``config.json`` (app_id, plus the
scanning user's open_id into ``allowed_sender_open_ids`` when the
result carries it) and ``credentials.json`` (mode 0600, app_secret).
It prints the App ID only. It never prints the App Secret or the
verification URL. Show the QR PNG to the user in a 1:1 chat only;
never forward it, and re-run if it expires.

Usage:
    .venv/bin/python bin/register_app.py [--name Muse] [--timeout 300]
    .venv/bin/python bin/register_app.py --app-id cli_xxx  # update an existing app
"""

import argparse
import json
import os
import stat
import sys
import threading
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent

BRIDGE_ADDONS = {
    "scopes": {"tenant": ["im:message", "im:message:send_as_bot"]},
    "events": {"items": {"tenant": ["im.message.receive_v1"]}},
}


def render_qr(url: str, out_path: Path) -> bool:
    """Render the verification URL as a QR PNG. Returns False when the
    qrcode library is missing; the caller then falls back to the URL."""
    try:
        import qrcode
    except ImportError:
        return False
    img = qrcode.make(url)
    img.save(str(out_path))
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="Muse", help="pre-filled app name (user can edit it)")
    ap.add_argument("--desc", default="Personal assistant bot", help="pre-filled app description")
    ap.add_argument("--app-id", default="", help="existing app to update instead of creating one")
    ap.add_argument("--timeout", type=int, default=300, help="seconds to wait for the scan")
    ap.add_argument("--qr-out", default=str(BASE / "register-qr.png"), help="where to write the QR PNG")
    ap.add_argument("--force", action="store_true", help="overwrite existing config/credentials")
    args = ap.parse_args()

    cred_path = BASE / "credentials.json"
    cfg_path = BASE / "config.json"
    if not args.force and cred_path.exists() and cred_path.stat().st_size > 0:
        print("refusing: credentials.json already exists; back it up or pass --force", file=sys.stderr)
        return 2

    import inspect

    import lark_oapi as lark

    qr_out = Path(args.qr_out)
    state = {"qr_path": None, "expire_in": None}

    def on_qr(info):
        state["expire_in"] = info.get("expire_in")
        if render_qr(info["url"], qr_out):
            state["qr_path"] = str(qr_out)
            print(json.dumps({"qr_path": str(qr_out), "expire_in": info.get("expire_in")}, ensure_ascii=False))
        else:
            # No qrcode lib: hand the URL to the agent so it can render
            # the QR image itself. Never paste this URL into chat or a
            # group; show only the rendered QR image, 1:1, to the user.
            print(json.dumps({"qr_url": info["url"], "expire_in": info.get("expire_in"),
                              "note": "qrcode[pil] missing; render this URL as a QR image"}, ensure_ascii=False))
        sys.stdout.flush()

    def on_status(info):
        print(json.dumps({"status": info.get("status"), "interval": info.get("interval")}, ensure_ascii=False))
        sys.stdout.flush()

    cancel = threading.Event()
    timer = threading.Timer(args.timeout, cancel.set)
    timer.start()
    try:
        # lark-oapi 1.6.1 takes only the base parameters; 1.8.0+ also
        # accepts app_preset/addons/create_only/app_id. Pass the extras
        # only when this SDK supports them, so the helper works on both.
        supported = set(inspect.signature(lark.register_app).parameters)
        kwargs = {
            "on_qr_code": on_qr,
            "on_status_change": on_status,
        }
        if "app_preset" in supported:
            kwargs["app_preset"] = {"name": args.name, "desc": args.desc}
        if "addons" in supported:
            kwargs["addons"] = BRIDGE_ADDONS
        if args.app_id:
            if "app_id" in supported:
                kwargs["app_id"] = args.app_id
            else:
                print("this lark-oapi cannot update an existing app; use the console", file=sys.stderr)
                return 2
        elif "create_only" in supported:
            kwargs["create_only"] = True
        result = lark.register_app(cancel_event=cancel, **kwargs)
    except Exception as exc:  # noqa: BLE001 - report the SDK's typed errors plainly
        print(json.dumps({"ok": False, "error": type(exc).__name__, "detail": str(exc)}, ensure_ascii=False))
        return 1
    finally:
        timer.cancel()

    if cancel.is_set() and not result:
        print(json.dumps({"ok": False, "error": "timed out waiting for scan"}, ensure_ascii=False))
        return 1

    app_id = result.get("client_id", "")
    secret = result.get("client_secret", "")
    if not app_id or not secret:
        print(json.dumps({"ok": False, "error": "no credentials returned"}, ensure_ascii=False))
        return 1

    cfg = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text())
        except (json.JSONDecodeError, OSError):
            cfg = {}
    cfg["app_id"] = app_id
    cfg.setdefault("domain", "https://open.feishu.cn")
    cfg.setdefault("bot_open_id", "")
    cfg.setdefault("group_mention_only", True)
    user_info = result.get("user_info") or {}
    if user_info.get("open_id"):
        cfg["allowed_sender_open_ids"] = [user_info["open_id"]]
    else:
        cfg.setdefault("allowed_sender_open_ids", [])
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))

    fd = os.open(cred_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps({"app_secret": secret}, ensure_ascii=False))
    os.chmod(cred_path, 0o600)
    if stat.S_IMODE(os.stat(cred_path).st_mode) & 0o077:
        print(json.dumps({"ok": False, "error": "credentials.json is too open"}, ensure_ascii=False))
        return 2

    print(json.dumps({"ok": True, "app_id": app_id,
                      "scanner_open_id": user_info.get("open_id"),
                      "tenant_brand": user_info.get("tenant_brand"),
                      "qr_path": state["qr_path"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
