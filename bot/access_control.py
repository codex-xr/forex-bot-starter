import os
import json
import secrets
import threading
from contextlib import contextmanager
import time
import html
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests
from dotenv import load_dotenv
from bot.web_security import (
    acquire_redis_lock,
    acquire_redis_lock_token,
    release_redis_lock,
    release_redis_lock_token,
)

load_dotenv()


def _parse_admin_ids() -> list[int]:
    raw_env = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip("<>\"'")
    ids: list[int] = []
    for part in raw_env.split(","):
        clean = part.strip().strip("<>\"'").lstrip("@")
        if clean.lstrip("-").isdigit() and clean != "-":
            ids.append(int(clean))
    return ids


_INITIAL_ADMIN_IDS = _parse_admin_ids()
ADMIN_CHAT_ID = _INITIAL_ADMIN_IDS[0] if _INITIAL_ADMIN_IDS else None

_STORE_LOCK = threading.RLock()

# Cross-instance mutation lock: every whole-blob store mutation must hold
# this owner-token Redis lock (local lock when Redis is unconfigured) and
# force-reload inside it, or concurrent serverless instances lose updates.
_STORE_MUTATION_LOCK_KEY = "access_store_mutation"


@contextmanager
def _store_mutation_lock():
    """Yield True if the cross-instance store lock was acquired."""
    token = acquire_redis_lock_token(
        _STORE_MUTATION_LOCK_KEY, ttl_seconds=15, fail_closed_on_error=True
    )
    if not token:
        yield False
        return
    try:
        yield True
    finally:
        release_redis_lock_token(_STORE_MUTATION_LOCK_KEY, token)


# Failed VIP-key redeem throttle: 5 failures / 10 minutes per user.
_REDEEM_FAIL_LIMIT = 5
_REDEEM_FAIL_WINDOW_SECONDS = 600
_REDEEM_FAILURES: dict[str, list[float]] = {}
_REDEEM_FAILURES_LOCK = threading.Lock()


def _redeem_throttled(chat_id_str: str) -> bool:
    now = time.time()
    with _REDEEM_FAILURES_LOCK:
        fails = [ts for ts in _REDEEM_FAILURES.get(chat_id_str, [])
                 if now - ts < _REDEEM_FAIL_WINDOW_SECONDS]
        _REDEEM_FAILURES[chat_id_str] = fails
        return len(fails) >= _REDEEM_FAIL_LIMIT


def _record_redeem_failure(chat_id_str: str) -> None:
    with _REDEEM_FAILURES_LOCK:
        _REDEEM_FAILURES.setdefault(chat_id_str, []).append(time.time())


def _clear_redeem_failures(chat_id_str: str) -> None:
    with _REDEEM_FAILURES_LOCK:
        _REDEEM_FAILURES.pop(chat_id_str, None)


def _locked_mutation(busy_result):
    """Decorator: run a store mutation under the cross-instance lock.

    The wrapped function force-reloads the store inside the lock, so the
    read-modify-write of the whole blob cannot clobber another instance.
    """
    def decorator(fn):
        from functools import wraps

        @wraps(fn)
        def wrapper(*args, **kwargs):
            with _store_mutation_lock() as acquired:
                if not acquired:
                    return busy_result
                return fn(*args, **kwargs)

        return wrapper

    return decorator


_STORE_BUSY_MSG = "⏳ Store is busy (another update in progress). Please try again in a moment."

# In-memory cache
_STORE: dict = {
    "keys": {},
    "users": {},
    "schedules": {},
}

_LOADED = False
_LAST_SYNC_TS = 0.0
_AC_CLOUD_LOAD_FAILED = False
_AC_HAS_CLOUD_STATE = False


def _get_store_path() -> Path:
    # On serverless (Vercel/AWS Lambda), root is read-only; use /tmp
    try:
        data_dir = Path("data")
        data_dir.mkdir(parents=True, exist_ok=True)
        test_file = data_dir / ".write_test"
        test_file.touch()
        test_file.unlink()
        return data_dir / "access_store.json"
    except (OSError, PermissionError):
        tmp_dir = Path("/tmp/forex_bot_data")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir / "access_store.json"


def _load_from_cloud() -> dict | None:
    global _AC_CLOUD_LOAD_FAILED, _AC_HAS_CLOUD_STATE
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return None
    try:
        headers = {"Authorization": f"Bearer {token}"}
        res = requests.get(f"{url}/get/access_store_data", headers=headers, timeout=2)
        if res.status_code == 200:
            val = res.json().get("result")
            if val:
                parsed = json.loads(val) if isinstance(val, str) else val
                if isinstance(parsed, dict):
                    _AC_CLOUD_LOAD_FAILED = False
                    _AC_HAS_CLOUD_STATE = True
                    return parsed
            else:
                _AC_CLOUD_LOAD_FAILED = False
                return None
    except Exception as exc:
        print(f"[AccessControl] Upstash load error: {exc}")
    _AC_CLOUD_LOAD_FAILED = True
    return None


def _save_to_cloud(data: dict) -> bool:
    global _AC_CLOUD_LOAD_FAILED, _AC_HAS_CLOUD_STATE
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return False
    try:
        headers = {"Authorization": f"Bearer {token}"}
        res = requests.post(
            url,
            headers=headers,
            json=["SET", "access_store_data", json.dumps(data)],
            timeout=2,
        )
        if res.status_code == 200:
            _AC_CLOUD_LOAD_FAILED = False
            _AC_HAS_CLOUD_STATE = True
            return True
        return False
    except Exception as exc:
        print(f"[AccessControl] Upstash save error: {exc}")
        return False


