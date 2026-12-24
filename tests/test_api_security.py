import io
import json
import os
import time
from unittest.mock import MagicMock, patch

import pytest

from bot.access_control import (
    _STORE,
    cancel_schedule,
    create_scheduled_broadcast,
    generate_key,
    grant_user,
    is_user_authorized,
    list_keys_report,
    parse_duration_strict,
    parse_schedule_timing,
    process_due_broadcasts,
    redeem_key,
    revoke_user,
    unban_user,
)
from bot.web_security import (
    acquire_redis_lock,
    acquire_redis_lock_token,
    release_redis_lock_token,
    claim_update_lock,
    redact_command_text,
    resolve_pinned_webhook_url,
    sanitize_secrets,
    verify_cron_auth,
    verify_webhook_secret,
)


def _make_handler(cls, method: str, path: str, headers: dict | None = None, body: bytes = b""):
    h = object.__new__(cls)
    h.path = path
    h.headers = dict(headers or {})
    if body and "Content-Length" not in h.headers:
        h.headers["Content-Length"] = str(len(body))
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    codes = []
    h.send_response = lambda code, *_args: codes.append(code)
    h.send_header = lambda *_args: None
    h.end_headers = lambda: None
    if method == "GET":
        h.do_GET()
    else:
        h.do_POST()
    raw_out = h.wfile.getvalue().decode("utf-8") if h.wfile.getvalue() else ""
    parsed = json.loads(raw_out) if raw_out.strip().startswith(("{", "[")) else raw_out
    return codes[0] if codes else None, parsed


class TestWebSecurityHelpers:
    def test_sanitize_and_redact(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999111:SECRET_BOT_TOK")
        monkeypatch.setenv("CRON_SECRET", "top_cron_secret_123")
        raw = "Error calling https://api.telegram.org/bot999111:SECRET_BOT_TOK/getMe with Bearer top_cron_secret_123"
        cleaned = sanitize_secrets(raw)
        assert "SECRET_BOT_TOK" not in cleaned
        assert "top_cron_secret_123" not in cleaned
        assert "[REDACTED]" in cleaned

        assert redact_command_text("/redeem VIP-30D-SECRET1") == "/redeem [REDACTED]"
        assert redact_command_text("/genkey@MyBot 30d both") == "/genkey@MyBot [REDACTED]"
        assert redact_command_text("/menu") == "/menu"

    def test_resolve_pinned_webhook_url(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://pinned.example.com/")
        assert resolve_pinned_webhook_url({"Host": "evil.attacker.com"}) == "https://pinned.example.com/api/webhook"

        monkeypatch.delenv("APP_BASE_URL", raising=False)
        monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "prod.vercel.app")
        assert resolve_pinned_webhook_url({"Host": "evil.attacker.com"}) == "https://prod.vercel.app/api/webhook"

        monkeypatch.delenv("VERCEL_PROJECT_PRODUCTION_URL", raising=False)
        assert resolve_pinned_webhook_url({"Host": "evil.com/redirect?x=1"}) is None
        assert resolve_pinned_webhook_url({"Host": "valid.host.com"}) == "https://valid.host.com/api/webhook"

    def test_verify_cron_and_webhook_secrets(self, monkeypatch):
        monkeypatch.delenv("CRON_SECRET", raising=False)
        assert verify_cron_auth({}, require_configured=True)[0] is False
        assert verify_cron_auth({}, require_configured=True)[1] == 403
        assert verify_cron_auth({}, require_configured=False) == (True, 200, "ok")

        monkeypatch.setenv("CRON_SECRET", "s3cr3t")
        assert verify_cron_auth({}) == (False, 401, "Unauthorized")
        assert verify_cron_auth({"Authorization": "Bearer wrong"}) == (False, 401, "Unauthorized")
        assert verify_cron_auth({"Authorization": "Bearer s3cr3t"}) == (True, 200, "ok")
        assert verify_cron_auth({"X-Cron-Secret": "s3cr3t"}) == (True, 200, "ok")

        monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
        assert verify_webhook_secret({}) == (True, 200, "ok")
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "hook_tok")
        assert verify_webhook_secret({})[1] == 403
        assert verify_webhook_secret({"X-Telegram-Bot-Api-Secret-Token": "wrong"})[1] == 403
        assert verify_webhook_secret({"X-Telegram-Bot-Api-Secret-Token": "hook_tok"}) == (True, 200, "ok")

    def test_redis_locks_and_update_dedup(self, monkeypatch):
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
        monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "fake_tok")

        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"result": "OK"}
        dup_resp = MagicMock(status_code=200)
        dup_resp.json.return_value = {"result": None}

        with patch("bot.web_security.requests.post", side_effect=[ok_resp, dup_resp]):
            assert claim_update_lock({"update_id": 42}) is True
            assert claim_update_lock({"update_id": 42}) is False

        with patch("bot.web_security.requests.post", side_effect=RuntimeError("timeout")):
            assert acquire_redis_lock("k1", fail_closed_on_error=True) is False
            assert acquire_redis_lock("k1", fail_closed_on_error=False) is True

    def test_lock_owner_token_local(self, monkeypatch):
        monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
        monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
        token = acquire_redis_lock_token("owner_test_lock", ttl_seconds=30, fail_closed_on_error=True)
        assert token
        # Held: second acquire fails; wrong owner cannot release.
        assert acquire_redis_lock_token("owner_test_lock", ttl_seconds=30, fail_closed_on_error=True) is None
        assert release_redis_lock_token("owner_test_lock", "not-the-owner") is False
        assert acquire_redis_lock_token("owner_test_lock", ttl_seconds=30, fail_closed_on_error=True) is None
        # Right owner releases; lock can be taken again.
        assert release_redis_lock_token("owner_test_lock", token) is True
        token2 = acquire_redis_lock_token("owner_test_lock", ttl_seconds=30, fail_closed_on_error=True)
        assert token2 and token2 != token
        assert release_redis_lock_token("owner_test_lock", token2) is True

    def test_lock_owner_token_redis_release_mismatch(self, monkeypatch):
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
        monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "fake_tok")
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"result": "OK"}
        eval_no = MagicMock(status_code=200)
        eval_no.json.return_value = {"result": 0}   # token mismatch in Lua
        eval_yes = MagicMock(status_code=200)
        eval_yes.json.return_value = {"result": 1}
        with patch("bot.web_security.requests.post", side_effect=[ok_resp, eval_no, eval_yes]) as mock_post:
            token = acquire_redis_lock_token("redis_owner_lock", ttl_seconds=30, fail_closed_on_error=True)
            assert token
            # SET stored the owner token, not a timestamp.
            assert mock_post.call_args_list[0][1]["json"][2] == token
            assert release_redis_lock_token("redis_owner_lock", "wrong") is False
            assert release_redis_lock_token("redis_owner_lock", token) is True


