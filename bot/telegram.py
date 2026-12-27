import json
import os
import re
import requests
from dotenv import load_dotenv
from bot.web_security import sanitize_secrets


def telegram_request(method: str, payload: dict | None = None, timeout: int | tuple = 15) -> dict:
    load_dotenv()

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    url = f"https://api.telegram.org/bot{token}/{method}"
    response = requests.post(url, json=payload or {}, timeout=timeout)

    if not response.ok:
        try:
            err_data = response.json()
            description = err_data.get("description", f"HTTP {response.status_code}")
        except Exception:
            description = f"HTTP {response.status_code}"
        raise RuntimeError(f"Telegram API error ({description})")

    return response.json()


MAX_TELEGRAM_TEXT_LENGTH = 4000


_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z0-9]+)([^>]*)>")


def _split_telegram_message(text: str, max_len: int = MAX_TELEGRAM_TEXT_LENGTH) -> list[str]:
    """Splits oversized Telegram messages safely under the 4096-char limit without breaking HTML tags/entities."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len

        # Avoid splitting inside an unclosed '<...>' HTML tag or '&...;' HTML entity
        lt_pos = remaining.rfind("<", 0, split_at)
        gt_pos = remaining.rfind(">", 0, split_at)
        if lt_pos > gt_pos and lt_pos > 0:
            split_at = lt_pos
        else:
            amp_pos = remaining.rfind("&", max(0, split_at - 12), split_at)
            semi_pos = remaining.rfind(";", max(0, split_at - 12), split_at)
            if amp_pos > semi_pos and amp_pos > 0:
                split_at = amp_pos

        if split_at <= 0:
            split_at = max_len

        chunk = remaining[:split_at].rstrip()
        remaining = remaining[split_at:].strip()

        # Close any open inline tags on this chunk and reopen them cleanly in the next chunk
        open_tags: list[tuple[str, str]] = []
        for m in _HTML_TAG_RE.finditer(chunk):
            is_close = bool(m.group(1))
            tag = m.group(2).lower()
            attrs = m.group(3)
            if not is_close:
                open_tags.append((tag, attrs))
            else:
                for idx in range(len(open_tags) - 1, -1, -1):
                    if open_tags[idx][0] == tag:
                        open_tags.pop(idx)
                        break

        if open_tags:
            chunk = chunk + "".join(f"</{tag}>" for tag, _ in reversed(open_tags))
            if remaining:
                remaining = "".join(f"<{tag}{attrs}>" for tag, attrs in open_tags) + remaining

        if chunk:
            chunks.append(chunk)

    if remaining.strip():
        chunks.append(remaining)
    return chunks or [text[:max_len]]


def _resolve_target_chat_ids(chat_id: str | int | None) -> list[str | int]:
    raw_target = chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID")
    if raw_target is None or raw_target == "":
        return []
    if isinstance(raw_target, int):
        return [raw_target]
    raw_str = str(raw_target).strip().strip("<>\"'")
    if not raw_str:
        return []
    if "," in raw_str:
        targets: list[str | int] = []
        for part in raw_str.split(","):
            clean = part.strip().strip("<>\"'")
            if clean:
                targets.append(clean)
        return targets
    return [raw_str]


def send_telegram_message(
    message: str,
    chat_id: str | int | None = None,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None,
    timeout: int | float = 15,
) -> bool:
    """Send a message. Returns True only on confirmed delivery to every
    target; False when unconfigured or the API call fails (never raises for
    delivery failures, so callers must check the return value)."""
    load_dotenv()

    targets = _resolve_target_chat_ids(chat_id)
    if not targets:
        print("Telegram chat is not configured. Skipping message.")
        return False

    chunks = _split_telegram_message(str(message))
    for target in targets:
        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            payload = {
                "chat_id": target,
                "text": chunk,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if reply_markup and is_last:
                payload["reply_markup"] = reply_markup

            try:
                telegram_request("sendMessage", payload, timeout=timeout)
            except Exception as exc:
                print(f"[Telegram] sendMessage failed for {target}: {sanitize_secrets(exc)}")
                return False
    return True


def send_telegram_photo(
    photo_bytes: bytes,
    caption: str = "",
    chat_id: str | int | None = None,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None,
    timeout: int | tuple = 20,
) -> dict:
    """Send a generated PNG/JPEG photo buffer via Telegram Bot API sendPhoto."""
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    targets = _resolve_target_chat_ids(chat_id)
    if not targets:
        print("Telegram chat is not configured. Skipping photo.")
        return {}

    last_res: dict = {}
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    for target in targets:
        data: dict[str, str] = {"chat_id": str(target)}
        if caption:
            data["caption"] = caption[:1024]
            if parse_mode:
                data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        files = {"photo": ("flex_pnl.png", photo_bytes, "image/png")}
        resp = requests.post(url, data=data, files=files, timeout=timeout)
        if not resp.ok:
            try:
                desc = resp.json().get("description", f"HTTP {resp.status_code}")
            except Exception:
                desc = f"HTTP {resp.status_code}"
            raise RuntimeError(f"Telegram sendPhoto error ({sanitize_secrets(desc)})")
        last_res = resp.json()
    return last_res


def download_telegram_file_bytes(file_id: str, max_bytes: int = 8_000_000) -> bytes | None:
    """Download a user-uploaded Telegram photo by file_id for custom PnL card backgrounds."""
    clean_fid = str(file_id or "").strip()
    if not clean_fid:
        return None
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        meta = telegram_request("getFile", {"file_id": clean_fid}, timeout=10)
        file_path = str((meta.get("result") or {}).get("file_path") or "").strip().lstrip("/")
        if not file_path:
            return None
        file_size = int((meta.get("result") or {}).get("file_size") or 0)
        if file_size > max_bytes:
            return None
        dl_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        resp = requests.get(dl_url, timeout=12)
        if resp.status_code == 200 and resp.content and len(resp.content) <= max_bytes:
            return resp.content
    except Exception as exc:
        print(f"[TelegramFile] Download error: {sanitize_secrets(exc)}")
    return None


def register_telegram_commands() -> dict:
    """
    Registers command lists with Telegram:
    - Default scope (regular users): signal scanning, account, help commands only.
    - Admin scope (admin chat): full admin suite + signal scanning commands.
    """
    user_commands = [
        {"command": "menu", "description": "📱 Main Menu (Crypto & Prediction Menus)"},
        {"command": "kalshi", "description": "🔮 Scan Top 10 Kalshi Picks (Goat Funded)"},
        {"command": "poly", "description": "🔮 Scan Top 10 Kalshi (5 Sports + 5 Mix)"},
        {"command": "pstatus", "description": "📊 Active Kalshi Bets & Live PnL"},
        {"command": "psummary", "description": "🔮 Kalshi 24h PnL Summary"},
        {"command": "pweekly", "description": "🔮 Kalshi 7-Day PnL Summary"},
        {"command": "pmonthly", "description": "📆 Kalshi Monthly Volume & PnL"},
        {"command": "pwallet", "description": "💼 Kalshi Prediction Wallet & Stats"},
        {"command": "polybet", "description": "💵 Set Prediction Bet Size (/polybet 10)"},
        {"command": "penter", "description": "🎯 Enter Prediction Bet (/penter 1)"},
        {"command": "pclose", "description": "💰 Cash Out Prediction (/pclose 1)"},
        {"command": "pflex", "description": "🔥 Flex Latest Kalshi PnL Card"},
        {"command": "c1", "description": "🚀 Major Cryptos (BTC, ETH, SOL, XRP...)"},
        {"command": "c2", "description": "⚡ High-Momentum Altcoins (BNB, SUI...)"},
        {"command": "m1", "description": "🐶 Top Memes (WIF, PEPE, BONK, SHIB)"},
        {"command": "m2", "description": "🐸 Trending Memes (TRUMP, PENGU...)"},
        {"command": "status", "description": "📊 Live Crypto Positions & Floating PnL"},
        {"command": "summary", "description": "📈 Crypto 24h PnL Summary"},
        {"command": "weekly", "description": "📈 Crypto 7-Day PnL Summary"},
        {"command": "monthly", "description": "📆 Crypto Monthly Volume & PnL"},
        {"command": "enter", "description": "🚀 Enter Crypto Paper Trade (/enter BTC)"},
        {"command": "close", "description": "❌ Close Crypto Paper Trade (/close BTC)"},
        {"command": "flex", "description": "🔥 Flex Latest Crypto PnL Card"},
        {"command": "pnlcard", "description": "🖼️ Customize Flex PnL Card & Picture"},
        {"command": "history", "description": "📜 Recent Crypto Trade History"},
        {"command": "setbalance", "description": "💼 Set Crypto Balance (/setbalance 100)"},
        {"command": "setsize", "description": "⚙️ Set Crypto Margin (/setsize 10)"},
        {"command": "setleverage", "description": "⚡ Set Crypto Leverage (/setleverage 25x)"},
        {"command": "news", "description": "📰 Breaking Catalysts & News Monitor"},
        {"command": "time", "description": "⏰ Recommended Daily Scan Times"},
        {"command": "myplan", "description": "ℹ️ View VIP Subscription Status"},
        {"command": "redeem", "description": "🔑 Activate VIP Key (/redeem KEY)"},
        {"command": "help", "description": "❓ Show Full Help & Command Guide"},
    ]

    admin_commands = [
        {"command": "menu", "description": "📱 Main Menu (Crypto & Prediction Menus)"},
        {"command": "admin", "description": "👑 Master Admin Control Panel"},
        {"command": "kalshi", "description": "🔮 Scan Top 10 Kalshi Picks (Goat Funded)"},
        {"command": "poly", "description": "🔮 Scan Top 10 Kalshi (5 Sports + 5 Mix)"},
        {"command": "pstatus", "description": "📊 Active Kalshi Bets & Live PnL"},
        {"command": "psummary", "description": "🔮 Kalshi 24h PnL Summary"},
        {"command": "pweekly", "description": "🔮 Kalshi 7-Day PnL Summary"},
        {"command": "pmonthly", "description": "📆 Kalshi Monthly Volume & PnL"},
        {"command": "pwallet", "description": "💼 Kalshi Prediction Wallet & Stats"},
        {"command": "polybet", "description": "💵 Set Prediction Bet Size (/polybet 10)"},
        {"command": "penter", "description": "🎯 Enter Prediction Bet (/penter 1)"},
        {"command": "pclose", "description": "💰 Cash Out Prediction (/pclose 1)"},
        {"command": "pflex", "description": "🔥 Flex Latest Kalshi PnL Card"},
        {"command": "preset", "description": "🔄 Reset Prediction Wallet (/preset 100)"},
        {"command": "c1", "description": "🚀 Major Cryptos Scan"},
        {"command": "c2", "description": "⚡ Hot Altcoins Scan"},
        {"command": "m1", "description": "🐶 Top Memes Scan"},
        {"command": "m2", "description": "🐸 Trending Memes Scan"},
        {"command": "status", "description": "📊 Live Crypto Trades & Floating PnL"},
        {"command": "summary", "description": "📈 Crypto 24h PnL Summary"},
        {"command": "weekly", "description": "📈 Crypto 7-Day PnL Summary"},
        {"command": "monthly", "description": "📆 Crypto Monthly Volume & PnL"},
        {"command": "enter", "description": "🚀 Enter Crypto Paper Trade (/enter BTC)"},
        {"command": "close", "description": "❌ Close Crypto Paper Trade (/close BTC)"},
        {"command": "flex", "description": "🔥 Flex Latest Crypto PnL Card"},
        {"command": "pnlcard", "description": "🖼️ Customize Flex PnL Card & Picture"},
        {"command": "history", "description": "📜 Recent Crypto Trade History"},
        {"command": "setbalance", "description": "💼 Set Crypto Balance (/setbalance 100)"},
        {"command": "setsize", "description": "⚙️ Set Crypto Margin (/setsize 10)"},
        {"command": "setleverage", "description": "⚡ Set Crypto Leverage (/setleverage 25x)"},
        {"command": "autopilot", "description": "🤖 Auto-Pilot 24/7 Live Calls (/autopilot)"},
        {"command": "news", "description": "📰 Breaking Catalysts & News Monitor"},
        {"command": "time", "description": "⏰ Recommended Daily Scan Times"},
        {"command": "myplan", "description": "ℹ️ View VIP Subscription Status"},
        {"command": "redeem", "description": "🔑 Activate VIP Key (/redeem KEY)"},
        {"command": "users", "description": "👥 User Dashboard & Access Tracker"},
        {"command": "genkey", "description": "🔑 Generate Key (/genkey 30d crypto|poly|both)"},
        {"command": "grant", "description": "🎁 Direct VIP Grant (/grant id 30d poly)"},
        {"command": "revoke", "description": "🚫 Revoke/Ban User Access"},
        {"command": "unban", "description": "✅ Restore/Unban User Access"},
        {"command": "keys", "description": "🗝️ View Available & Redeemed Keys"},
        {"command": "broadcast", "description": "📢 Instant Announcement to All"},
        {"command": "schedule", "description": "⏰ Schedule Broadcast Alert"},
        {"command": "schedules", "description": "📋 View Active Schedules"},
        {"command": "cancelschedule", "description": "🗑️ Cancel Scheduled Broadcast"},
        {"command": "help", "description": "❓ Show Full Help & Command Guide"},
    ]

    res = {}
    try:
        res["default"] = telegram_request("setMyCommands", {"commands": user_commands, "scope": {"type": "default"}})
    except Exception as exc:
        res["default_error"] = sanitize_secrets(exc)

    from bot.access_control import _parse_admin_ids
    for aid in _parse_admin_ids():
        try:
            res[f"admin_{aid}"] = telegram_request(
                "setMyCommands",
                {"commands": admin_commands, "scope": {"type": "chat", "chat_id": aid}},
            )
        except Exception as exc:
            res[f"admin_{aid}_error"] = sanitize_secrets(exc)

    return res


