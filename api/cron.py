import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

try:
    from bot.autopilot import run_cron_cycle
    from bot.web_security import sanitize_secrets, verify_cron_auth
except Exception as import_err:
    print(f"[Cron Startup Error]: {import_err}")
    run_cron_cycle = None
    sanitize_secrets = lambda x: str(x or "")
    verify_cron_auth = None
    _IMPORT_ERROR = traceback.format_exc()
else:
    _IMPORT_ERROR = None

_MAX_BODY_BYTES = 65_536


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))

    def _execute(self, run_autopilot: bool) -> None:
        load_dotenv()
        if _IMPORT_ERROR is not None or not run_cron_cycle or not verify_cron_auth:
            self._send_json(500, {"ok": False, "error": "Service startup failed"})
            return

        # CRON_SECRET rollout: verify_cron_auth enforces the secret whenever
        # CRON_SECRET is set in the environment (header "x-cron-secret" or
        # "Authorization: Bearer <secret>"), and allows unauthenticated pokes
        # only while it is unset. Set CRON_SECRET in Vercel AND in the hook /
        # GitHub Actions callers in the same change, or their pokes will 401.
        # Do not flip require_configured=True before that rollout is done.
        ok_auth, status_auth, err_auth = verify_cron_auth(self.headers, require_configured=False)
        if not ok_auth:
            self._send_json(status_auth, {"ok": False, "error": err_auth})
            return

        try:
            res = run_cron_cycle(run_autopilot=run_autopilot)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": sanitize_secrets(exc)})

    def do_GET(self):
        """Triggered by Cron / 24/7 Trade Watcher to check open paper trades, process broadcasts, and run AutoPilot."""
        self._execute(run_autopilot=("mode=trades" not in self.path))

    def do_POST(self):
        """Supports POST cron triggers from GitHub Actions and external schedulers."""
        run_autopilot = "mode=trades" not in self.path
        try:
            raw_len = self.headers.get("Content-Length", "0")
            content_length = int(str(raw_len or "0").strip())
            if 0 < content_length <= _MAX_BODY_BYTES:
                body = self.rfile.read(content_length)
                if body.strip():
                    payload = json.loads(body.decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("action") == "check_trades":
                        run_autopilot = False
        except Exception:
            pass
        self._execute(run_autopilot=run_autopilot)