def _load_store(force: bool = False) -> dict:
    global _STORE, _LOADED, _LAST_SYNC_TS
    with _STORE_LOCK:
        now = time.time()
        if os.getenv("PYTEST_CURRENT_TEST"):
            _LOADED = True
            _LAST_SYNC_TS = now
            return _STORE

        if _LOADED and not force and (now - _LAST_SYNC_TS < 5.0):
            return _STORE

        # Try cloud first
        cloud_data = _load_from_cloud()

        if cloud_data and isinstance(cloud_data, dict):
            _STORE["keys"] = cloud_data.get("keys", {}) if isinstance(cloud_data.get("keys"), dict) else {}
            _STORE["users"] = cloud_data.get("users", {}) if isinstance(cloud_data.get("users"), dict) else {}
            _STORE["schedules"] = cloud_data.get("schedules", {}) if isinstance(cloud_data.get("schedules"), dict) else {}
            _LOADED = True
            _LAST_SYNC_TS = now
            try:
                path = _get_store_path()
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(_STORE, f, indent=2)
            except Exception:
                pass
            return _STORE

        # Fallback to local file
        try:
            path = _get_store_path()
            if path.exists():
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        _STORE["keys"] = data.get("keys", {}) if isinstance(data.get("keys"), dict) else {}
                        _STORE["users"] = data.get("users", {}) if isinstance(data.get("users"), dict) else {}
                        _STORE["schedules"] = data.get("schedules", {}) if isinstance(data.get("schedules"), dict) else {}
            _LOADED = True
            _LAST_SYNC_TS = now
        except Exception as exc:
            print(f"[AccessControl] Error loading store: {exc}")
        return _STORE


def _save_store() -> bool:
    """Persist the store. Returns False when the save did not land (local
    write failed, cloud load previously failed, or cloud save failed) so
    callers can surface it instead of reporting false success."""
    global _STORE, _LAST_SYNC_TS
    with _STORE_LOCK:
        _LAST_SYNC_TS = time.time()
        if os.getenv("PYTEST_CURRENT_TEST"):
            return True
        # 1. Save locally
        local_ok = True
        try:
            path = _get_store_path()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(_STORE, f, indent=2)
        except Exception as exc:
            local_ok = False
            print(f"[AccessControl] Error saving store: {exc}")

        # 2. Save to cloud ONLY if cloud load did not fail (protects cloud state from stale/empty overwrites)
        cloud_configured = bool(
            os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
            and os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        )
        if not cloud_configured:
            return local_ok
        if _AC_CLOUD_LOAD_FAILED:
            print("[AccessControl] Skipping cloud save because cloud load failed (protecting cloud state).")
            return False
        return _save_to_cloud(_STORE) and local_ok

try:
    _load_store()
except Exception:
    pass


def _clean_target(target: int | str | None) -> str:
    """Strips whitespace, @ signs, angle brackets <>, quotes, and punctuation."""
    if target is None:
        return ""
    s = str(target)
    if not s:
        return ""
    t = s.strip().strip("<>\"'").lstrip("@").strip("<>\"'").strip()
    return t


def is_admin(chat_id: int | str | None) -> bool:
    if chat_id is None:
        return False
    try:
        clean_id = _clean_target(str(chat_id))
        if not clean_id or not clean_id.lstrip("-").isdigit():
            return False
        return int(clean_id) in _parse_admin_ids()
    except (ValueError, TypeError):
        return False


def parse_duration_strict(duration_str: str) -> tuple[int | None, str] | None:
    """
    Strictly parses duration strings like '1d', '7d', '30d', '6m', 'lifetime'.
    Returns (days_or_None, label) or None if invalid.
    """
    s = _clean_target(duration_str).lower()
    if not s:
        return None
    if s in ("lifetime", "perm", "permanent", "unlimited"):
        return None, "Lifetime"
    m_day = re.fullmatch(r"(\d+)\s*(?:d|day|days)?", s)
    if m_day:
        days = int(m_day.group(1))
        if days <= 0:
            return None
        return days, f"{days} Day{'s' if days != 1 else ''}"
    m_month = re.fullmatch(r"(\d+)\s*(?:m|month|months)", s)
    if m_month:
        months = int(m_month.group(1))
        if months <= 0:
            return None
        days = months * 30
        return days, f"{months} Month{'s' if months > 1 else ''}"
    return None


def parse_duration(duration_str: str) -> tuple[int | None, str]:
    """
    Parses duration string like '1d', '7d', '30d', '90d', '365d', 'lifetime'.
    Returns (days, label), defaulting unrecognized strings to 30 Days cleanly.
    """
    parsed = parse_duration_strict(duration_str)
    if parsed is not None:
        return parsed
    return 30, "30 Days"


_POLY_TIER_ALIASES = ("poly", "polymarket", "kalshi", "predict", "prediction", "predictions", "p", "k")
_BOTH_TIER_ALIASES = ("both", "all", "bundle", "full", "vip_all", "b")
_CRYPTO_TIER_ALIASES = ("crypto", "c")


def is_valid_tier_token(tier_str: str | None) -> bool:
    if not tier_str:
        return False
    s = _clean_target(str(tier_str)).lower()
    return s in (_POLY_TIER_ALIASES + _BOTH_TIER_ALIASES + _CRYPTO_TIER_ALIASES)


TIER_LABELS = {
    "crypto": "📈 Crypto & Memecoins Only",
    "poly": "🔮 Kalshi Predictions Only",
    "both": "👑 All-Access Bundle (Crypto + Predictions)",
}


def normalize_access_tier(tier_str: str | None) -> str:
    if not tier_str:
        return "crypto"
    s = _clean_target(str(tier_str)).lower()
    if s in _POLY_TIER_ALIASES:
        return "poly"
    if s in _BOTH_TIER_ALIASES:
        return "both"
    return "crypto"


def format_tier_label(tier_str: str | None) -> str:
    t = normalize_access_tier(tier_str)
    return TIER_LABELS.get(t, TIER_LABELS["crypto"])


