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
    from bot.telegram import register_telegram_commands
    from bot.web_security import resolve_pinned_webhook_url, sanitize_secrets, verify_cron_auth
except Exception as import_err:
    print(f"[SetWebhook Startup Error]: {import_err}")
    register_telegram_commands = None
    resolve_pinned_webhook_url = None
    sanitize_secrets = lambda x: str(x or "")
    verify_cron_auth = None
    _IMPORT_ERROR = traceback.format_exc()
else:
    _IMPORT_ERROR = None


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))

    def _run_setup(self) -> None:
        load_dotenv()
        if _IMPORT_ERROR is not None or not verify_cron_auth:
            self._send_json(500, {"ok": False, "error": "Service startup failed"})
            return

        ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=True)
        if not ok_auth:
            self._send_json(status_auth, {"ok": False, "error": err_auth})
            return

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            self._send_json(500, {"error": "TELEGRAM_BOT_TOKEN environment variable is missing"})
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
            "message": "Webhook & Menu Commands setup attempted",
            "registered_url": webhook_url,
            "secret_token_configured": bool(wh_secret),
            "telegram_webhook_response": tg_res,
            "telegram_commands_response": cmds_res,
        })

    def do_POST(self):
        self._run_setup()

    def do_GET(self):
        self._run_setup()