class TestApiHandlersSecurity:
    def test_webhook_handler_guards_and_debug_lock(self, monkeypatch):
        from api.webhook import handler

        monkeypatch.delenv("CRON_SECRET", raising=False)
        monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)

        # Public health check OK, debug endpoints fail closed when CRON_SECRET missing
        code_ok, body_ok = _make_handler(handler, "GET", "/api/webhook")
        assert code_ok == 200
        assert "Telegram webhook endpoint is active" in str(body_ok)

        code_dbg, _ = _make_handler(handler, "GET", "/api/webhook?debug=1")
        assert code_dbg == 403
        code_logs, _ = _make_handler(handler, "GET", "/api/webhook?logs=1")
        assert code_logs == 403

        # With CRON_SECRET & TELEGRAM_WEBHOOK_SECRET configured
        monkeypatch.setenv("CRON_SECRET", "cron_abc")
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "wh_xyz")
        code_dbg_auth, _ = _make_handler(handler, "GET", "/api/webhook?debug=1", headers={"Authorization": "Bearer cron_abc"})
        assert code_dbg_auth == 200

        code_bad_wh, _ = _make_handler(handler, "POST", "/api/webhook", body=b'{"update_id": 1}')
        assert code_bad_wh == 403

        code_big, _ = _make_handler(
            handler,
            "POST",
            "/api/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh_xyz", "Content-Length": str(2 * 1024 * 1024)},
            body=b"{}",
        )
        assert code_big == 400

        # Empty / malformed update shapes handled cleanly without crash
        code_empty, res_empty = _make_handler(
            handler, "POST", "/api/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh_xyz"}, body=b"",
        )
        assert code_empty == 200 and res_empty["ok"] is True

        code_nondict, res_nondict = _make_handler(
            handler, "POST", "/api/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh_xyz"}, body=b'"just_a_string"',
        )
        assert code_nondict == 400 and res_nondict["ok"] is False

        code_nulls, res_nulls = _make_handler(
            handler, "POST", "/api/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh_xyz"},
            body=b'{"update_id": 7, "message": null, "from": null}',
        )
        assert code_nulls == 200 and res_nulls["ok"] is True

    def test_set_webhook_and_cron_auth(self, monkeypatch):
        from api.set_webhook import handler as sw_handler
        from api.cron import handler as cron_handler
        from api.index import handler as idx_handler

        monkeypatch.delenv("CRON_SECRET", raising=False)
        assert _make_handler(sw_handler, "GET", "/api/set_webhook")[0] == 403
        assert _make_handler(idx_handler, "GET", "/api/set_webhook")[0] == 403
        assert _make_handler(idx_handler, "GET", "/api/webhook?debug=1")[0] == 403
        assert _make_handler(idx_handler, "GET", "/api/index?logs=1")[0] == 403

        monkeypatch.setenv("CRON_SECRET", "admin_cron")
        monkeypatch.setenv("APP_BASE_URL", "https://bot.example.com")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:test-token")
        assert _make_handler(sw_handler, "GET", "/api/set_webhook")[0] == 401
        assert _make_handler(cron_handler, "GET", "/api/cron")[0] == 401

        mock_tg = MagicMock(status_code=200)
        mock_tg.json.return_value = {"ok": True, "result": True}
        with patch("api.set_webhook.requests.post", return_value=mock_tg) as mock_post:
            code_sw, body_sw = _make_handler(
                sw_handler,
                "GET",
                "/api/set_webhook",
                headers={"Authorization": "Bearer admin_cron", "Host": "evil.attacker.com"},
            )
            assert code_sw == 200
            assert body_sw["registered_url"] == "https://bot.example.com/api/webhook"
            sent_json = mock_post.call_args_list[0].kwargs["json"]
            assert sent_json["drop_pending_updates"] is False

        with patch("api.cron.run_cron_cycle", return_value={"ok": True, "status": "success"}) as mock_cron:
            code_c, _ = _make_handler(
                cron_handler,
                "POST",
                "/api/cron",
                headers={"Authorization": "Bearer admin_cron"},
                body=b'{"action": "check_trades"}',
            )
            assert code_c == 200
            mock_cron.assert_called_once_with(run_autopilot=False)