@_locked_mutation(("", _STORE_BUSY_MSG))
def generate_key(duration_str: str = "30d", note: str = "", access_tier: str | None = None) -> tuple[str, str]:
    """
    Generates a unique VIP key and saves it to the store.
    Supports 3 tiers: 'crypto' (default), 'poly', and 'both'.
    If `access_tier` is not explicitly passed, checks if the first word of `note` is a tier keyword.
    Returns (key_code, duration_label).
    """
    with _STORE_LOCK:
        _load_store(force=True)
        days, label = parse_duration(duration_str)

        resolved_tier = "crypto"
        clean_note = note.strip() if note else ""
        if access_tier:
            resolved_tier = normalize_access_tier(access_tier)
        elif clean_note:
            first_word = clean_note.split()[0].lower()
            if is_valid_tier_token(first_word):
                resolved_tier = normalize_access_tier(first_word)
                clean_note = " ".join(clean_note.split()[1:]).strip()

        dur_tag = "LIFE" if days is None else f"{days}D"
        tier_tag = ""
        if resolved_tier == "poly":
            tier_tag = "POLY-"
        elif resolved_tier == "both":
            tier_tag = "BOTH-"

        # 64-bit random part (was 24-bit, brute-forceable); never overwrite
        # an existing key on collision.
        key_code = ""
        for _attempt in range(20):
            candidate = f"VIP-{tier_tag}{secrets.token_hex(8).upper()}-{dur_tag}"
            if candidate not in _STORE["keys"]:
                key_code = candidate
                break
        if not key_code:
            return "", "❌ Could not generate a unique key. Please try again."

        _STORE["keys"][key_code] = {
            "key": key_code,
            "days": days,
            "label": label,
            "access_tier": resolved_tier,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "note": clean_note,
            "status": "unused",
            "used_by": None,
            "used_at": None,
        }
        if _save_store() is False:
            del _STORE["keys"][key_code]
            return "", "❌ Failed to save the new key. Please try again."
        return key_code, label


def _lookup_and_migrate_user(clean_id: str, user_info: dict | None = None) -> dict | None:
    """Resolve user by numeric ID or migrate an @username pre-ban/pre-grant placeholder."""
    user = _STORE["users"].get(clean_id)
    if user is not None:
        return user
    uname = _clean_target(str((user_info or {}).get("username") or "")).lower()
    if not uname or uname == "unknown":
        return None
    for existing_key, entry in list(_STORE["users"].items()):
        if str(existing_key).lstrip("-").isdigit():
            continue
        entry_uname = _clean_target(str(entry.get("username") or existing_key)).lower()
        if entry_uname == uname:
            migrated = dict(entry)
            migrated["chat_id"] = clean_id
            migrated["username"] = (user_info or {}).get("username") or entry.get("username", uname)
            if (user_info or {}).get("first_name"):
                migrated["first_name"] = user_info["first_name"]
            _STORE["users"][clean_id] = migrated
            del _STORE["users"][existing_key]
            _save_store()
            return _STORE["users"][clean_id]
    return None


def redeem_key(chat_id: int | str, user_info: dict, key_code: str) -> tuple[bool, str]:
    """
    Redeems a VIP key for a given user and sets/upgrades their access_tier ('crypto', 'poly', or 'both').
    """
    chat_id_str = _clean_target(str(chat_id))
    key_clean = _clean_target(key_code).upper()
    if not key_clean:
        return False, "❌ Invalid Activation Key. Please double check the code."
    if _redeem_throttled(chat_id_str):
        return False, "🚫 Too many failed key attempts. Please wait 10 minutes and try again."

    lock_key = f"ac_redeem:{key_clean}"
    if not acquire_redis_lock(lock_key, ttl_seconds=10, fail_closed_on_error=True):
        return False, "⏳ Key redemption is in progress. Please try again in a moment."

    try:
        with _STORE_LOCK:
            _load_store(force=True)
            existing = _lookup_and_migrate_user(chat_id_str, user_info)
            if existing and existing.get("status") == "revoked":
                return False, "🚫 <b>Account Revoked:</b> Your access has been terminated by the Administrator and cannot redeem keys."

            if key_clean not in _STORE["keys"]:
                _record_redeem_failure(chat_id_str)
                return False, "❌ Invalid Activation Key. Please double check the code."

            key_data = _STORE["keys"][key_clean]
            if key_data["status"] != "unused":
                _record_redeem_failure(chat_id_str)
                used_date = key_data.get("used_at", "earlier")
                return False, f"❌ This Activation Key has already been redeemed on {used_date}."

            now = datetime.now(timezone.utc)
            days = key_data["days"]
            new_tier = normalize_access_tier(key_data.get("access_tier", "crypto"))

            is_currently_active = False
            if existing and existing.get("status") == "active":
                exp_ts = existing.get("expires_ts")
                if exp_ts is None or exp_ts > time.time():
                    is_currently_active = True

            if is_currently_active:
                old_tier = normalize_access_tier(existing.get("access_tier", "crypto"))
                final_tier = "both" if old_tier != new_tier else new_tier
            else:
                final_tier = new_tier

            # Preserve Lifetime status whenever user already has active Lifetime access
            existing_is_lifetime = is_currently_active and existing is not None and existing.get("expires_ts") is None
            if days is None or existing_is_lifetime:
                expires_at_str = "Never (Lifetime)"
                expires_ts = None
                plan_label = "Lifetime" if existing_is_lifetime else key_data["label"]
            else:
                if is_currently_active and existing and existing.get("expires_ts"):
                    current_exp = datetime.fromtimestamp(existing["expires_ts"], tz=timezone.utc)
                    base_date = max(now, current_exp)
                else:
                    base_date = now

                exp_date = base_date + timedelta(days=days)
                expires_at_str = exp_date.strftime("%Y-%m-%d %H:%M:%S UTC")
                expires_ts = exp_date.timestamp()
                plan_label = key_data["label"]

            key_data["status"] = "redeemed"
            key_data["used_by"] = chat_id_str
            key_data["used_at"] = now.strftime("%Y-%m-%d %H:%M:%S UTC")

            _STORE["users"][chat_id_str] = {
                "chat_id": chat_id_str,
                "username": user_info.get("username", existing.get("username", "Unknown") if existing else "Unknown"),
                "first_name": user_info.get("first_name", existing.get("first_name", "User") if existing else "User"),
                "plan_label": plan_label,
                "access_tier": final_tier,
                "activated_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "expires_at": expires_at_str,
                "expires_ts": expires_ts,
                "status": "active",
                "key_used": key_clean,
                "last_active": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            }
            _save_store()

            _clear_redeem_failures(chat_id_str)
            tier_display = format_tier_label(final_tier)
            return True, (
                f"🎉 <b>Access Activated Successfully!</b>\n\n"
                f"• <b>Package:</b> <b>{html.escape(tier_display)}</b>\n"
                f"• <b>Duration:</b> {html.escape(plan_label)}\n"
                f"• <b>Expires:</b> <code>{html.escape(expires_at_str)}</code>\n\n"
                f"Type <code>/menu</code> to open your interactive dashboard!"
            )
    finally:
        release_redis_lock(lock_key)


