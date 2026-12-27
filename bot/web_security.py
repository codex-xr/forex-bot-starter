import hmac
import os
import re
import threading
import time
import uuid
import requests

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(?::[0-9]{1,5})?$")


def sanitize_secrets(text: object) -> str:
    """Redact Telegram bot tokens, Redis tokens, and bearer credentials from logs/responses."""
    s = str(text or "")
    s = re.sub(r"/bot\d+:[A-Za-z0-9_-]+", "/bot[REDACTED]", s)
    s = re.sub(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", s, flags=re.IGNORECASE)
    for env_name in ("TELEGRAM_BOT_TOKEN", "UPSTASH_REDIS_REST_TOKEN", "CRON_SECRET", "TELEGRAM_WEBHOOK_SECRET"):
        secret_val = os.getenv(env_name, "").strip()
        if secret_val:
            s = s.replace(secret_val, "[REDACTED]")
    return s


def _get_header(headers: object, name: str) -> str:
    if not headers:
        return ""
    try:
        val = headers.get(name) or headers.get(name.lower()) or headers.get(name.title()) or ""
        return str(val).strip()
    except Exception:
        return ""


def verify_cron_auth(headers: object, require_configured: bool = False) -> tuple[bool, int, str]:
    """
    Verify CRON_SECRET Bearer / X-Cron-Secret header with constant-time compare.
    - When `require_configured=True` (sensitive admin/debug/set_webhook routes), fail closed (403)
      if CRON_SECRET is not configured in environment.
    - When `require_configured=False` (cron endpoint during transition), enforce CRON_SECRET whenever set.
    """
    secret = os.getenv("CRON_SECRET", "").strip()
    if not secret:
        if require_configured:
            return False, 403, "Endpoint locked: set CRON_SECRET environment variable to enable."
        return True, 200, "ok"

    auth_hdr = _get_header(headers, "Authorization")
    provided = ""
    if auth_hdr.lower().startswith("bearer "):
        provided = auth_hdr[7:].strip()
    if not provided:
        provided = _get_header(headers, "X-Cron-Secret")

    if not provided or not hmac.compare_digest(provided, secret):
        return False, 401, "Unauthorized"
    return True, 200, "ok"


def verify_webhook_secret(headers: object) -> tuple[bool, int, str]:
    """
    Verify Telegram's X-Telegram-Bot-Api-Secret-Token header when TELEGRAM_WEBHOOK_SECRET is configured.
    """
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not secret:
        return True, 200, "ok"

    provided = _get_header(headers, "X-Telegram-Bot-Api-Secret-Token")
    if not provided or not hmac.compare_digest(provided, secret):
        return False, 403, "Forbidden"
    return True, 200, "ok"


def resolve_pinned_webhook_url(headers: object) -> str | None:
    """
    Build the canonical /api/webhook URL using pinned deployment env vars first,
    falling back to a strictly validated Host header only if no base URL env var exists.
    """
    app_base = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
    if app_base.startswith(("https://", "http://")):
        return f"{app_base}/api/webhook"

    prod_host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
    if prod_host and _SAFE_HOST_RE.match(prod_host):
        return f"https://{prod_host}/api/webhook"

    host = _get_header(headers, "Host")
    if not host or not _SAFE_HOST_RE.match(host):
        return None
    scheme = "http" if host.startswith(("localhost:", "127.0.0.1:", "localhost", "127.0.0.1")) else "https"
    return f"{scheme}://{host}/api/webhook"


def redact_command_text(text: object) -> str:
    """Mask activation keys or sensitive tokens before storing debug logs."""
    raw = str(text or "")
    if not raw:
        return ""
    parts = raw.split()
    if parts and parts[0].split("@", 1)[0].lower() in ("/redeem", "/genkey", "/grant") and len(parts) > 1:
        return f"{parts[0]} [REDACTED]"
    return sanitize_secrets(raw)


def _redis_credentials() -> tuple[str, str]:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    return url, token


# --- Owner-token locks -------------------------------------------------------
# A lock is only ever released by the token that acquired it.  The previous
# bare-DEL release could delete a lock that had expired and been re-acquired
# by someone else.  When Redis is not configured we fall back to a local
# in-process lock (correct for a single instance / tests); when Redis IS
# configured but erroring, fail_closed_on_error=True fails closed instead of
# silently running unprotected.
_LOCAL_LOCKS: dict[str, tuple[str, float]] = {}
_LOCAL_LOCKS_GUARD = threading.Lock()
# Tokens acquired through the legacy bool API, so release_redis_lock(key) can
# still release exactly the lock this process took.
_LEGACY_LOCK_TOKENS: dict[str, str] = {}


def _local_acquire(lock_key: str, ttl_seconds: int) -> str | None:
    now = time.time()
    with _LOCAL_LOCKS_GUARD:
        held = _LOCAL_LOCKS.get(lock_key)
        if held and held[1] > now:
            return None
        token = uuid.uuid4().hex
        _LOCAL_LOCKS[lock_key] = (token, now + max(1, int(ttl_seconds)))
        return token


def _local_release(lock_key: str, token: str) -> bool:
    with _LOCAL_LOCKS_GUARD:
        held = _LOCAL_LOCKS.get(lock_key)
        if not held or held[0] != token:
            return False
        del _LOCAL_LOCKS[lock_key]
        return True


def acquire_redis_lock_token(
    lock_key: str, ttl_seconds: int = 15, fail_closed_on_error: bool = False
) -> str | None:
    """Acquire a lock and return its owner token, or None if not acquired.

    Redis configured: atomic SET NX EX with the token as value.
    Redis not configured: local in-process lock with the same semantics.
    Redis configured but unreachable: None when fail_closed_on_error, else a
    synthetic fail-open token (release is then a no-op).
    """
    url, token_cred = _redis_credentials()
    if not url or not token_cred:
        return _local_acquire(lock_key, ttl_seconds)
    token = uuid.uuid4().hex
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {token_cred}"},
            json=["SET", lock_key, token, "NX", "EX", str(max(1, int(ttl_seconds)))],
            timeout=1.5,
        )
        if resp.status_code == 200:
            return token if resp.json().get("result") == "OK" else None
        return None if fail_closed_on_error else f"fail-open:{token}"
    except Exception:
        return None if fail_closed_on_error else f"fail-open:{token}"