class TestAccessControlAndTelegramFixes:
    @pytest.fixture(autouse=True)
    def reset_ac(self):
        _STORE["keys"].clear()
        _STORE["users"].clear()
        _STORE["schedules"].clear()

    def test_duration_and_timing_validation(self):
        assert parse_duration_strict("0d") is None
        assert parse_duration_strict("bad_dur") is None
        assert parse_duration_strict("lifetime") == (None, "Lifetime")
        assert parse_duration_strict("30d") == (30, "30 Days")

        assert parse_schedule_timing("every 0h")[0] is None
        assert parse_schedule_timing("in 0m")[0] is None

    def test_username_ban_migrates_to_numeric_id_and_lifetime_preserved(self):
        ok_rev, _ = revoke_user("@preban_user")
        assert ok_rev is True
        auth, status = is_user_authorized(551122, {"id": 551122, "username": "preban_user", "first_name": "P"})
        assert auth is False
        assert status == "revoked"
        assert "@preban_user" not in _STORE["users"]

        ok_life, _ = grant_user(661122, "lifetime", access_tier="both")
        assert ok_life is True
        key_30d, _ = generate_key("30d", access_tier="both")
        redeem_key(661122, {"id": 661122, "username": "life_u"}, key_30d)
        assert _STORE["users"]["661122"]["expires_ts"] is None

        revoke_user(661122)
        unban_user(661122)
        assert _STORE["users"]["661122"]["expires_ts"] is None

    def test_scheduled_broadcast_preserves_chars_and_no_catchup_burst(self):
        ok, msg = create_scheduled_broadcast("every 1h", "Use /poly <topic> @ https://kalshi.com", target="all")
        assert ok is True
        sid = list(_STORE["schedules"].keys())[0]
        assert _STORE["schedules"][sid]["message"] == "Use /poly <topic> @ https://kalshi.com"

        # Simulate schedule missed 5 intervals in the past; one tick must jump strictly past now
        _STORE["schedules"][sid]["next_run_ts"] = time.time() - 5 * 3600
        with patch("bot.telegram.send_telegram_message") as mock_send:
            executed = process_due_broadcasts()
            assert len(executed) == 1
            assert _STORE["schedules"][sid]["next_run_ts"] > time.time()
            assert mock_send.called

    def test_html_chunking_and_command_hardening(self):
        from bot.telegram import _split_telegram_message
        from bot.telegram_commands import handle_message, handle_callback_query
        from bot.paper_engine import get_paper_settings

        html_long = "<b>Section Header</b>\n" + ("Line with &lt;code&gt;data&lt;/code&gt;\n" * 200)
        chunks = _split_telegram_message(html_long, max_len=400)
        assert len(chunks) > 2
        for c in chunks:
            assert len(c) <= 400
            assert not c.endswith("&")

        # Non-admin blocked from /autopilot and ap_toggle
        c_key, _ = generate_key("30d", access_tier="both")
        redeem_key(881100, {"id": 881100, "username": "vip_norm"}, c_key)
        with patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.telegram_commands.telegram_request"):
            handle_message({"chat": {"id": 881100}, "from": {"id": 881100}, "text": "/autopilot off"})
            assert "Master Administrator" in mock_send.call_args[0][0]

            mock_send.reset_mock()
            handle_callback_query({"id": "cb1", "from": {"id": 881100}, "message": {"chat": {"id": 881100}}, "data": "/autopilot off"})
            assert "Master Administrator" in mock_send.call_args[0][0]

            # NaN/inf inputs cleanly rejected without mutating wallet
            before = get_paper_settings(user_id=881100)["virtual_balance"]
            handle_message({"chat": {"id": 881100}, "from": {"id": 881100}, "text": "/paperbalance nan"})
            assert get_paper_settings(user_id=881100)["virtual_balance"] == before