def get_user_access_tier(chat_id: int | str) -> str:
    """
    Returns the active access tier for a user: 'both', 'crypto', 'poly', or 'none'.
    Existing subscribers without an explicit 'access_tier' field default to 'crypto'.
    Master Admin always receives 'both'.
    """
    clean_id = _clean_target(str(chat_id))
    if is_admin(clean_id):
        return "both"
    with _STORE_LOCK:
        _load_store()
        user = _STORE["users"].get(clean_id)
        if not user or user.get("status") != "active":
            return "none"
        exp_ts = user.get("expires_ts")
        if exp_ts is not None and time.time() > exp_ts:
            return "none"
        return normalize_access_tier(user.get("access_tier", "crypto"))


def is_user_authorized(
    chat_id: int | str,
    user_info: dict | None = None,
    required_tier: str | None = None,
) -> tuple[bool, str]:
    """
    Checks if a user is authorized to use the bot and automatically
    logs ALL visitors into the user database for tracking.
    If `required_tier` ('crypto' or 'poly') is specified, also verifies that the user's
    subscription includes that specific engine ('both' unlocks both engines).
    """
    clean_id = _clean_target(str(chat_id))
    from_id = _clean_target(str(user_info.get("id"))) if user_info and user_info.get("id") else ""

    if is_admin(clean_id) or (from_id and is_admin(from_id)):
        return True, "Admin"

    with _STORE_LOCK:
        _load_store()
        user = _lookup_and_migrate_user(clean_id, user_info)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        if not user:
            _STORE["users"][clean_id] = {
                "chat_id": clean_id,
                "username": user_info.get("username", "Unknown") if user_info else "Unknown",
                "first_name": user_info.get("first_name", "Visitor") if user_info else "Visitor",
                "plan_label": "No Key (Pending)",
                "access_tier": "none",
                "activated_at": now_str,
                "expires_at": "N/A",
                "expires_ts": None,
                "status": "pending",
                "key_used": "None",
                "last_active": now_str,
            }
            _save_store()
            return False, "unregistered"

        if user_info:
            user["last_active"] = now_str
            if user_info.get("username"):
                user["username"] = user_info["username"]
            if user_info.get("first_name"):
                user["first_name"] = user_info["first_name"]

        if user.get("status") == "revoked":
            return False, "revoked"

        if user.get("status") == "pending":
            return False, "unregistered"

        expires_ts = user.get("expires_ts")
        if expires_ts is not None:
            if time.time() > expires_ts:
                user["status"] = "expired"
                _save_store()
                return False, "expired"

        if required_tier:
            req = normalize_access_tier(required_tier)
            user_tier = normalize_access_tier(user.get("access_tier", "crypto"))
            if user_tier != "both" and user_tier != req:
                return False, f"tier_locked:{user_tier}"

        return True, "active"


@_locked_mutation((False, _STORE_BUSY_MSG))
def revoke_user(target: str) -> tuple[bool, str]:
    """
    Revokes / terminates access for ANY user by Chat ID or @username.
    """
    target_clean = _clean_target(target).lower()
    if not target_clean:
        return False, "Please specify a valid user ID or username to revoke."

    with _STORE_LOCK:
        _load_store(force=True)
        found_id = None
        for cid, u in list(_STORE["users"].items()):
            if cid.lower() == target_clean or (u.get("username") and u.get("username").lower() == target_clean):
                found_id = cid
                break

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        if not found_id:
            found_id = target_clean
            _STORE["users"][found_id] = {
                "chat_id": found_id,
                "username": target_clean if not target_clean.lstrip("-").isdigit() else "Unknown",
                "first_name": "Revoked User",
                "plan_label": "Revoked",
                "access_tier": "none",
                "activated_at": now_str,
                "expires_at": "Revoked",
                "expires_ts": None,
                "status": "revoked",
                "key_used": "Banned",
                "last_active": now_str,
                "revoked_at": now_str,
            }
            if _save_store() is False:
                return False, "❌ Failed to save the revocation. Please try again."
            return True, f"🚫 Access for <code>{html.escape(found_id)}</code> has been <b>REVOKED & BANNED</b>."

        user = _STORE["users"][found_id]
        user["status"] = "revoked"
        user["revoked_at"] = now_str
        if _save_store() is False:
            return False, "❌ Failed to save the revocation. Please try again."

        raw_name = f"@{user.get('username')}" if user.get("username") and user.get("username") != "Unknown" else user.get("first_name", found_id)
        safe_name = html.escape(str(raw_name))
        safe_id = html.escape(str(found_id))
        return True, f"🚫 Access for <b>{safe_name}</b> (ID: <code>{safe_id}</code>) has been <b>REVOKED & BANNED</b>."


@_locked_mutation((False, _STORE_BUSY_MSG))
def unban_user(target: str) -> tuple[bool, str]:
    """
    Unbans / restores access for a previously revoked user by Chat ID or @username.
    """
    target_clean = _clean_target(target).lower()
    if not target_clean:
        return False, "Please specify a valid user ID or username to unban."

    with _STORE_LOCK:
        _load_store(force=True)
        found_id = None
        for cid, u in list(_STORE["users"].items()):
            if cid.lower() == target_clean or (u.get("username") and u.get("username").lower() == target_clean):
                found_id = cid
                break

        if not found_id:
            return False, f"User '{html.escape(target)}' not found in the database."

        user = _STORE["users"][found_id]
        if user.get("status") != "revoked":
            return False, f"User is not revoked (current status: {html.escape(str(user.get('status')))})."

        expires_ts = user.get("expires_ts")
        is_lifetime_user = (
            expires_ts is None
            and (
                str(user.get("expires_at") or "").lower().startswith("never")
                or str(user.get("plan_label") or "").lower() == "lifetime"
            )
            and str(user.get("access_tier") or "none") in ("crypto", "poly", "both")
        )
        if is_lifetime_user:
            user["status"] = "active"
            status_msg = "Active Lifetime access restored"
        elif expires_ts and expires_ts > time.time():
            user["status"] = "active"
            status_msg = f"Active access restored (Expires on {html.escape(str(user.get('expires_at')))})"
        else:
            user["status"] = "pending"
            status_msg = "Unbanned (User can now redeem a key or receive an admin grant)"

        if _save_store() is False:
            return False, "❌ Failed to save the restore. Please try again."
        raw_name = f"@{user.get('username')}" if user.get("username") and user.get("username") != "Unknown" else user.get("first_name", found_id)
        safe_name = html.escape(str(raw_name))
        safe_id = html.escape(str(found_id))
        return True, f"✅ Access for <b>{safe_name}</b> (ID: <code>{safe_id}</code>) has been <b>RESTORED</b>.\n• {status_msg}"