def release_redis_lock_token(lock_key: str, token: str | None) -> bool:
    """Release a lock only if ``token`` is its current owner. Returns success."""
    if not token or str(token).startswith("fail-open:"):
        return False
    url, token_cred = _redis_credentials()
    if not url or not token_cred:
        return _local_release(lock_key, str(token))
    headers = {"Authorization": f"Bearer {token_cred}"}
    script = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "return redis.call('DEL', KEYS[1]) else return 0 end"
    )
    try:
        resp = requests.post(
            url, headers=headers,
            json=["EVAL", script, "1", lock_key, str(token)], timeout=1.5,
        )
        if resp.status_code == 200:
            return resp.json().get("result") in (1, "1", True)
    except Exception:
        pass
    # Fallback: GET-then-DEL (small race window, still owner-checked).
    try:
        resp = requests.post(url, headers=headers, json=["GET", lock_key], timeout=1.5)
        if resp.status_code == 200 and resp.json().get("result") == str(token):
            resp = requests.post(url, headers=headers, json=["DEL", lock_key], timeout=1.5)
            return resp.status_code == 200
    except Exception:
        pass
    return False


def extend_redis_lock_token(lock_key: str, token: str | None, ttl_seconds: int) -> bool:
    """Extend a lock's TTL only if ``token`` is still its owner.

    Used to turn a short claim lock into a long cooldown lock after the
    protected work (e.g. a Telegram send) has been confirmed, so a process
    death during the work only blocks the key for the short claim TTL.
    """
    if not token or str(token).startswith(("fail-open:", "pytest:")):
        return False
    url, token_cred = _redis_credentials()
    ttl = max(1, int(ttl_seconds))
    if not url or not token_cred:
        with _LOCAL_LOCKS_GUARD:
            held = _LOCAL_LOCKS.get(lock_key)
            if not held or held[0] != str(token):
                return False
            _LOCAL_LOCKS[lock_key] = (held[0], time.time() + ttl)
            return True
    headers = {"Authorization": f"Bearer {token_cred}"}
    script = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "return redis.call('EXPIRE', KEYS[1], ARGV[2]) else return 0 end"
    )
    try:
        resp = requests.post(
            url, headers=headers,
            json=["EVAL", script, "1", lock_key, str(token), str(ttl)], timeout=1.5,
        )
        if resp.status_code == 200:
            return resp.json().get("result") in (1, "1", True)
    except Exception:
        pass
    return False


def acquire_redis_lock(lock_key: str, ttl_seconds: int = 15, fail_closed_on_error: bool = False) -> bool:
    """Legacy bool API. Prefer acquire_redis_lock_token for new code.

    Under pytest with no Redis configured this stays permissive (historical
    behaviour other suites rely on); the paper engines use the token API
    directly, which is a real local lock even in tests.
    """
    url, token_cred = _redis_credentials()
    if os.getenv("PYTEST_CURRENT_TEST") and (not url or not token_cred):
        return True
    token = acquire_redis_lock_token(lock_key, ttl_seconds, fail_closed_on_error)
    if token is None:
        return False
    with _LOCAL_LOCKS_GUARD:
        _LEGACY_LOCK_TOKENS[lock_key] = token
    return True


def release_redis_lock(lock_key: str) -> None:
    """Release a lock taken via acquire_redis_lock in this process.

    Never bare-DELs: if this process holds no token for the key, the lock
    belongs to someone else (or already expired) and is left alone.
    """
    with _LOCAL_LOCKS_GUARD:
        token = _LEGACY_LOCK_TOKENS.pop(lock_key, None)
    if token:
        release_redis_lock_token(lock_key, token)


def fetch_webhook_debug_logs(limit: int = 30) -> list[dict]:
    """Fetch redacted recent webhook debug logs from Upstash Redis when authorized."""
    import json

    url, token = _redis_credentials()
    if not url or not token:
        return []
    logs: list[dict] = []
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=["LRANGE", "webhook_debug_logs", 0, max(0, int(limit) - 1)],
            timeout=3,
        )
        if r.status_code == 200:
            raw_items = r.json().get("result", []) or []
            for item in raw_items:
                try:
                    logs.append(json.loads(item) if isinstance(item, str) else item)
                except Exception:
                    continue
    except Exception as exc:
        logs = [{"error": sanitize_secrets(exc)}]
    return logs


def claim_update_lock(update: dict) -> bool:
    """
    Deduplicate Telegram webhook retries by update_id.
    Returns False if this update_id was already claimed recently.
    """
    if not isinstance(update, dict):
        return False
    upd_id = update.get("update_id")
    if upd_id is None:
        return True
    return acquire_redis_lock(f"tg_upd:{upd_id}", ttl_seconds=86400, fail_closed_on_error=False)
