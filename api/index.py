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
    from bot.autopilot import run_cron_cycle
    from bot.telegram import register_telegram_commands
    from bot.web_security import (
        claim_update_lock,
        fetch_webhook_debug_logs,
        resolve_pinned_webhook_url,
        sanitize_secrets,
        verify_cron_auth,
        verify_webhook_secret,
    )
except Exception as import_err:
    print(f"[Vercel Startup Error]: {import_err}")
    handle_message = None
    handle_callback_query = None
    run_cron_cycle = None
    register_telegram_commands = None
    claim_update_lock = None
    fetch_webhook_debug_logs = None
    resolve_pinned_webhook_url = None
    sanitize_secrets = lambda x: str(x or "")
    verify_cron_auth = None
    verify_webhook_secret = None
    _IMPORT_ERROR = traceback.format_exc()
else:
    _IMPORT_ERROR = None

_MAX_BODY_BYTES = 1_048_576


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))

    def _is_cron_request(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/")
        orig_path = (
            self.headers.get("x-vercel-original-path")
            or self.headers.get("x-matched-path")
            or self.headers.get("x-invoke-path")
            or ""
        ).split("?", 1)[0].rstrip("/")
        return path.endswith("/cron") or orig_path.endswith("/cron") or "cron=" in self.path

    def do_POST(self):
        load_dotenv()
        if _IMPORT_ERROR is not None:
            self._send_json(500, {"ok": False, "error": "Service startup failed"})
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
            update: dict = {}
        else:
            try:
                parsed = json.loads(post_data.decode("utf-8"))
            except Exception:
                self._send_json(400, {"ok": False, "error": "Invalid JSON payload"})
                return
            if not isinstance(parsed, dict):
                self._send_json(400, {"ok": False, "error": "Expected JSON object"})
                return
            update = parsed

        action = update.get("action")
        if action in ("check_trades", "run_cron", "run_autopilot", "cron") or self._is_cron_request():
            if not verify_cron_auth or not run_cron_cycle:
                self._send_json(500, {"ok": False, "error": "Cron handler unavailable"})
                return
            ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=False)
            if not ok_auth:
                self._send_json(status_auth, {"ok": False, "error": err_auth})
                return
            try:
                run_ap = (action != "check_trades") and ("mode=trades" not in self.path)
                self._send_json(200, run_cron_cycle(run_autopilot=run_ap))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": sanitize_secrets(exc)})
            return

        if verify_webhook_secret:
            ok_wh, status_wh, err_wh = verify_webhook_secret(self.headers)
            if not ok_wh:
                self._send_json(status_wh, {"ok": False, "error": err_wh})
                return

        if claim_update_lock and update and not claim_update_lock(update):
            self._send_json(200, {"ok": True, "deduplicated": True})
            return

        try:
            cb = update.get("callback_query")
            if isinstance(cb, dict) and handle_callback_query:
                handle_callback_query(cb)
            elif isinstance(update.get("message"), dict) and handle_message:
                handle_message(update["message"])
        except Exception as exc:
            print(f"[Vercel Webhook] Error: {sanitize_secrets(exc)}")

        self._send_json(200, {"ok": True})

    def do_GET(self):
        load_dotenv()
        path = self.path.split("?", 1)[0].rstrip("/")

        if "debug" in self.path or "logs" in self.path:
            if _IMPORT_ERROR is not None or not verify_cron_auth or not fetch_webhook_debug_logs:
                self._send_json(500, {"ok": False, "error": "Security helper unavailable"})
                return
            ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=True)
            if not ok_auth:
                self._send_json(status_auth, {"ok": False, "error": err_auth})
                return
            logs = fetch_webhook_debug_logs(limit=30)
            self._send_json(200, {"total_logs": len(logs), "logs": logs})
            return

        if path.endswith("/set_webhook"):
            if _IMPORT_ERROR is not None or not verify_cron_auth or not resolve_pinned_webhook_url:
                self._send_json(500, {"ok": False, "error": "Service startup failed"})
                return
            ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=True)
            if not ok_auth:
                self._send_json(status_auth, {"ok": False, "error": err_auth})
                return
            token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
            if not token:
                self._send_json(500, {"error": "TELEGRAM_BOT_TOKEN missing"})
                return

            webhook_url = resolve_pinned_webhook_url(self.headers)
            if not webhook_url:
                self._send_json(400, {"error": "Cannot resolve valid webhook URL; set APP_BASE_URL"})
                return

            payload: dict = {
                "url": webhook_url,
                "allowed_updates": ["message", "callback_query"],
                "drop_pending_updates": False,
            }
            wh_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
            if wh_secret:
                payload["secret_token"] = wh_secret

            status_out = 200
            try:
                tg_resp = requests.post(
                    f"https://api.telegram.org/bot{token}/setWebhook",
                    json=payload,
                    timeout=15,
                )
                tg_res = tg_resp.json() if tg_resp.content else {"status_code": tg_resp.status_code}
                if not tg_resp.ok:
                    status_out = 502
                cmds_res = register_telegram_commands() if register_telegram_commands else {"skipped": True}
            except Exception as exc:
                status_out = 502
                tg_res = {"error": sanitize_secrets(exc)}
                cmds_res = {"error": "Skipped due to webhook error"}

            self._send_json(status_out, {
                "message": "Webhook setup attempted",
                "registered_url": webhook_url,
                "secret_token_configured": bool(wh_secret),
                "telegram_response": tg_res,
                "telegram_commands_response": cmds_res,
            })
            return

        if self._is_cron_request():
            if _IMPORT_ERROR is not None or not run_cron_cycle or not verify_cron_auth:
                self._send_json(500, {"ok": False, "error": "Cron handler unavailable"})
                return
            ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=False)
            if not ok_auth:
                self._send_json(status_auth, {"ok": False, "error": err_auth})
                return
            try:
                self._send_json(200, run_cron_cycle(run_autopilot=("mode=trades" not in self.path)))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": sanitize_secrets(exc)})
            return

        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()
        html = """<!DOCTYPE html>
<html>
<head><title>Crypto &amp; Kalshi Telegram Bot</title></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 40px auto; padding: 20px; line-height: 1.6;">
    <h2>Crypto &amp; Kalshi Prediction Bot</h2>
    <p>Your Telegram Bot serverless backend is <b>Active &amp; Ready</b>.</p>
</body>
</html>"""
        self.wfile.write(html.encode("utf-8"))