@_locked_mutation((False, _STORE_BUSY_MSG))
def grant_user(
    target: str,
    duration_str: str = "30d",
    admin_note: str = "Admin Grant",
    access_tier: str = "crypto",
) -> tuple[bool, str]:
    """
    Directly grants or extends access for a user without needing a key.
    Supports access_tier: 'crypto' (default), 'poly', or 'both'.
    """
    target_clean = _clean_target(target)
    if not target_clean:
        return False, "Please specify a valid user ID or username."

    with _STORE_LOCK:
        _load_store(force=True)
        days, label = parse_duration(duration_str)
        resolved_tier = normalize_access_tier(access_tier)

        now = datetime.now(timezone.utc)
        if days is None:
            expires_at_str = "Never (Lifetime)"
            expires_ts = None
        else:
            exp_date = now + timedelta(days=days)
            expires_at_str = exp_date.strftime("%Y-%m-%d %H:%M:%S UTC")
            expires_ts = exp_date.timestamp()

        found_id = target_clean if target_clean.lstrip("-").isdigit() else None
        if not found_id:
            for cid, u in list(_STORE["users"].items()):
                if u.get("username") and u.get("username").lower() == target_clean.lower():
                    found_id = cid
                    break

        if not found_id:
            found_id = target_clean.lower()

        prev = _STORE["users"].get(found_id, {})
        uname = prev.get("username", target_clean if not found_id.lstrip("-").isdigit() else "Unknown")
        _STORE["users"][found_id] = {
            "chat_id": found_id,
            "username": uname,
            "first_name": prev.get("first_name", "Granted User"),
            "plan_label": label,
            "access_tier": resolved_tier,
            "activated_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "expires_at": expires_at_str,
            "expires_ts": expires_ts,
            "status": "active",
            "key_used": admin_note,
            "last_active": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        if _save_store() is False:
            return False, "❌ Failed to save the grant. Please try again."
        safe_id = html.escape(str(found_id))
        safe_label = html.escape(str(label))
        safe_tier = html.escape(format_tier_label(resolved_tier))
        safe_exp = html.escape(str(expires_at_str))
        return True, f"✅ Access granted to ID <code>{safe_id}</code> ({safe_label} — <b>{safe_tier}</b>, expires: <code>{safe_exp}</code>)."


def list_users_report() -> str:
    """
    Formats clean Telegram report of ALL users (Active VIPs, Pending Visitors, Expired, Revoked).
    """
    with _STORE_LOCK:
        _load_store()
        users = dict(_STORE["users"])
        if not users:
            return "👥 <b>All Bot Users:</b>\n\n<i>No accounts have messaged the bot yet.</i>"

    active_users = []
    pending_users = []
    expired_users = []
    revoked_users = []

    for cid, u in users.items():
        st = u.get("status", "pending")
        if st == "active":
            if u.get("expires_ts") and u.get("expires_ts") <= time.time():
                expired_users.append((cid, u))
            else:
                active_users.append((cid, u))
        elif st == "revoked":
            revoked_users.append((cid, u))
        elif st == "expired":
            expired_users.append((cid, u))
        else:
            pending_users.append((cid, u))

    lines = [
        "👥 <b>Full User Dashboard & Access Tracker</b>",
        f"• <b>Total Tracked Accounts:</b> <code>{len(users)}</code>",
        f"• 🟢 <b>VIP Active:</b> <code>{len(active_users)}</code>",
        f"• 🔒 <b>Pending Visitors:</b> <code>{len(pending_users)}</code>",
        f"• ⏳ <b>Expired:</b> <code>{len(expired_users)}</code>",
        f"• 🚫 <b>Revoked / Banned:</b> <code>{len(revoked_users)}</code>",
        "",
    ]

    if active_users:
        lines.append("🟢 <b>Active VIP Subscribers:</b>")
        for cid, u in active_users:
            raw_name = f"@{u.get('username')}" if u.get("username") and u.get("username") != "Unknown" else u.get("first_name", "User")
            safe_name = html.escape(str(raw_name))
            safe_id = html.escape(str(cid))
            safe_plan = html.escape(str(u.get("plan_label", "VIP")))
            tier_tag = normalize_access_tier(u.get("access_tier", "crypto")).upper()
            safe_exp = html.escape(str(u.get("expires_at", "N/A")))
            safe_last = html.escape(str(u.get("last_active", "N/A")))
            lines.append(f"• <b>{safe_name}</b> (<code>{safe_id}</code>) — {safe_plan} [<b>{tier_tag}</b>]")
            lines.append(f"  Expires: <code>{safe_exp}</code> | Seen: {safe_last}")
        lines.append("")

    if pending_users:
        lines.append("🔒 <b>Visitors (No Key / Pending):</b>")
        for cid, u in pending_users[-10:]:
            raw_name = f"@{u.get('username')}" if u.get("username") and u.get("username") != "Unknown" else u.get("first_name", "User")
            safe_name = html.escape(str(raw_name))
            safe_id = html.escape(str(cid))
            safe_last = html.escape(str(u.get("last_active", "N/A")))
            lines.append(f"• <b>{safe_name}</b> (ID: <code>{safe_id}</code>) — Last seen: {safe_last}")
        lines.append("")

    if expired_users:
        lines.append("⏳ <b>Expired Accounts:</b>")
        for cid, u in expired_users[-5:]:
            raw_name = f"@{u.get('username')}" if u.get("username") and u.get("username") != "Unknown" else u.get("first_name", "User")
            safe_name = html.escape(str(raw_name))
            safe_id = html.escape(str(cid))
            safe_exp = html.escape(str(u.get("expires_at", "N/A")))
            lines.append(f"• <b>{safe_name}</b> (<code>{safe_id}</code>) — Expired: {safe_exp}")
        lines.append("")

    if revoked_users:
        lines.append("🚫 <b>Revoked / Banned Users:</b>")
        for cid, u in revoked_users[-5:]:
            raw_name = f"@{u.get('username')}" if u.get("username") and u.get("username") != "Unknown" else u.get("first_name", "User")
            safe_name = html.escape(str(raw_name))
            safe_id = html.escape(str(cid))
            lines.append(f"• <b>{safe_name}</b> (<code>{safe_id}</code>) — Revoked")
        lines.append("")

    lines.append("<b>Admin Quick Actions:</b>")
    lines.append("• Terminate user: <code>/revoke 123456789</code>")
    lines.append("• Grant Crypto: <code>/grant 123456789 30d crypto</code>")
    lines.append("• Grant Predictions: <code>/grant 123456789 30d poly</code>")
    lines.append("• Grant Both: <code>/grant 123456789 30d both</code>")

    return "\n".join(lines).strip()


def list_keys_report() -> str:
    """
    Formats report of all generated keys for the Admin.
    """
    with _STORE_LOCK:
        _load_store()
        keys = dict(_STORE["keys"])
    if not keys:
        return "🔑 <b>VIP Activation Keys:</b>\n\n<i>No keys generated yet. Use <code>/genkey &lt;duration&gt; [crypto|poly|both]</code> to create one.</i>"

    unused = [k for k in keys.values() if k.get("status") == "unused"]
    redeemed = [k for k in keys.values() if k.get("status") == "redeemed"]

    lines = [
        "🔑 <b>VIP Activation Keys</b>",
        f"• <b>Available (Unused):</b> <code>{len(unused)}</code>",
        f"• <b>Redeemed:</b> <code>{len(redeemed)}</code>",
        "",
    ]

    if unused:
        lines.append("<b>Available Keys (Ready to distribute):</b>")
        for k in unused[-10:]:
            tier_tag = normalize_access_tier(k.get("access_tier", "crypto")).upper()
            note_str = f" ({html.escape(k['note'])})" if k.get("note") else ""
            lines.append(f"• <code>{html.escape(k['key'])}</code> — <b>{html.escape(k['label'])}</b> [<b>{tier_tag}</b>]{note_str}")
        lines.append("")

    if redeemed:
        lines.append("<b>Recently Redeemed:</b>")
        for k in redeemed[-5:]:
            tier_tag = normalize_access_tier(k.get("access_tier", "crypto")).upper()
            lines.append(f"• <code>{html.escape(k['key'])}</code> [{tier_tag}] — Used by <code>{html.escape(str(k.get('used_by')))}</code> on {html.escape(str(k.get('used_at')))}")

    return "\n".join(lines).strip()


def get_user_plan_report(chat_id: int | str) -> str:
    """
    Formats plan status for a user viewing /myplan.
    """
    clean_id = _clean_target(str(chat_id))
    if is_admin(clean_id):
        return (
            "👑 <b>Account Status: Master Administrator</b>\n\n"
            "• <b>Privilege:</b> Permanent Full Access (Crypto + Kalshi Predictions)\n"
            "• <b>Admin Controls:</b> <code>/genkey</code>, <code>/users</code>, <code>/revoke</code>, <code>/unban</code>, <code>/grant</code>, <code>/keys</code>, <code>/broadcast</code>, <code>/schedule</code>, <code>/schedules</code>"
        )

    with _STORE_LOCK:
        _load_store()
        user = _STORE["users"].get(clean_id)
    if not user:
        return (
            "🔒 <b>No Active Subscription</b>\n\n"
            "You do not have an active VIP access key.\n"
            "To activate your account, use: <code>/redeem &lt;YOUR_KEY&gt;</code>\n"
            "Contact the Admin to obtain an activation key."
        )

    status = user.get("status", "unknown")
    if status == "revoked":
        return "🚫 <b>Account Status: Revoked</b>\n\nYour access has been terminated by the Administrator."

    expires_ts = user.get("expires_ts")
    if expires_ts and time.time() > expires_ts:
        return (
            f"⏳ <b>Account Status: Expired</b>\n\n"
            f"Your subscription expired on <code>{html.escape(str(user.get('expires_at')))}</code>.\n"
            f"To renew, redeem a new key with <code>/redeem &lt;NEW_KEY&gt;</code>."
        )

    if status == "pending":
        return (
            "🔒 <b>No Active Subscription</b>\n\n"
            "You have not redeemed a VIP key yet.\n"
            "Activate your account with: <code>/redeem &lt;YOUR_KEY&gt;</code>"
        )

    tier_display = format_tier_label(user.get("access_tier", "crypto"))
    return (
        f"✅ <b>VIP Account Active</b>\n\n"
        f"• <b>Package:</b> <b>{html.escape(tier_display)}</b>\n"
        f"• <b>Plan:</b> {html.escape(str(user.get('plan_label')))}\n"
        f"• <b>Expires on:</b> <code>{html.escape(str(user.get('expires_at')))}</code>\n"
        f"• <b>Key Code:</b> <code>{html.escape(str(user.get('key_used')))}</code>\n\n"
        f"Type <code>/menu</code> to open your interactive signal menus!"
    )


def get_broadcast_recipients(only_vip: bool = False) -> list[int]:
    """
    Returns list of chat IDs for broadcasting announcements.
    If only_vip is False, broadcasts to ALL tracked users (VIPs, Visitors, Expired) except Revoked.
    """
    with _STORE_LOCK:
        _load_store()
        ids = set(_parse_admin_ids())

        for cid_str, u in list(_STORE["users"].items()):
            st = u.get("status", "pending")
            if st == "revoked":
                continue

            if only_vip:
                if st == "active":
                    exp_ts = u.get("expires_ts")
                    if not exp_ts or exp_ts > time.time():
                        try:
                            ids.add(int(_clean_target(cid_str)))
                        except ValueError:
                            pass
            else:
                try:
                    ids.add(int(_clean_target(cid_str)))
                except ValueError:
                    pass

    return list(ids)


def get_crypto_signal_recipients() -> list[int]:
    """
    Returns Admin chat IDs + active VIP subscribers whose tier includes 'crypto' ('crypto' or 'both').
    Excludes 'poly'-only, expired, pending, and revoked users.
    """
    with _STORE_LOCK:
        _load_store()
        ids = set(_parse_admin_ids())
        now_ts = time.time()

        for cid_str, u in list(_STORE["users"].items()):
            if u.get("status") != "active":
                continue
            exp_ts = u.get("expires_ts")
            if exp_ts is not None and now_ts > exp_ts:
                continue
            tier = normalize_access_tier(u.get("access_tier", "crypto"))
            if tier not in ("crypto", "both"):
                continue
            try:
                ids.add(int(_clean_target(cid_str)))
            except ValueError:
                pass

    return sorted(ids)


def get_all_active_chat_ids() -> list[int]:
    return get_broadcast_recipients(only_vip=False)


# ===========================================================================
# ⏰ SCHEDULED & RECURRING BROADCASTS ENGINE
# ===========================================================================

def parse_schedule_timing(time_expr: str) -> tuple[float | None, int | None, str, bool]:
    """
    Parses schedule timing expressions:
    - 'in 30m', '2h', '1d', 'in 45s' -> one-time delay
    - 'every 12h', 'every 24h', 'every 1d' -> recurring interval
    - 'daily 08:30', 'daily 08:30 utc', '08:30 utc' -> recurring daily at specific UTC time
    Returns (next_run_ts, interval_seconds, timing_label, is_recurring).
    """
    now = datetime.now(timezone.utc)
    s = _clean_target(time_expr).lower().replace("utc", "").strip()

    # Case 1: Daily at specific time (e.g. 'daily 08:30' or '08:30')
    daily_match = re.search(r"(?:daily\s+)?(\d{1,2}):(\d{2})", s)
    if daily_match and ("every" not in s or "daily" in s):
        hour = int(daily_match.group(1))
        minute = int(daily_match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None, None, "", False
        target_today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target_today <= now:
            target_time = target_today + timedelta(days=1)
        else:
            target_time = target_today

        interval = 86400  # 24 hours
        label = f"Daily at {hour:02d}:{minute:02d} UTC"
        return target_time.timestamp(), interval, label, True

    # Case 2: Recurring interval ('every 12h', 'every 1d', 'every 30m')
    if s.startswith("every"):
        rest = s.replace("every", "").strip()
        num_match = re.search(r"(\d+)\s*([a-zA-Z]+)", rest)
        if num_match:
            val = int(num_match.group(1))
            if val <= 0:
                return None, None, "Invalid Timing", False
            unit = num_match.group(2).lower()
            if unit.startswith("m"):
                sec = val * 60
                unit_label = "Minute" if val == 1 else "Minutes"
            elif unit.startswith("h"):
                sec = val * 3600
                unit_label = "Hour" if val == 1 else "Hours"
            elif unit.startswith("d"):
                sec = val * 86400
                unit_label = "Day" if val == 1 else "Days"
            elif unit.startswith("s"):
                sec = val
                unit_label = "Second" if val == 1 else "Seconds"
            else:
                sec = val * 3600
                unit_label = "Hours"

            next_run = (now + timedelta(seconds=sec)).timestamp()
            label = f"Recurring every {val} {unit_label}"
            return next_run, sec, label, True

    # Case 3: One-time delay ('in 2h', '30m', '1d', 'in 45s')
    clean_once = s.replace("in", "").strip()
    num_match = re.search(r"(\d+)\s*([a-zA-Z]+)", clean_once)
    if num_match:
        val = int(num_match.group(1))
        if val <= 0:
            return None, None, "Invalid Timing", False
        unit = num_match.group(2).lower()
        if unit.startswith("m"):
            sec = val * 60
            unit_label = "Minute" if val == 1 else "Minutes"
        elif unit.startswith("h"):
            sec = val * 3600
            unit_label = "Hour" if val == 1 else "Hours"
        elif unit.startswith("d"):
            sec = val * 86400
            unit_label = "Day" if val == 1 else "Days"
        elif unit.startswith("s"):
            sec = val
            unit_label = "Second" if val == 1 else "Seconds"
        else:
            sec = val * 3600
            unit_label = "Hours"

        next_run = (now + timedelta(seconds=sec)).timestamp()
        label = f"Once in {val} {unit_label}"
        return next_run, None, label, False

    return None, None, "Invalid Timing", False


@_locked_mutation((False, _STORE_BUSY_MSG))
def create_scheduled_broadcast(time_expr: str, message_text: str, target: str = "all") -> tuple[bool, str]:
    """
    Creates and stores a scheduled or recurring broadcast.
    """
    with _STORE_LOCK:
        _load_store(force=True)
        next_run_ts, interval, label, is_recurring = parse_schedule_timing(time_expr)

        if not next_run_ts:
            return False, (
                "⚠️ <b>Invalid Timing Format.</b>\n\n"
                "<b>Valid Examples:</b>\n"
                "• One-time: <code>/schedule in 2h Message</code>\n"
                "• Recurring: <code>/schedule every 24h Message</code>\n"
                "• Daily time: <code>/schedule daily 08:30 Message</code>"
            )

        raw_msg = str(message_text or "").strip()
        if not raw_msg:
            return False, "⚠️ Please provide a message text for the scheduled broadcast."

        sched_id = f"SB-{secrets.token_hex(2).upper()}"
        next_date_str = datetime.fromtimestamp(next_run_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        _STORE["schedules"][sched_id] = {
            "id": sched_id,
            "message": raw_msg,
            "target": target.lower(),
            "is_recurring": is_recurring,
            "interval_seconds": interval,
            "timing_label": label,
            "next_run_ts": next_run_ts,
            "next_run_str": next_date_str,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "status": "active",
            "executions_count": 0,
            "last_executed_at": None,
        }
        if _save_store() is False:
            del _STORE["schedules"][sched_id]
            return False, "❌ Failed to save the schedule. Please try again."

        safe_id = html.escape(sched_id)
        safe_label = html.escape(label)
        safe_date = html.escape(next_date_str)
        safe_preview = html.escape(raw_msg[:100] + ("..." if len(raw_msg) > 100 else ""))

        rec_type = "🔁 <b>Recurring Schedule Created</b>" if is_recurring else "⏰ <b>One-Time Schedule Created</b>"

        return True, (
            f"{rec_type}\n\n"
            f"• <b>ID:</b> <code>{safe_id}</code>\n"
            f"• <b>Timing:</b> {safe_label}\n"
            f"• <b>First Run:</b> <code>{safe_date}</code>\n"
            f"• <b>Audience:</b> <code>{target.upper()}</code>\n"
            f"• <b>Message:</b> <i>'{safe_preview}'</i>\n\n"
            f"<i>To cancel anytime: <code>/cancelschedule {safe_id}</code></i>"
        )


def cancel_schedule(sched_id: str) -> tuple[bool, str]:
    """
    Cancels and deletes a scheduled broadcast.
    """
    with _STORE_LOCK:
        _load_store(force=True)
        clean_id = _clean_target(sched_id).upper()

        if clean_id not in _STORE["schedules"]:
            return False, f"Schedule ID <code>{html.escape(clean_id)}</code> not found."

        sched = _STORE["schedules"][clean_id]
        del _STORE["schedules"][clean_id]
        _save_store()

        return True, f"🗑️ Scheduled broadcast <code>{html.escape(clean_id)}</code> (<i>{html.escape(sched.get('timing_label', ''))}</i>) has been <b>CANCELLED</b>."


def list_schedules_report() -> str:
    """
    Lists all active and recent scheduled broadcasts.
    """
    with _STORE_LOCK:
        _load_store()
        schedules = dict(_STORE.get("schedules", {}))
    if not schedules:
        return (
            "⏰ <b>Scheduled Broadcasts Dashboard</b>\n\n"
            "<i>No broadcasts currently scheduled.</i>\n\n"
            "<b>To schedule an announcement:</b>\n"
            "• <code>/schedule in 2h &lt;message&gt;</code>\n"
            "• <code>/schedule every 24h &lt;message&gt;</code>\n"
            "• <code>/schedule daily 08:30 &lt;message&gt;</code>"
        )

    lines = [
        "⏰ <b>Scheduled Broadcasts Dashboard</b>",
        f"• <b>Total Active Schedules:</b> <code>{len(schedules)}</code>",
        "",
    ]

    for sid, s in schedules.items():
        emoji = "🔁" if s.get("is_recurring") else "⏰"
        safe_id = html.escape(sid)
        safe_label = html.escape(str(s.get("timing_label", "Scheduled")))
        safe_next = html.escape(str(s.get("next_run_str", "N/A")))
        safe_msg = html.escape(str(s.get("message", "")[:80]) + ("..." if len(str(s.get("message", ""))) > 80 else ""))
        exec_count = s.get("executions_count", 0)

        lines.append(f"{emoji} <b>{safe_id}</b> — {safe_label}")
        lines.append(f"   • Next run: <code>{safe_next}</code> | Sent: {exec_count} times")
        lines.append(f"   • Message: <i>'{safe_msg}'</i>")
        lines.append(f"   • Cancel: <code>/cancelschedule {safe_id}</code>")
        lines.append("")

    return "\n".join(lines).strip()


def process_due_broadcasts() -> list[dict]:
    """
    Checks and executes any due scheduled broadcasts.
    Dispatches Telegram messages and advances recurring schedules.
    """
    from bot.telegram import send_telegram_message

    if not acquire_redis_lock("ac_sched_run", ttl_seconds=10, fail_closed_on_error=True):
        return []

    try:
        with _STORE_LOCK:
            _load_store(force=True)
            schedules = _STORE.get("schedules", {})
            if not schedules:
                return []

            now_ts = time.time()
            now_dt = datetime.now(timezone.utc)
            executed = []
            to_delete = []

            for sid, s in list(schedules.items()):
                if s.get("status") != "active":
                    continue

                next_ts = s.get("next_run_ts", float("inf"))
                if now_ts >= next_ts:
                    if not acquire_redis_lock(f"ac_sched:{sid}:{int(next_ts)}", ttl_seconds=60, fail_closed_on_error=True):
                        continue
                    raw_msg = s.get("message", "")
                    safe_msg = html.escape(raw_msg)
                    broadcast_text = f"📢 <b>ADMIN ANNOUNCEMENT</b>\n\n{safe_msg}"

                    target = s.get("target", "all")
                    recipients = get_broadcast_recipients(only_vip=(target == "vip"))

                    sent_count = 0
                    for cid in recipients:
                        try:
                            if send_telegram_message(broadcast_text, chat_id=cid) is True:
                                sent_count += 1
                            time.sleep(0.04)
                        except Exception as exc:
                            print(f"[ScheduledBroadcast] Error sending to {cid}: {exc}")

                    s["executions_count"] = s.get("executions_count", 0) + 1
                    s["last_executed_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S UTC")

                    executed.append({
                        "id": sid,
                        "sent_count": sent_count,
                        "label": s.get("timing_label"),
                    })

                    interval = int(s.get("interval_seconds") or 0)
                    if s.get("is_recurring") and interval > 0:
                        next_run = float(s["next_run_ts"]) + interval
                        while next_run <= now_ts:
                            next_run += interval
                        s["next_run_ts"] = next_run
                        s["next_run_str"] = datetime.fromtimestamp(next_run, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                    else:
                        s["status"] = "completed"
                        to_delete.append(sid)

            for sid in to_delete:
                del schedules[sid]

            if executed:
                _save_store()

            return executed
    finally:
        release_redis_lock("ac_sched_run")
