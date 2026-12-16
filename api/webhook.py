from datetime import datetime, timezone
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import requests
from dotenv import load_dotenv

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

try:
    from bot.telegram_commands import handle_message, handle_callback_query
    from bot.web_security import (
        sanitize_secrets,
        verify_cron_auth,
        verify_webhook_secret,
        claim_update_lock,
        redact_command_text,
    )
except Exception as import_err:
    print(f"[Vercel Startup Error]: {import_err}")
    handle_message = None
    handle_callback_query = None
    sanitize_secrets = lambda x: str(x or "")
    verify_cron_auth = None
    verify_webhook_secret = None
    claim_update_lock = None
    redact_command_text = lambda x: str(x or "")
    _IMPORT_ERROR = traceback.format_exc()
else:
    _IMPORT_ERROR = None

_MAX_BODY_BYTES = 1_048_576


def _log_webhook_event(event_type: str, details: dict) -> None:
    try:
        url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        if not url or not token:
            return
        safe_details = {
            k: (redact_command_text(v) if k in ("text", "data") else sanitize_secrets(v) if isinstance(v, str) else v)
            for k, v in (details or {}).items()
        }
        entry = {
            "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "event": event_type,
            "details": safe_details,
        }
        headers = {"Authorization": f"Bearer {token}"}
        requests.post(url, headers=headers, json=["LPUSH", "webhook_debug_logs", json.dumps(entry)], timeout=1.5)
        requests.post(url, headers=headers, json=["LTRIM", "webhook_debug_logs", 0, 29], timeout=1.0)
    except Exception:
        pass


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))

    def do_POST(self):
        load_dotenv()
        if _IMPORT_ERROR is not None:
            self._send_json(500, {"ok": False, "error": "Service startup failed"})
            return

        if verify_webhook_secret:
            ok_wh, status_wh, err_wh = verify_webhook_secret(self.headers)
            if not ok_wh:
                self._send_json(status_wh, {"ok": False, "error": err_wh})
                return

        try:
            raw_len = self.headers.get("Content-Length", "0")
            content_length = int(str(raw_len or "0").strip())
            if content_length < 0 or content_length > _MAX_BODY_BYTES:
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                return
        except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return

        post_data = self.rfile.read(content_length) if content_length > 0 else b""
        if not post_data.strip():
            self._send_json(200, {"ok": True})
            return

        try:
            update = json.loads(post_data.decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid JSON payload"})
            return

        if not isinstance(update, dict):
            self._send_json(400, {"ok": False, "error": "Expected JSON object"})
            return

        if claim_update_lock and not claim_update_lock(update):
            self._send_json(200, {"ok": True, "deduplicated": True})
            return

        try:
            cb = update.get("callback_query")
            if isinstance(cb, dict):
                qid = cb.get("id")
                cdata = cb.get("data")
                cuser = cb.get("from") or {}
                cchat = ((cb.get("message") or {}).get("chat") or {}).get("id")
                _log_webhook_event("callback_query_received", {
                    "id": qid,
                    "data": cdata,
                    "from_id": cuser.get("id"),
                    "username": cuser.get("username"),
                    "chat_id": cchat,
                })
                if handle_callback_query:
                    handle_callback_query(cb)
                    _log_webhook_event("callback_query_handled", {"id": qid, "data": cdata})
            elif isinstance(update.get("message"), dict) and handle_message:
                msg = update["message"]
                mfrom = msg.get("from") or {}
                mchat = msg.get("chat") or {}
                _log_webhook_event("message_received", {
                    "text": msg.get("text"),
                    "from_id": mfrom.get("id"),
                    "username": mfrom.get("username"),
                    "chat_id": mchat.get("id"),
                })
                handle_message(msg)
                _log_webhook_event("message_handled", {"text": msg.get("text")})
        except Exception as exc:
            err_str = sanitize_secrets(traceback.format_exc())
            print(f"[Vercel Webhook] Error: {sanitize_secrets(exc)}")
            _log_webhook_event("webhook_error", {"error": sanitize_secrets(exc), "traceback": err_str})

        self._send_json(200, {"ok": True})

    def do_GET(self):
        load_dotenv()
        path_only = self.path.split("?", 1)[0].rstrip("/")
        if "debug" in self.path or "logs" in self.path:
            if not verify_cron_auth:
                self._send_json(500, {"ok": False, "error": "Security helper unavailable"})
                return
            ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=True)
            if not ok_auth:
                self._send_json(status_auth, {"ok": False, "error": err_auth})
                return
            logs = []
            try:
                url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
                token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
                if url and token:
                    r = requests.post(url, headers={"Authorization": f"Bearer {token}"}, json=["LRANGE", "webhook_debug_logs", 0, 29], timeout=3)
                    if r.status_code == 200:
                        raw_items = r.json().get("result", [])
                        logs = [json.loads(x) if isinstance(x, str) else x for x in raw_items]
            except Exception as e:
                logs = [{"error": sanitize_secrets(e)}]
            self._send_json(200, {"total_logs": len(logs), "logs": logs})
            return

        if path_only.endswith(("/set_webhook", "/cron")):
            self._send_json(404, {"ok": False, "error": "Use dedicated /api/set_webhook or /api/cron endpoints"})
            return

        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()
        html = """<!DOCTYPE html>
<html>
<head><title>Telegram Webhook</title></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 40px auto; padding: 20px; line-height: 1.6;">
    <h2>Crypto &amp; Kalshi Prediction Bot</h2>
    <p>Telegram webhook endpoint is active and expecting signed POST updates.</p>
</body>
</html>"""
        self.wfile.write(html.encode("utf-8"))
