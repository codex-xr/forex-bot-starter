import html
import inspect
import math
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.access_control import (
    is_admin,
    is_user_authorized,
    get_user_access_tier,
    format_tier_label,
    normalize_access_tier,
    parse_duration_strict,
    is_valid_tier_token,
    generate_key,
    redeem_key,
    revoke_user,
    unban_user,
    grant_user,
    list_users_report,
    list_keys_report,
    get_user_plan_report,
    get_all_active_chat_ids,
    create_scheduled_broadcast,
    cancel_schedule,
    list_schedules_report,
    process_due_broadcasts,
    _STORE,
)
from bot.web_security import sanitize_secrets
from bot.autopilot import autopilot, record_signal_snapshot, get_signal_snapshot
from bot.market_data import fetch_live_candles
from bot.news_engine import format_news_summary
from bot.paper_engine import (
    open_paper_trade,
    close_paper_trade,
    check_open_trades,
    get_status_report,
    get_daily_summary_report,
    get_weekly_summary_report,
    get_monthly_summary_report,
    get_trade_history_report,
    set_virtual_balance,
    set_trade_size,
    set_leverage,
    close_all_open_trades,
    get_paper_settings,
    reset_trade_history,
    reset_paper_account,
    build_crypto_flex_keyboard,
    _fmt_price,
    _load_paper_store,
)
from bot.pnl_card import (
    _BG_BYTES_CACHE,
    CARD_THEMES,
    DIM_LEVELS,
    clear_custom_card_photo,
    get_pnl_card_config,
    is_awaiting_custom_photo,
    mark_awaiting_custom_photo,
    render_pnl_card_png,
    set_custom_card_photo,
    update_pnl_card_config,
)
from bot import polymarket_engine as _polymarket_engine
from bot.polymarket_engine import (
    scan_polymarket_signals,
    get_cached_signal,
)
from bot.poly_paper_engine import (
    get_poly_settings,
    set_poly_bet_size,
    reset_poly_wallet,
    open_poly_trade,
    close_poly_trade,
    close_all_poly_trades,
    check_open_poly_trades,
    get_poly_status_report,
    get_poly_wallet_report,
    get_poly_daily_summary_report,
    get_poly_weekly_summary_report,
    get_poly_monthly_summary_report,
    build_poly_flex_keyboard,
    _load_poly_store,
)
from bot.session_bot import build_session_scan, ALL_WATCHLIST
from bot.signal_engine import analyze_setup, compute_trade_levels
from bot.symbols import DISPLAY_NAMES, normalize_symbol
from bot.telegram import (
    download_telegram_file_bytes,
    send_telegram_message,
    send_telegram_photo,
    telegram_request,
)


# Manual scans use the same minimum setup score as session scans (/c1 etc.).
MANUAL_SCAN_MIN_SCORE = 65


def _analyze_setup_fresh(symbol, candles, min_confidence=MANUAL_SCAN_MIN_SCORE):
    """analyze_setup checked against the current (forming-bar) price.

    Passes live_price/require_fresh when the installed signal engine supports
    them; older signatures keep working via signature inspection.
    """
    kwargs = {"min_confidence": min_confidence}
    try:
        params = inspect.signature(analyze_setup).parameters
        supports = "live_price" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        supports = True
    if supports:
        live_price = None
        try:
            val = float(candles.iloc[-1]["close"])
            live_price = val if math.isfinite(val) and val > 0 else None
        except Exception:
            live_price = None
        kwargs["live_price"] = live_price
        kwargs["require_fresh"] = True
    return analyze_setup(symbol, candles, **kwargs)


def _run_kalshi_scan(topic, bet_amt, actor_id):
    """Run the Kalshi scan, preferring the with-report variant when available.

    Returns (message, picks). Appends honest scan-completeness / strict-count
    notes when the engine reports them; never promises a full Top 10.
    """
    scan_kwargs = dict(query=topic, limit=10, min_confidence=70,
                       user_id=actor_id, bet_size=bet_amt)
    with_report = getattr(_polymarket_engine, "scan_kalshi_signals_with_report", None)
    report = None
    if callable(with_report):
        result = with_report(**scan_kwargs)
        if isinstance(result, tuple) and len(result) == 3:
            scan_msg, picks, report = result
        elif isinstance(result, tuple) and len(result) == 2:
            payload, report = result
            if isinstance(payload, tuple) and len(payload) == 2:
                scan_msg, picks = payload
            elif isinstance(payload, list):
                picks = payload
                scan_msg = "🔮 <b>Kalshi Scan (Goat Funded-matched, strict checks)</b>"
            else:
                scan_msg, picks = str(payload), []
        else:
            scan_msg, picks = str(result), []
    else:
        scan_msg, picks = scan_polymarket_signals(**scan_kwargs)

    picks = list(picks or [])
    notes = []
    if isinstance(report, dict):
        if report.get("complete") is False:
            failed = report.get("failed") or report.get("failed_categories") or []
            if isinstance(failed, dict):
                failed = list(failed.keys())
            elif isinstance(failed, str):
                failed = [failed]
            failed_txt = ""
            if failed:
                failed_txt = " Failed: " + ", ".join(
                    html.escape(str(f)) for f in list(failed)[:8]
                ) + "."
            notes.append(
                "⚠️ <b>Scan incomplete</b> — some markets could not be checked, "
                "so picks may be missing." + failed_txt
            )
        strict_count = report.get("strict_count")
        if strict_count is None:
            strict_count = len(picks)
        try:
            strict_count = int(strict_count)
        except (TypeError, ValueError):
            strict_count = len(picks)
        if not topic and strict_count < 10:
            notes.append(
                f"Only {strict_count} pick{'s' if strict_count != 1 else ''} passed "
                "strict checks today — not lowering standards to fill 10."
            )
        note = str(report.get("note") or "").strip()
        if note and note not in scan_msg:
            notes.append(html.escape(note))
    if notes:
        scan_msg = scan_msg.rstrip() + "\n\n" + "\n".join(notes)
    return scan_msg, picks


COMMANDS = {
    "/c1": "c1",
    "/c2": "c2",
    "/crypto": "c1",
    "/crypto1": "c1",
    "/crypto2": "c2",
    "/m1": "m1",
    "/m2": "m2",
    "/m3": "m3",
    "/m4": "m4",
    "/meme": "m1",
    "/meme1": "m1",
    "/meme2": "m2",
    "/meme3": "m3",
    "/meme4": "m4",
    "/memes": "m1",
}


def get_main_hub_keyboard(is_admin_user: bool = False) -> dict:
    """
    Main /menu Hub: Presents the two separate worlds (Crypto Menu vs Prediction Menu).
    """
    keyboard = [
        [
            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
            {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
        ],
        [
            {"text": "⏰ Scan Times (/time)", "callback_data": "/time"},
            {"text": "ℹ️ My Subscription (/myplan)", "callback_data": "/myplan"},
        ],
        [
            {"text": "❓ Full Help (/help)", "callback_data": "/help"},
        ],
    ]
    if is_admin_user:
        keyboard.append([
            {"text": "👑 Master Admin Panel (/admin)", "callback_data": "/admin"},
        ])
    return {"inline_keyboard": keyboard}


def get_crypto_menu_keyboard(is_admin_user: bool = False) -> dict:
    """Builds interactive Telegram inline buttons for the Crypto & Memecoin Menu."""
    keyboard = [
        # 1. Market Scans
        [
            {"text": "🚀 Major Cryptos (/c1)", "callback_data": "/c1"},
            {"text": "⚡ Hot Altcoins (/c2)", "callback_data": "/c2"},
        ],
        [
            {"text": "🐶 Top Memes (/m1)", "callback_data": "/m1"},
            {"text": "🐸 Trending Memes (/m2)", "callback_data": "/m2"},
        ],
        [
            {"text": "🌊 New Wave Memes (/m3)", "callback_data": "/m3"},
            {"text": "🎰 Degen Memes (/m4)", "callback_data": "/m4"},
        ],
        # 2. Paper Trading Monitor
        [
            {"text": "📊 Live Positions (/status)", "callback_data": "/status"},
            {"text": "📜 Trade History (/history)", "callback_data": "/history"},
        ],
        [
            {"text": "📅 Crypto 24h (/summary)", "callback_data": "/summary"},
            {"text": "🗓️ Crypto 7-Day (/weekly)", "callback_data": "/weekly"},
        ],
        [
            {"text": "📆 Crypto Monthly Volume & PnL (/monthly)", "callback_data": "/monthly"},
        ],
        [
            {"text": "🔥 Flex Latest PnL (/flex)", "callback_data": "/flex"},
            {"text": "🖼️ Customize Card (/pnlcard)", "callback_data": "/pnlcard"},
        ],
        [
            {"text": "❌ Close All Trades (/closeall)", "callback_data": "/closeall"},
        ],
        # 3. Position Sizing & Leverage
        [
            {"text": "⚡ Leverage Multiplier (/setleverage)", "callback_data": "/setleverage"},
            {"text": "⚙️ Trade Margin (/setsize)", "callback_data": "/setsize"},
        ],
        [
            {"text": "💼 Virtual Capital (/setbalance)", "callback_data": "/setbalance"},
            {"text": "🧹 Reset History & PnL (/resethistory)", "callback_data": "/resethistory"},
        ],
        # 4. Intelligence & Automation
        [
            {"text": "⏰ Scan Times (/time)", "callback_data": "/time"},
            {"text": "📰 Breaking News (/news)", "callback_data": "/news"},
        ],
        [
            {"text": "🔄 Reset Crypto Wallet (/resetaccount)", "callback_data": "/resetaccount"},
        ],
        # 5. Account & Navigation
        [
            {"text": "🔙 Back to Main Menu (/menu)", "callback_data": "/menu"},
        ],
    ]
    if is_admin_user:
        keyboard.append([
            {"text": "🤖 Auto-Pilot 24/7 (/autopilot)", "callback_data": "/autopilot"},
            {"text": "👑 Master Admin Panel (/admin)", "callback_data": "/admin"},
        ])
    return {"inline_keyboard": keyboard}


def get_poly_menu_keyboard(is_admin_user: bool = False) -> dict:
    """Builds interactive Telegram inline buttons for the Kalshi Prediction Menu."""
    keyboard = [
        [
            {"text": "🔮 Scan Kalshi — strict picks (/poly)", "callback_data": "/poly"},
        ],
        [
            {"text": "🚀 Crypto (/poly crypto)", "callback_data": "/poly crypto"},
            {"text": "🏆 Sports (/poly sports)", "callback_data": "/poly sports"},
            {"text": "🏦 Macro (/poly macro)", "callback_data": "/poly macro"},
        ],
        [
            {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
            {"text": "💼 Prediction Wallet (/pwallet)", "callback_data": "/pwallet"},
        ],
        [
            {"text": "🔮 Prediction 24h (/psummary)", "callback_data": "/psummary"},
            {"text": "🗓️ Prediction 7-Day (/pweekly)", "callback_data": "/pweekly"},
        ],
        [
            {"text": "📆 Prediction Monthly Volume & PnL (/pmonthly)", "callback_data": "/pmonthly"},
        ],
        [
            {"text": "🔥 Flex Latest PnL (/pflex)", "callback_data": "/pflex"},
            {"text": "🖼️ Customize Card (/pnlcard)", "callback_data": "/pnlcard"},
        ],
        [
            {"text": "💵 Set Bet Amount (/polybet)", "callback_data": "/polybet"},
            {"text": "❌ Cash Out All (/pclose all)", "callback_data": "/pclose all"},
        ],
        [
            {"text": "⏰ Scan Times (/time)", "callback_data": "/time"},
            {"text": "🔄 Reset Wallet (/preset)", "callback_data": "/preset"},
        ],
        [
            {"text": "🔙 Back to Main Menu (/menu)", "callback_data": "/menu"},
        ],
    ]
    if is_admin_user:
        keyboard.append([
            {"text": "👑 Master Admin Panel (/admin)", "callback_data": "/admin"},
        ])
    return {"inline_keyboard": keyboard}


# Backward compatibility alias
def get_menu_keyboard(is_admin_user: bool = False) -> dict:
    return get_main_hub_keyboard(is_admin_user=is_admin_user)


def get_admin_keyboard() -> dict:
    """Dedicated Admin Control Panel buttons."""
    return {
        "inline_keyboard": [
            [
                {"text": "👥 User Dashboard (/users)", "callback_data": "/users"},
                {"text": "🔑 VIP Keys (/keys)", "callback_data": "/keys"},
            ],
            [
                {"text": "🔑 +30d Crypto Key", "callback_data": "/genkey 30d crypto"},
                {"text": "🔮 +30d Kalshi Key", "callback_data": "/genkey 30d poly"},
                {"text": "👑 +30d Bundle Key", "callback_data": "/genkey 30d both"},
            ],
            [
                {"text": "📈 Open Crypto Menu", "callback_data": "menu_crypto"},
                {"text": "🔮 Open Prediction Menu", "callback_data": "menu_poly"},
            ],
            [
                {"text": "📊 Crypto Trades (/status)", "callback_data": "/status"},
                {"text": "🔮 Kalshi Bets (/pstatus)", "callback_data": "/pstatus"},
            ],
            [
                {"text": "📈 Crypto 7d (/weekly)", "callback_data": "/weekly"},
                {"text": "🔮 Kalshi 7d (/pweekly)", "callback_data": "/pweekly"},
            ],
            [
                {"text": "📆 Crypto 30d (/monthly)", "callback_data": "/monthly"},
                {"text": "📆 Kalshi 30d (/pmonthly)", "callback_data": "/pmonthly"},
            ],
            [
                {"text": "⏰ Active Schedules (/schedules)", "callback_data": "/schedules"},
                {"text": "🤖 Auto-Pilot (/autopilot)", "callback_data": "/autopilot"},
            ],
            [
                {"text": "📱 Main Menu (/menu)", "callback_data": "/menu"},
                {"text": "❓ Help Guide (/help)", "callback_data": "/help"},
            ],
        ]
    }


MAIN_HUB_TEXT = """🚀 <b>Welcome to the VIP Signal & Prediction Terminal</b>

Choose which terminal you want to open below:

📈 <b>1. Crypto & Memecoin Menu</b>
• Institutional Crypto & Memecoin signals (<code>/c1</code>, <code>/c2</code>, <code>/m1</code>, <code>/m2</code>)
• Dedicated Crypto Paper Wallet, 24/7 TP1/SL Watcher, <code>/summary</code> (24h), <code>/weekly</code> (7d) &amp; <code>/monthly</code> (30d Volume &amp; PnL)

🔮 <b>2. Prediction Market Menu (Kalshi / Goat Funded)</b>
• Kalshi predictions that pass strict checks, with setup scores out of 100 — a ranking score, not a win probability (<code>/poly</code> or <code>/kalshi</code>)
• Separate Prediction Wallet (<code>$100</code> balance, <code>/pstatus</code>, <code>/pwallet</code>), <code>/psummary</code> (24h), <code>/pweekly</code> (7d) &amp; <code>/pmonthly</code> (30d Volume &amp; PnL)

ℹ️ <i>Setup scores are ranking scores out of 100, not win probabilities. Paper results include modelled fees/slippage where stated.</i>

👇 <b>Tap a menu below to begin:</b>"""


CRYPTO_MENU_TEXT = """📈 <b>Crypto & Memecoin Signal Menu</b>

Tap any button below or type a command:

🚀 <b>Crypto Market Scans:</b>
• <code>/c1</code> — Major Cryptos (BTC, ETH, SOL, XRP, DOGE, ADA)
• <code>/c2</code> — High-Momentum Altcoins (21 pairs: BNB, LINK, SUI, HYPE, AAVE…)

🐶🐸 <b>High-Volatility Memecoin Scans:</b>
• <code>/m1</code> — Top Memes (WIF, PEPE, SHIB, BONK, FLOKI, BRETT)
• <code>/m2</code> — Trending Memes (TRUMP, BOME, PENGU, PEOPLE)
• <code>/m3</code> — New Wave Memes (FARTCOIN, POPCAT, GOAT, PNUT)
• <code>/m4</code> — Degen Memes (MOODENG, MELANIA, TURBO, SPX)

💼 <b>Crypto Paper Trading (24/7 TP1/SL Watched):</b>
• <code>/status</code> — Active open trades, live prices & floating PnL
• <code>/summary</code> — End-of-day performance & daily PnL
• <code>/weekly</code> — Past 7 days performance & day-by-day PnL (or <code>/summary 7d</code>)
• <code>/monthly</code> — Monthly (30-day or <code>/monthly YYYY-MM</code>) profits, PnL &amp; total transaction volume
• <code>/flex [n]</code> — Generate a shareable Flex PnL graphic card on demand
• <code>/pnlcard</code> — Customize your Flex PnL card (upload custom picture, hide/show $ amount, set trader name)
• <code>/setbalance &lt;amt&gt;</code> — Set virtual account capital
• <code>/setsize &lt;amt&gt;</code> — Set entry margin size per trade
• <code>/setleverage &lt;multiplier&gt;</code> — Set trade leverage (e.g. <code>25x</code>)
• <code>/enter &lt;symbol&gt;</code> — Enter a paper trade manually (e.g. <code>/enter BTC</code>)
• <code>/close &lt;symbol&gt;</code> — Close an active paper trade (or <code>/closeall</code>)
• <code>/history</code> — View recent closed trade history
• <code>/resethistory</code> — Clear trade history & reset PnL stats
• <code>/resetaccount [amt]</code> — Full crypto paper account reset"""


POLY_MENU_TEXT = """🔮 <b>Kalshi Prediction Signal Menu (Goat Funded)</b>

Tap any button below or use the simple commands:

🎯 <b>Prediction Commands:</b>
• <code>/kalshi</code> or <code>/poly</code> — Scan Goat Funded-matched Kalshi predictions (up to 10 that pass strict checks; fewer if fewer qualify — standards are not lowered to fill 10. Filters e.g. <code>/poly crypto</code>, <code>/poly sports</code>, <code>/poly macro</code>)
• <code>/polybet &lt;amount&gt;</code> — Set bet amount per prediction (default: <code>$10</code>)
• <code>/penter &lt;number&gt;</code> — Enter a prediction from your scan (e.g. <code>/penter 1</code>) or tap the <b>Enter Bet</b> button under any signal
• <code>/pstatus</code> — View active predictions, live Kalshi odds &amp; floating profit/loss
• <code>/psummary</code> — End-of-day prediction summary &amp; daily profit/loss
• <code>/pweekly</code> — Past 7 days prediction summary &amp; day-by-day profit/loss (or <code>/psummary 7d</code>)
• <code>/pmonthly</code> — Monthly (30-day or <code>/pmonthly YYYY-MM</code>) prediction profits, PnL &amp; contract/dollar volume
• <code>/pflex [n]</code> — Generate a shareable Kalshi Flex PnL graphic card on demand
• <code>/pnlcard</code> — Customize your Flex PnL card (upload custom picture, hide/show $ amount, set trader name)
• <code>/pclose &lt;number&gt;</code> — Cash out a prediction early (or <code>/pclose all</code>)
• <code>/pwallet</code> — View your separate Kalshi balance, bet size &amp; win rate (or <code>/pwallet reset 100</code>)
• <code>/preset [amt]</code> — Reset your Prediction wallet balance &amp; stats
• <code>/time</code> — View recommended daily scan times"""


SCAN_TIME_TEXT = """⏰ <b>Recommended Daily Scan Times (WAT / UTC)</b>

🌟 <b>Best Windows (Tested on 2+ Years of Crypto Charts):</b>
• <b>Golden Morning:</b> <code>08:01 – 12:46 WAT</code> <i>(<code>07:01 – 11:46 UTC</code>)</i>
  <i>Best hours: <code>08:01</code>, <code>09:01</code>, <code>11:01</code>, <code>12:01 WAT</code></i>
• <b>Afternoon Sweet Spot:</b> <code>16:01 – 17:46 WAT</code> <i>(<code>15:01 – 16:46 UTC</code>)</i>

⏱️ <b>Exact Minutes Every Hour:</b> <code>:01</code>, <code>:16</code>, <code>:31</code>, <code>:46</code>
<i>(1 minute after each 15-minute bar closes cleanly)</i>

⚠️ <b>Choppy Hours to Be Careful / Skip:</b>
• <code>14:00 – 16:00 WAT</code> <i>(US market open fake-outs)</i>
• <code>18:00 – 21:00 WAT</code> &amp; <code>05:00 – 07:00 WAT</code> <i>(Low-conviction chop)</i>"""


USER_HELP_TEXT = (
    MAIN_HUB_TEXT
    + "\n\n────────────────────\n\n"
    + CRYPTO_MENU_TEXT
    + "\n\n────────────────────\n\n"
    + POLY_MENU_TEXT
)

ADMIN_HELP_TEXT = USER_HELP_TEXT + """

────────────────────

👑 <b>Master Admin Control Panel:</b>
• <code>/admin</code> — Open Admin Interactive Dashboard
• <code>/genkey &lt;dur&gt; [crypto|poly|both]</code> — Generate VIP Key:
  • Crypto only: <code>/genkey 30d crypto</code>
  • Prediction only: <code>/genkey 30d poly</code>
  • Bundle (Both): <code>/genkey 30d both</code>
• <code>/grant &lt;user_id&gt; &lt;dur&gt; [crypto|poly|both]</code> — Directly grant access
• <code>/users</code> — View all registered users, tiers & stats
• <code>/revoke &lt;user_id&gt;</code> — Terminate/ban a user's access
• <code>/unban &lt;user_id&gt;</code> — Restore an account / unban a user
• <code>/keys</code> — View available & redeemed keys
• <code>/broadcast &lt;message&gt;</code> — Send instant announcement to all users
• <code>/schedule &lt;timing&gt; &lt;message&gt;</code> — Schedule one-time or recurring broadcast
• <code>/schedules</code> — View all active scheduled broadcasts
• <code>/cancelschedule &lt;id&gt;</code> — Cancel a scheduled broadcast
"""

UNAUTHORIZED_HELP_TEXT = """🔒 <b>VIP Crypto & Prediction Market Signal Bot</b>

<i>This is a private VIP signal system. Access is restricted to authorized subscribers only.</i>

🔑 <b>Have an Activation Key?</b>
Activate your account instantly with:
👉 <code>/redeem &lt;YOUR_KEY&gt;</code>
<i>(Example: <code>/redeem VIP-8842-30D</code>)</i>

ℹ️ <b>Available Commands:</b>
• <code>/redeem &lt;KEY&gt;</code> — Activate your Crypto, Prediction, or Bundle key
• <code>/myplan</code> — Check subscription status
• <code>/menu</code> — Open main menu
• <code>/help</code> — Show this message

<i>To obtain an activation key, please contact the Administrator.</i>
"""


def _send_tier_locked_message(chat_id: int | str, required_tier: str) -> None:
    if required_tier == "poly":
        msg = (
            "🔒 <b>Prediction Market Signals Locked</b>\n\n"
            "Your current VIP subscription is for <b>📈 Crypto & Memecoins Only</b>.\n\n"
            "To unlock the <b>🔮 Kalshi Prediction Engine</b>, please redeem a Prediction or Bundle key:\n"
            "👉 <code>/redeem &lt;PREDICTION_KEY&gt;</code>\n\n"
            "<i>Contact the Administrator to get a Prediction Market access code!</i>"
        )
        kb = {"inline_keyboard": [
            [{"text": "📈 Go to Crypto Menu", "callback_data": "menu_crypto"}],
            [{"text": "📱 Main Menu (/menu)", "callback_data": "/menu"}],
        ]}
    else:
        msg = (
            "🔒 <b>Crypto & Memecoin Signals Locked</b>\n\n"
            "Your current VIP subscription is for <b>🔮 Kalshi Predictions Only</b>.\n\n"
            "To unlock the <b>📈 Crypto & Memecoin Signal Engine</b>, please redeem a Crypto or Bundle key:\n"
            "👉 <code>/redeem &lt;CRYPTO_KEY&gt;</code>\n\n"
            "<i>Contact the Administrator to get a Crypto access code!</i>"
        )
        kb = {"inline_keyboard": [
            [{"text": "🔮 Go to Prediction Menu", "callback_data": "menu_poly"}],
            [{"text": "📱 Main Menu (/menu)", "callback_data": "/menu"}],
        ]}
    send_telegram_message(msg, chat_id=chat_id, reply_markup=kb)


def _actor_id(chat_id: int | str, user_info: dict | None = None) -> int | str:
    """Resolve user-scoped ID (use sender's user_id inside group chats so subscriptions/wallets remain personal)."""
    uid = (user_info or {}).get("id")
    if uid is not None:
        return uid
    return chat_id


def _verify_tier_access(
    chat_id: int | str,
    user_info: dict | None,
    required_tier: str,
    reply_chat_id: int | str | None = None,
) -> bool:
    """
    Verifies both general account authorization AND specific tier authorization ('crypto' or 'poly').
    Sends appropriate error message to reply_chat_id (or chat_id) and returns False if blocked.
    """
    target_chat = reply_chat_id if reply_chat_id is not None else chat_id
    is_auth, auth_status = is_user_authorized(chat_id, user_info, required_tier=required_tier)
    if is_auth:
        return True

    if auth_status == "revoked":
        send_telegram_message("🚫 <b>Access Revoked:</b> Your access to this bot has been terminated by the Administrator.", chat_id=target_chat)
    elif auth_status == "expired":
        send_telegram_message("⏳ <b>Subscription Expired:</b> Your VIP access has expired. Please redeem a new key with <code>/redeem &lt;KEY&gt;</code> or contact the Admin.", chat_id=target_chat)
    elif auth_status.startswith("tier_locked:"):
        _send_tier_locked_message(target_chat, required_tier)
    else:
        send_telegram_message(
            "🔒 <b>Access Restricted</b>\n\n"
            "You need an active VIP activation key to use this bot.\n\n"
            "To activate access, use:\n"
            "👉 <code>/redeem &lt;YOUR_KEY&gt;</code>\n\n"
            "<i>To obtain a key, please contact the Administrator.</i>",
            chat_id=target_chat,
        )
    return False


def _open_crypto_trade_from_signal(
    user_id: int | str,
    symbol: str,
    action: str,
    btn_conf: int | None = None,
    enforce_fresh_guard: bool = False,
    candles=None,
    report=None,
    reply_chat_id: int | str | None = None,
) -> None:
    target_chat = reply_chat_id if reply_chat_id is not None else user_id
    if candles is None:
        candles = fetch_live_candles(symbol, interval="4h", outputsize=300)
    curr_close = float(candles.iloc[-1]["close"])
    if report is None:
        report = _analyze_setup_fresh(symbol, candles, min_confidence=MANUAL_SCAN_MIN_SCORE)

    if enforce_fresh_guard:
        snap = get_signal_snapshot(symbol, action)
        if snap and snap.get("entry"):
            orig_entry = float(snap["entry"])
            orig_tp1 = float(snap.get("tp1") or 0.0)
            orig_ts = float(snap.get("ts") or 0.0)
            age_mins = max(0, int((time.time() - orig_ts) // 60)) if orig_ts > 0 else 0
            raw_move_pct = ((curr_close - orig_entry) / orig_entry) * 100.0
            chase_pct = raw_move_pct if action == "BUY" else -raw_move_pct
            tp_dist = abs(orig_tp1 - orig_entry) if orig_tp1 > 0 else 0.0
            progress_tp = (((curr_close - orig_entry) if action == "BUY" else (orig_entry - curr_close)) / tp_dist) if tp_dist > 0 else 0.0

            is_target_hit = tp_dist > 0 and progress_tp >= 0.90
            is_chased = chase_pct >= 0.50 or progress_tp >= 0.45
            is_stale_flip = age_mins >= 45 and report.action != action
            if is_target_hit or is_chased or is_stale_flip:
                disp = html.escape(DISPLAY_NAMES.get(symbol, symbol.replace("_", "/")))
                if is_target_hit:
                    warn_reason = f"Price already reached near/past the original target (<code>{_fmt_price(orig_tp1)}</code>)."
                elif is_chased:
                    warn_reason = f"Price already moved <b>{chase_pct:+.2f}%</b> away from the original Entry Zone (<code>{_fmt_price(orig_entry)}</code>)."
                else:
                    warn_reason = f"Signal is <b>{age_mins} minutes old</b> and the setup is no longer active."

                conf_suffix = f":{btn_conf}" if btn_conf is not None else ""
                warn_msg = (
                    f"⚠️ <b>Late Entry Warning — {disp} ({action})</b>\n\n"
                    f"• <b>Original Entry:</b> <code>{_fmt_price(orig_entry)}</code> ({age_mins}m ago)\n"
                    f"• <b>Current Live Price:</b> <code>{_fmt_price(curr_close)}</code>\n"
                    f"• <b>Why Paused:</b> {warn_reason}\n\n"
                    f"<i>Chasing a move that already ran increases risk. Enter anyway or wait for the next clean signal?</i>"
                )
                send_telegram_message(
                    warn_msg,
                    chat_id=target_chat,
                    reply_markup={"inline_keyboard": [
                        [{"text": f"⚡ Enter {disp} Anyway at Live Price", "callback_data": f"paper_force:{symbol}:{action}{conf_suffix}"}],
                        [{"text": "❌ Skip Signal", "callback_data": "paper_dismiss"}],
                    ]},
                )
                return

    trade_conf = btn_conf if btn_conf is not None else (report.confidence if report.action == action else None)
    if report.action != action or not report.stop_loss or not (report.tp1 or report.take_profit):
        report = compute_trade_levels(symbol, action, candles)
        if trade_conf is None:
            trade_conf = report.confidence or None
    entry = report.entry or curr_close
    sl = report.stop_loss or (entry * 0.985 if action == "BUY" else entry * 1.015)
    risk_dist = abs(entry - sl)
    tp1 = report.tp1 or report.take_profit or (entry + risk_dist if action == "BUY" else entry - risk_dist)
    order_type = getattr(report, "order_type", "MARKET")
    _, enter_msg, _ = open_paper_trade(
        symbol, action, entry, sl, tp1, user_id=user_id,
        order_type=order_type, current_price=curr_close,
        confidence=trade_conf,
    )
    send_telegram_message(enter_msg, chat_id=target_chat)


def _resolve_user_bg_bytes(file_id: str) -> bytes | None:
    clean_fid = str(file_id or "").strip()
    if not clean_fid:
        return None
    cached = _BG_BYTES_CACHE.get(clean_fid)
    if cached:
        return cached
    raw = download_telegram_file_bytes(clean_fid)
    if raw:
        if len(_BG_BYTES_CACHE) > 64:
            _BG_BYTES_CACHE.clear()
        _BG_BYTES_CACHE[clean_fid] = raw
    return raw


def _build_pnlcard_studio_message_and_kb(user_id: int | str, user_info: dict | None = None) -> tuple[str, dict]:
    cfg = get_pnl_card_config(user_id)
    has_pic = bool(cfg.bg_file_id)
    pic_status = "✅ <b>Custom Uploaded Picture Active</b>" if has_pic else f"🎨 <b>Built-In Theme ({cfg.theme.upper()})</b>"
    usd_status = "🟢 <b>SHOWN</b>" if cfg.show_usd else "🔒 <b>HIDDEN</b>"
    stake_status = "🟢 <b>SHOWN</b>" if cfg.show_stake else "🔒 <b>HIDDEN</b>"
    if not cfg.show_handle:
        name_status = "🔒 <b>HIDDEN</b>"
    elif cfg.custom_handle.strip():
        name_status = f"🟢 <b>{html.escape(cfg.custom_handle.strip())}</b>"
    else:
        uname = str((user_info or {}).get("username") or "").strip()
        default_lbl = f"@{uname}" if uname else (str((user_info or {}).get("first_name") or "VIP Trader").strip() or "VIP Trader")
        name_status = f"🟢 <b>{html.escape(default_lbl)}</b> <i>(Telegram default)</i>"

    msg = (
        "🖼️ <b>EVIL.FUN PNL CARD STUDIO — CUSTOMIZATION</b>\n"
        "<i>Manual Shareable Cards for Crypto &amp; Kalshi Predictions</i>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Background Picture:</b> {pic_status}\n"
        f"• <b>Dollar Profit ($ PnL):</b> {usd_status}\n"
        f"• <b>Entry Stake / Margin ($):</b> {stake_status}\n"
        f"• <b>Trader Name on Card:</b> {name_status}\n"
        f"• <b>Photo Contrast Overlay:</b> <code>{cfg.dim_level.capitalize()}</code>\n\n"
        "💡 <b>How to Customize:</b>\n"
        "• Tap <b>💰 Profit $</b> or <b>💵 Stake $</b> below to toggle your profit amount and entry stake ON/OFF independently (or hide both for pure <code>%</code> ROI cards!).\n"
        "• Tap <b>📸 Upload Custom Picture</b> to set any photo, or type <code>/pnlcard name @YourTag</code>."
    )

    usd_btn_lbl = "💰 Profit $: ON (Tap Off)" if cfg.show_usd else "🔒 Profit $: OFF (Tap On)"
    stake_btn_lbl = "💵 Stake $: ON (Tap Off)" if cfg.show_stake else "🔒 Stake $: OFF (Tap On)"
    both_btn = (
        {"text": "🔒 Hide Both ($ & Stake)", "callback_data": "pnlcard:hide_both"}
        if (cfg.show_usd or cfg.show_stake)
        else {"text": "💵 Show Both ($ & Stake)", "callback_data": "pnlcard:show_both"}
    )
    name_btn_lbl = "👤 Name: ON" if cfg.show_handle else "🔒 Name: OFF"
    rows = [
        [
            {"text": "📸 Upload Custom Picture", "callback_data": "pnlcard:upload"},
            {"text": "🗑️ Remove Picture", "callback_data": "pnlcard:clearphoto"},
        ],
        [
            {"text": usd_btn_lbl, "callback_data": "pnlcard:toggle_usd"},
            {"text": stake_btn_lbl, "callback_data": "pnlcard:toggle_stake"},
        ],
        [
            both_btn,
            {"text": name_btn_lbl, "callback_data": "pnlcard:toggle_handle"},
        ],
        [
            {"text": f"{'✅ ' if cfg.dim_level == 'dark' else ''}🌑 Dark Overlay", "callback_data": "pnlcard:dim:dark"},
            {"text": f"{'✅ ' if cfg.dim_level == 'balanced' else ''}🌗 Balanced", "callback_data": "pnlcard:dim:balanced"},
            {"text": f"{'✅ ' if cfg.dim_level == 'bright' else ''}🌕 Bright Photo", "callback_data": "pnlcard:dim:bright"},
        ],
        [
            {"text": f"{'✅ ' if cfg.theme == 'cyber' else ''}💠 Cyber", "callback_data": "pnlcard:theme:cyber"},
            {"text": f"{'✅ ' if cfg.theme == 'gold' else ''}👑 Gold VIP", "callback_data": "pnlcard:theme:gold"},
            {"text": f"{'✅ ' if cfg.theme == 'matrix' else ''}🟢 Matrix", "callback_data": "pnlcard:theme:matrix"},
        ],
        [
            {"text": "👀 Preview Crypto Card", "callback_data": "pnlcard:preview:crypto"},
            {"text": "👀 Preview Kalshi Card", "callback_data": "pnlcard:preview:poly"},
        ],
        [
            {"text": "📱 Main Menu (/menu)", "callback_data": "/menu"},
        ],
    ]
    return msg, {"inline_keyboard": rows}


def _build_card_quick_toggle_row(cfg, context_token: str) -> list[dict]:
    """1-tap Profit $ and Entry Stake $ toggles placed directly underneath a rendered PnL card."""
    p_lbl = "💰 Profit $: ON" if cfg.show_usd else "🔒 Profit $: OFF"
    s_lbl = "💵 Stake $: ON" if cfg.show_stake else "🔒 Stake $: OFF"
    return [
        {"text": p_lbl, "callback_data": f"pnlcard:q_usd:{context_token}"},
        {"text": s_lbl, "callback_data": f"pnlcard:q_stk:{context_token}"},
    ]


def _send_pnlcard_preview(
    user_id: int | str,
    chat_id: int | str,
    user_info: dict | None,
    market_type: str = "crypto",
) -> None:
    cfg = get_pnl_card_config(user_id)
    bg_bytes = _resolve_user_bg_bytes(cfg.bg_file_id)
    ctx_tok = "prev_p" if market_type == "poly" else "prev_c"
    if market_type == "poly":
        png_bytes = render_pnl_card_png(
            market_type="poly",
            title="New York vs Cleveland (New York)",
            side_badge="BUY NO",
            is_bull_side=False,
            pnl_pct=38.4,
            pnl_usd=3.84,
            entry_label="52.5¢",
            exit_label="72.7¢",
            status_badge="PREVIEW · TP1 HIT",
            stake_label="$10.00",
            confidence=88,
            date_label="SAMPLE CARD",
            cfg=cfg,
            fallback_user=user_info,
            bg_image_bytes=bg_bytes,
        )
        cap = "👀 <b>EVIL.FUN Prediction Card Preview</b>\n<i>Tap the buttons below to toggle Profit $ or Entry Stake $ ON/OFF instantly.</i>"
    else:
        png_bytes = render_pnl_card_png(
            market_type="crypto",
            title="BTC/USD",
            side_badge="LONG 25x",
            is_bull_side=True,
            pnl_pct=64.5,
            pnl_usd=161.25,
            entry_label="$94,200.00",
            exit_label="$96,630.00",
            status_badge="PREVIEW · TP1 HIT",
            stake_label="$250.00",
            confidence=86,
            date_label="SAMPLE CARD",
            cfg=cfg,
            fallback_user=user_info,
            bg_image_bytes=bg_bytes,
        )
        cap = "👀 <b>EVIL.FUN Crypto Card Preview</b>\n<i>Tap the buttons below to toggle Profit $ or Entry Stake $ ON/OFF instantly.</i>"

    send_telegram_photo(
        png_bytes,
        caption=cap,
        chat_id=chat_id,
        reply_markup={
            "inline_keyboard": [
                _build_card_quick_toggle_row(cfg, ctx_tok),
                [{"text": "🖼️ Back to Card Settings (/pnlcard)", "callback_data": "/pnlcard"}],
            ]
        },
    )


def _send_crypto_flex_card(
    user_id: int | str,
    chat_id: int | str,
    user_info: dict | None,
    trade_ref: str = "",
) -> None:
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    history = ustate.history
    if not history:
        send_telegram_message(
            "ℹ️ No closed crypto trades found yet to flex. Close a trade or wait for TP1/SL, then tap <b>🔥 Flex PnL</b>!",
            chat_id=chat_id,
            reply_markup={"inline_keyboard": [[{"text": "🖼️ Customize Card (/pnlcard)", "callback_data": "/pnlcard"}]]},
        )
        return

    ref = str(trade_ref or "").strip()
    target = None
    if not ref or ref in ("-1", "1", "latest", "last"):
        target = history[-1]
    elif ref.isdigit():
        idx_back = int(ref)
        if 1 <= idx_back <= len(history):
            target = history[-idx_back]
    if target is None:
        norm_ref = normalize_symbol(ref).lower()
        for t in reversed(history):
            if t.id == ref or t.id.endswith(ref) or t.symbol.lower() == norm_ref or t.display_symbol.lower() == ref.lower():
                target = t
                break
    if target is None:
        target = history[-1]

    cfg = get_pnl_card_config(user_id)
    bg_bytes = _resolve_user_bg_bytes(cfg.bg_file_id)
    is_long = str(target.action).upper() == "BUY"
    lev_val = max(1.0, float(getattr(target, "leverage", 1.0) or 1.0))
    side_str = f"{'LONG' if is_long else 'SHORT'} {lev_val:g}x"
    status_map = {
        "TP1_HIT": "TP1 TARGET HIT",
        "SL_HIT": "STOP LOSS",
        "MANUAL_CLOSE": "MANUAL CLOSE",
    }
    st_badge = status_map.get(target.exit_reason, str(target.exit_reason or "CLOSED"))

    png_bytes = render_pnl_card_png(
        market_type="crypto",
        title=target.display_symbol,
        side_badge=side_str,
        is_bull_side=is_long,
        pnl_pct=float(target.pnl_pct),
        pnl_usd=float(target.pnl_usd),
        entry_label=f"${_fmt_price(target.entry_price)}",
        exit_label=f"${_fmt_price(target.exit_price)}",
        status_badge=st_badge,
        stake_label=f"${target.size_usd:,.2f}",
        confidence=getattr(target, "confidence", None),
        date_label=str(target.date_str or ""),
        cfg=cfg,
        fallback_user=user_info,
        bg_image_bytes=bg_bytes,
    )
    sign = "+" if target.pnl_usd >= 0 else ""
    usd_part = f" (<b>{sign}${target.pnl_usd:,.2f}</b>)" if cfg.show_usd else ""
    cap = (
        f"🔥 <b>{html.escape(target.display_symbol)} ({side_str})</b> — "
        f"<b>{sign}{target.pnl_pct:.2f}%</b>{usd_part}"
    )
    short_id = str(target.id or "")[-36:] or "-1"
    send_telegram_photo(
        png_bytes,
        caption=cap,
        chat_id=chat_id,
        reply_markup={
            "inline_keyboard": [
                _build_card_quick_toggle_row(cfg, f"c:{short_id}"),
                [
                    {"text": "🖼️ Card Studio (/pnlcard)", "callback_data": "/pnlcard"},
                    {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                ],
            ]
        },
    )


def _send_poly_flex_card(
    user_id: int | str,
    chat_id: int | str,
    user_info: dict | None,
    trade_ref: str = "",
) -> None:
    store = _load_poly_store()
    ustate = store.get_user_state(user_id)
    closed_list = ustate.closed_trades
    if not closed_list:
        send_telegram_message(
            "ℹ️ No settled or cashed-out Kalshi predictions yet to flex. Close a bet or hit TP1, then tap <b>🔥 Flex PnL</b>!",
            chat_id=chat_id,
            reply_markup={"inline_keyboard": [[{"text": "🖼️ Customize Card (/pnlcard)", "callback_data": "/pnlcard"}]]},
        )
        return

    ref = str(trade_ref or "").strip()
    target = None
    if not ref or ref in ("-1", "1", "latest", "last"):
        target = closed_list[-1]
    elif ref.isdigit():
        idx_back = int(ref)
        if 1 <= idx_back <= len(closed_list):
            target = closed_list[-idx_back]
    if target is None:
        for t in reversed(closed_list):
            if t.pos_id == ref or t.pos_id.endswith(ref) or t.market_id == ref or ref.lower() in t.question.lower():
                target = t
                break
    if target is None:
        target = closed_list[-1]

    cfg = get_pnl_card_config(user_id)
    bg_bytes = _resolve_user_bg_bytes(cfg.bg_file_id)
    side_u = str(target.side).upper()
    status_map = {
        "TP1_HIT": "TP1 PROFIT LOCKED",
        "RESOLVED_WIN": "$1.00 FULL WIN",
        "RESOLVED_LOSS": "EVENT RESOLVED",
        "PRE_CLOSE_EXIT": "PRE-RELEASE EXIT",
        "SL_HIT": "RISK CAPPED (SL)",
        "MANUAL_CLOSE": "CASHED OUT",
    }
    st_badge = status_map.get(target.exit_reason, str(target.exit_reason or "SETTLED"))

    png_bytes = render_pnl_card_png(
        market_type="poly",
        title=target.question,
        side_badge=f"BUY {side_u}",
        is_bull_side=(side_u == "YES"),
        pnl_pct=float(target.pnl_pct),
        pnl_usd=float(target.pnl_usd),
        entry_label=f"{target.entry_price * 100:.1f}¢",
        exit_label=f"{target.exit_price * 100:.1f}¢",
        status_badge=st_badge,
        stake_label=f"${target.bet_size_usd:,.2f}",
        confidence=getattr(target, "confidence", None),
        date_label=str(target.exit_date or ""),
        cfg=cfg,
        fallback_user=user_info,
        bg_image_bytes=bg_bytes,
    )
    sign = "+" if target.pnl_usd >= 0 else ""
    usd_part = f" (<b>{sign}${target.pnl_usd:,.2f}</b>)" if cfg.show_usd else ""
    short_q = target.question[:58] + "..." if len(target.question) > 58 else target.question
    cap = (
        f"🔮 <b>{html.escape(short_q)} (BUY {html.escape(side_u)})</b> — "
        f"<b>{sign}{target.pnl_pct:.1f}%</b>{usd_part}"
    )
    short_pid = str(target.pos_id or "")[-36:] or "-1"
    send_telegram_photo(
        png_bytes,
        caption=cap,
        chat_id=chat_id,
        reply_markup={
            "inline_keyboard": [
                _build_card_quick_toggle_row(cfg, f"p:{short_pid}"),
                [
                    {"text": "🖼️ Card Studio (/pnlcard)", "callback_data": "/pnlcard"},
                    {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                ],
            ]
        },
    )


def handle_callback_query(callback_query: dict) -> None:
    """Handles button clicks from inline Telegram keyboards."""
    if not isinstance(callback_query, dict):
        return
    query_id = callback_query.get("id")
    msg_obj = callback_query.get("message") or {}
    chat_id = (msg_obj.get("chat") or {}).get("id")
    user_info = callback_query.get("from") or {}
    data = (callback_query.get("data") or "").strip()

    if not chat_id and user_info:
        chat_id = user_info.get("id")

    if query_id:
        try:
            telegram_request("answerCallbackQuery", {"callback_query_id": query_id}, timeout=5)
        except Exception as exc:
            print(f"[CallbackQuery] Ack error: {sanitize_secrets(exc)}")

    if not chat_id or not data:
        return

    actor_id = _actor_id(chat_id, user_info)
    admin_flag = is_admin(chat_id) or (user_info and is_admin(user_info.get("id")))

    try:
        # 0. Handle Sub-Menu Navigation Buttons (Crypto Menu vs Prediction Menu)
        if data == "menu_crypto":
            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return
            send_telegram_message(
                CRYPTO_MENU_TEXT,
                chat_id=chat_id,
                reply_markup=get_crypto_menu_keyboard(is_admin_user=bool(admin_flag)),
            )
            return

        if data == "menu_poly":
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return
            send_telegram_message(
                POLY_MENU_TEXT,
                chat_id=chat_id,
                reply_markup=get_poly_menu_keyboard(is_admin_user=bool(admin_flag)),
            )
            return

        # 1. Handle 1-Click Crypto Paper Trade Entry (with anti-chase guard) & Skip
        if data == "paper_dismiss":
            send_telegram_message("👌 Signal skipped — waiting for the next clean setup.", chat_id=chat_id)
            return

        if data.startswith("paper_enter:") or data.startswith("paper_force:"):
            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return
            is_forced = data.startswith("paper_force:")
            parts = data.split(":")
            if len(parts) >= 3:
                symbol = normalize_symbol(parts[1])
                action = parts[2]
                btn_conf = int(parts[3]) if len(parts) >= 4 and parts[3].strip().isdigit() else None
                try:
                    _open_crypto_trade_from_signal(
                        actor_id,
                        symbol,
                        action,
                        btn_conf=btn_conf,
                        enforce_fresh_guard=(not is_forced),
                        reply_chat_id=chat_id,
                    )
                except Exception as e:
                    send_telegram_message(
                        f"❌ Failed to enter paper trade for <code>{html.escape(symbol)}</code>: {html.escape(sanitize_secrets(e))}",
                        chat_id=chat_id,
                    )
            return

        # 2. Handle Manual Crypto Paper Trade Close from Status Dashboard
        if data.startswith("paper_close:"):
            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return
            pos_id = data.split(":", 1)[1]
            try:
                from bot.paper_engine import _load_paper_store
                store = _load_paper_store()
                ustate = store.get_user_state(actor_id)
                pos = ustate.positions.get(pos_id)
                curr_price = None
                if pos:
                    try:
                        df = fetch_live_candles(pos.symbol)
                        if not df.empty:
                            curr_price = float(df.iloc[-1]["close"])
                    except Exception:
                        pass
                    if (curr_price is None or curr_price <= 0) and getattr(pos, "status", "OPEN") != "PENDING_LIMIT":
                        send_telegram_message(
                            f"⚠️ Could not fetch a live price for <b>{html.escape(pos.display_symbol)}</b> right now. Please tap Cash Out again in a moment.",
                            chat_id=chat_id,
                        )
                        return
                exit_px = curr_price if (curr_price and curr_price > 0) else (pos.entry_price if pos else 0.0)
                ok, close_msg, closed_hist = close_paper_trade(pos_id, exit_px, reason="MANUAL_CLOSE", user_id=actor_id)
                close_kb = (
                    build_crypto_flex_keyboard(closed_hist.get("id", pos_id))
                    if (ok and isinstance(closed_hist, dict))
                    else None
                )
                send_telegram_message(close_msg, chat_id=chat_id, reply_markup=close_kb)
            except Exception as e:
                send_telegram_message(f"❌ Failed to close position: {html.escape(sanitize_secrets(e))}", chat_id=chat_id)
            return

        # 3. Handle 1-Click Kalshi Prediction Bet Entry
        if data.startswith("poly_enter:"):
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return
            target_ref = data.split(":", 1)[1].strip()
            sig = get_cached_signal(actor_id, target_ref)
            if not sig:
                send_telegram_message(
                    "⚠️ Signal expired from quick cache. Run <code>/poly</code> for fresh live odds!",
                    chat_id=chat_id,
                )
                return
            ok, enter_msg, _ = open_poly_trade(sig, user_id=actor_id)
            send_telegram_message(
                enter_msg,
                chat_id=chat_id,
                reply_markup={"inline_keyboard": [
                    [
                        {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                        {"text": "💼 Wallet (/pwallet)", "callback_data": "/pwallet"},
                    ],
                    [
                        {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                    ],
                ]},
            )
            return

        # 4. Handle 1-Click Kalshi Prediction Cash-Out
        if data.startswith("poly_close:"):
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return
            pos_id = data.split(":", 1)[1].strip()
            ok, close_msg, closed_obj = close_poly_trade(pos_id, reason="MANUAL_CLOSE", user_id=actor_id)
            close_kb = (
                build_poly_flex_keyboard(closed_obj.pos_id)
                if (ok and closed_obj is not None)
                else {
                    "inline_keyboard": [
                        [
                            {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                            {"text": "💼 Prediction Wallet (/pwallet)", "callback_data": "/pwallet"},
                        ],
                        [{"text": "🔮 Scan More (/poly)", "callback_data": "/poly"}],
                    ]
                }
            )
            send_telegram_message(close_msg, chat_id=chat_id, reply_markup=close_kb)
            return

        # 5. Handle Manual "🔥 Flex PnL" Graphic Card Buttons (Crypto & Kalshi Predictions)
        if data.startswith("flex_c:"):
            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return
            ref = data.split(":", 1)[1].strip()
            _send_crypto_flex_card(actor_id, chat_id, user_info, trade_ref=ref)
            return

        if data.startswith("flex_p:"):
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return
            ref = data.split(":", 1)[1].strip()
            _send_poly_flex_card(actor_id, chat_id, user_info, trade_ref=ref)
            return

        # 6. Handle PnL Card Studio Customization Callbacks
        if data.startswith("pnlcard:"):
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if not is_auth and not admin_flag:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
                return
            sub_action = data.split(":", 1)[1].strip()
            cfg = get_pnl_card_config(actor_id)
            if sub_action == "upload":
                mark_awaiting_custom_photo(actor_id, True)
                send_telegram_message(
                    "📸 <b>Send Your Custom PnL Card Picture Now!</b>\n\n"
                    "Drop any image or photo in this chat within the next 10 minutes and I'll save it as your personal Flex PnL background.\n"
                    "<i>(Tip: 16:9 landscape or portrait photos both auto-fit cleanly with readable dark contrast!)</i>",
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pnlcard:cancel_upload"}]]},
                )
                return
            if sub_action == "cancel_upload":
                mark_awaiting_custom_photo(actor_id, False)
            elif sub_action == "clearphoto":
                clear_custom_card_photo(actor_id)
            elif sub_action == "toggle_usd":
                update_pnl_card_config(actor_id, show_usd=(not cfg.show_usd))
            elif sub_action == "toggle_stake":
                update_pnl_card_config(actor_id, show_stake=(not cfg.show_stake))
            elif sub_action == "hide_both":
                update_pnl_card_config(actor_id, show_usd=False, show_stake=False)
            elif sub_action == "show_both":
                update_pnl_card_config(actor_id, show_usd=True, show_stake=True)
            elif sub_action == "toggle_handle":
                update_pnl_card_config(actor_id, show_handle=(not cfg.show_handle))
            elif sub_action.startswith(("q_usd:", "q_stk:")):
                is_usd_toggle = sub_action.startswith("q_usd:")
                ctx = sub_action.split(":", 1)[1]
                if is_usd_toggle:
                    update_pnl_card_config(actor_id, show_usd=(not cfg.show_usd))
                else:
                    update_pnl_card_config(actor_id, show_stake=(not cfg.show_stake))
                if ctx == "prev_p":
                    _send_pnlcard_preview(actor_id, chat_id, user_info, market_type="poly")
                    return
                if ctx == "prev_c":
                    _send_pnlcard_preview(actor_id, chat_id, user_info, market_type="crypto")
                    return
                if ctx.startswith("c:"):
                    if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                        return
                    _send_crypto_flex_card(actor_id, chat_id, user_info, trade_ref=ctx[2:])
                    return
                if ctx.startswith("p:"):
                    if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                        return
                    _send_poly_flex_card(actor_id, chat_id, user_info, trade_ref=ctx[2:])
                    return
            elif sub_action.startswith("dim:"):
                lvl = sub_action.split(":", 1)[1]
                if lvl in DIM_LEVELS:
                    update_pnl_card_config(actor_id, dim_level=lvl)
            elif sub_action.startswith("theme:"):
                th = sub_action.split(":", 1)[1]
                if th in CARD_THEMES:
                    update_pnl_card_config(actor_id, theme=th)
            elif sub_action.startswith("preview:"):
                m_type = sub_action.split(":", 1)[1]
                _send_pnlcard_preview(actor_id, chat_id, user_info, market_type=("poly" if m_type == "poly" else "crypto"))
                return

            studio_msg, studio_kb = _build_pnlcard_studio_message_and_kb(actor_id, user_info)
            send_telegram_message(studio_msg, chat_id=chat_id, reply_markup=studio_kb)
            return

        # Normalize data as standard command with slash if needed
        cmd_text = data if data.startswith("/") else f"/{data}"

        synthetic_msg = {
            "chat": {"id": chat_id},
            "from": user_info,
            "text": cmd_text,
        }
        handle_message(synthetic_msg)
    except Exception as exc:
        print(f"[CallbackQuery] Unhandled error: {sanitize_secrets(exc)}")
        try:
            send_telegram_message(f"⚠️ Error processing button action: {html.escape(sanitize_secrets(exc))}", chat_id=chat_id)
        except Exception:
            pass


_CRYPTO_DAILY_COMMANDS = {"/summary", "/daily", "/pnl"}
_CRYPTO_WEEKLY_COMMANDS = {
    "/weekly", "/7d", "/7dsummary", "/week", "/weeksummary",
    "/cweekly", "/cryptoweekly", "/crypto7d",
}
_CRYPTO_MONTHLY_COMMANDS = {
    "/monthly", "/30d", "/30dsummary", "/month", "/monthsummary",
    "/cmonthly", "/cryptomonthly", "/crypto30d", "/volume", "/cvolume",
}
_CRYPTO_SUMMARY_COMMANDS = _CRYPTO_DAILY_COMMANDS | _CRYPTO_WEEKLY_COMMANDS | _CRYPTO_MONTHLY_COMMANDS
_POLY_DAILY_COMMANDS = {"/psummary", "/polysummary", "/pdaily", "/ppnl", "/ksummary", "/kalshisummary", "/kdaily", "/kpnl"}
_POLY_WEEKLY_COMMANDS = {
    "/pweekly", "/p7d", "/polyweekly", "/p7dsummary", "/pweek",
    "/predweekly", "/pred7d", "/predictionweekly", "/predictionsweekly", "/p7days",
    "/kweekly", "/k7d", "/kalshiweekly", "/k7dsummary", "/kweek",
}
_POLY_MONTHLY_COMMANDS = {
    "/pmonthly", "/p30d", "/polymonthly", "/p30dsummary", "/pmonth",
    "/predmonthly", "/pred30d", "/predictionmonthly", "/predictionsmonthly", "/p30days",
    "/kmonthly", "/k30d", "/kalshimonthly", "/k30dsummary", "/kmonth",
    "/pvolume", "/kvolume",
}
_POLY_SUMMARY_COMMANDS = _POLY_DAILY_COMMANDS | _POLY_WEEKLY_COMMANDS | _POLY_MONTHLY_COMMANDS
_WEEKLY_COMMANDS = _CRYPTO_WEEKLY_COMMANDS | _POLY_WEEKLY_COMMANDS
_MONTHLY_COMMANDS = _CRYPTO_MONTHLY_COMMANDS | _POLY_MONTHLY_COMMANDS
_WEEKLY_SUBCMDS = {"7d", "7", "week", "weekly", "7days", "7day"}
_MONTHLY_SUBCMDS = {"30d", "30", "month", "monthly", "30days", "30day", "vol", "volume"}
_CALENDAR_MTD_SUBCMDS = {"mtd", "thismonth", "this_month"}


def _is_yyyy_mm_token(token: str) -> bool:
    t = token.strip()
    return len(t) == 7 and t[:4].isdigit() and t[4] == "-" and t[5:7].isdigit() and (1 <= int(t[5:7]) <= 12)


def _parse_summary_args(command: str, subcmd: str) -> tuple[str, str | None]:
    """Resolve summary period ('daily', 'weekly', or 'monthly') plus optional YYYY-MM-DD / YYYY-MM / mtd target."""
    sub_clean = (subcmd or "").strip()
    sub_low = sub_clean.lower()
    if sub_low in _CALENDAR_MTD_SUBCMDS or _is_yyyy_mm_token(sub_low):
        return "monthly", sub_low
    if (command in _MONTHLY_COMMANDS) or (sub_low in _MONTHLY_SUBCMDS):
        target_date = None if (not sub_clean or sub_low in _MONTHLY_SUBCMDS) else sub_clean
        return "monthly", target_date
    if (command in _WEEKLY_COMMANDS) or (sub_low in _WEEKLY_SUBCMDS):
        target_date = None if (not sub_clean or sub_low in _WEEKLY_SUBCMDS) else sub_clean
        return "weekly", target_date
    return "daily", (sub_clean or None)


def _has_both_tiers(user_id: int | str) -> bool:
    """Return True if the user/admin has access to both Crypto and Prediction terminals."""
    return bool(is_admin(user_id) or get_user_access_tier(user_id) == "both")


def _with_switch_row(kb: dict, text: str, callback_data: str) -> dict:
    """Return a shallow-copied keyboard with a cross-terminal summary switch button."""
    rows = [list(row) for row in kb.get("inline_keyboard", [])]
    rows.append([{"text": text, "callback_data": callback_data}])
    return {"inline_keyboard": rows}


def _send_crypto_summary(
    chat_id: int | str,
    period_mode: str = "daily",
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> None:
    """Render and send the 24h, 7-day, or 30-day/monthly crypto paper performance & volume report."""
    uid = user_id if user_id is not None else chat_id
    if period_mode == "monthly":
        summary_text = get_monthly_summary_report(days=30, target_date=target_date, user_id=uid)
        reply_markup = {"inline_keyboard": [
            [
                {"text": "🔄 Refresh Monthly", "callback_data": "/monthly"},
                {"text": "📅 24h (/summary)", "callback_data": "/summary"},
                {"text": "🗓️ 7-Day (/weekly)", "callback_data": "/weekly"},
            ],
            [
                {"text": "📊 Live Positions (/status)", "callback_data": "/status"},
                {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
            ],
        ]}
    elif period_mode == "weekly":
        summary_text = get_weekly_summary_report(days=7, target_date=target_date, user_id=uid)
        reply_markup = {"inline_keyboard": [
            [
                {"text": "🔄 Refresh 7-Day", "callback_data": "/weekly"},
                {"text": "📅 24h (/summary)", "callback_data": "/summary"},
                {"text": "📆 Monthly (/monthly)", "callback_data": "/monthly"},
            ],
            [
                {"text": "📊 Live Positions (/status)", "callback_data": "/status"},
                {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
            ],
        ]}
    else:
        summary_text = get_daily_summary_report(target_date, user_id=uid)
        reply_markup = {"inline_keyboard": [
            [
                {"text": "🔄 Refresh 24h", "callback_data": "/summary"},
                {"text": "🗓️ 7-Day (/weekly)", "callback_data": "/weekly"},
                {"text": "📆 Monthly (/monthly)", "callback_data": "/monthly"},
            ],
            [
                {"text": "📊 Live Positions (/status)", "callback_data": "/status"},
                {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
            ],
        ]}
    if _has_both_tiers(uid):
        if period_mode == "monthly":
            switch_label, switch_cb = "🔮 Prediction Monthly (/pmonthly)", "/pmonthly"
        elif period_mode == "weekly":
            switch_label, switch_cb = "🔮 Prediction 7-Day (/pweekly)", "/pweekly"
        else:
            switch_label, switch_cb = "🔮 Prediction 24h (/psummary)", "/psummary"
        reply_markup = _with_switch_row(reply_markup, switch_label, switch_cb)
    send_telegram_message(summary_text, chat_id=chat_id, reply_markup=reply_markup)


def _send_poly_summary(
    chat_id: int | str,
    period_mode: str = "daily",
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> None:
    """Render and send the 24h, 7-day, or 30-day/monthly Kalshi prediction summary & volume report."""
    uid = user_id if user_id is not None else chat_id
    if period_mode == "monthly":
        sum_text, sum_kb = get_poly_monthly_summary_report(days=30, target_date=target_date, user_id=uid)
    elif period_mode == "weekly":
        sum_text, sum_kb = get_poly_weekly_summary_report(days=7, target_date=target_date, user_id=uid)
    else:
        sum_text, sum_kb = get_poly_daily_summary_report(target_date=target_date, user_id=uid)
    if _has_both_tiers(uid):
        if period_mode == "monthly":
            switch_label, switch_cb = "📈 Crypto Monthly (/monthly)", "/monthly"
        elif period_mode == "weekly":
            switch_label, switch_cb = "📈 Crypto 7-Day (/weekly)", "/weekly"
        else:
            switch_label, switch_cb = "📈 Crypto 24h (/summary)", "/summary"
        sum_kb = _with_switch_row(sum_kb, switch_label, switch_cb)
    send_telegram_message(sum_text, chat_id=chat_id, reply_markup=sum_kb)


def handle_message(message: dict) -> None:
    if not isinstance(message, dict):
        return
    chat_obj = message.get("chat") or {}
    chat_id = chat_obj.get("id")
    chat_type = str(chat_obj.get("type") or "private").lower()
    user_info = message.get("from") or {}
    if not chat_id:
        return

    actor_id = _actor_id(chat_id, user_info)
    admin_flag = is_admin(chat_id) or (user_info and is_admin(user_info.get("id")))

    # Handle user-uploaded custom PnL card background photos
    photos = message.get("photo")
    doc = message.get("document") if isinstance(message.get("document"), dict) else None
    uploaded_file_id = ""
    if isinstance(photos, list) and photos:
        last_p = photos[-1] if isinstance(photos[-1], dict) else {}
        uploaded_file_id = str(last_p.get("file_id") or "").strip()
    elif doc and str(doc.get("mime_type") or "").lower().startswith("image/"):
        uploaded_file_id = str(doc.get("file_id") or "").strip()

    caption_raw = str(message.get("caption") or "").strip()
    caption_low = caption_raw.lower()
    if uploaded_file_id:
        wants_card_bg = (
            is_awaiting_custom_photo(actor_id)
            or caption_low.startswith(("/pnlcard", "/setcard", "/card"))
            or (chat_type == "private" and not caption_low.startswith("/"))
        )
        if wants_card_bg:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if not is_auth and not admin_flag:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
                return
            set_custom_card_photo(actor_id, uploaded_file_id)
            send_telegram_message(
                "✅ <b>Custom Flex PnL Background Picture Saved!</b> 🖼️\n\n"
                "Every time you tap <b>🔥 Flex PnL</b> after closing a Crypto trade or Kalshi Prediction, your card will use this custom picture.\n\n"
                "👇 <b>Tap a button below to preview your new card or adjust contrast/$ visibility:</b>",
                chat_id=chat_id,
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "👀 Preview Crypto Card", "callback_data": "pnlcard:preview:crypto"},
                            {"text": "👀 Preview Kalshi Card", "callback_data": "pnlcard:preview:poly"},
                        ],
                        [
                            {"text": "🖼️ Card Settings (/pnlcard)", "callback_data": "/pnlcard"},
                        ],
                    ]
                },
            )
            return

    raw_text = (message.get("text") or caption_raw or "").strip()
    text = raw_text.lower()

    if not text:
        return
    parts = raw_text.split()
    command = parts[0].split("@", 1)[0].lower()
    subcmd = parts[1] if len(parts) > 1 else ""

    safe_log = command if command in ("/redeem", "/genkey", "/grant") else raw_text[:80]
    print(f"Received command '{safe_log}' from chat {chat_id} user {actor_id} (@{user_info.get('username')})")

    try:
        admin_flag = is_admin(chat_id) or (user_info and is_admin(user_info.get("id")))

        # -------------------------------------------------------------
        # 1. Public Account, Hub Menu & Help Commands
        # -------------------------------------------------------------
        if command in {"/start", "/menu", "/dashboard", "/dash", "/signals"}:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if admin_flag or is_auth:
                send_telegram_message(
                    MAIN_HUB_TEXT,
                    chat_id=chat_id,
                    reply_markup=get_main_hub_keyboard(is_admin_user=bool(admin_flag)),
                )
            else:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
            return

        if command in {"/help", "/commands", "/cmds"}:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if admin_flag:
                send_telegram_message(
                    ADMIN_HELP_TEXT,
                    chat_id=chat_id,
                    reply_markup=get_main_hub_keyboard(is_admin_user=True),
                )
            elif is_auth:
                send_telegram_message(
                    USER_HELP_TEXT,
                    chat_id=chat_id,
                    reply_markup=get_main_hub_keyboard(is_admin_user=False),
                )
            else:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
            return

        if command in {"/cryptomenu", "/cmenu"}:
            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return
            send_telegram_message(
                CRYPTO_MENU_TEXT,
                chat_id=chat_id,
                reply_markup=get_crypto_menu_keyboard(is_admin_user=bool(admin_flag)),
            )
            return

        if command in {"/polymenu", "/pmenu", "/predictionmenu", "/kalshimenu", "/kmenu"}:
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return
            send_telegram_message(
                POLY_MENU_TEXT,
                chat_id=chat_id,
                reply_markup=get_poly_menu_keyboard(is_admin_user=bool(admin_flag)),
            )
            return

        if command == "/redeem":
            if not subcmd:
                send_telegram_message(
                    "⚠️ Please provide an activation key.\n\nUsage: <code>/redeem &lt;YOUR_KEY&gt;</code>\nExample: <code>/redeem VIP-A1B2-30D</code>",
                    chat_id=chat_id,
                )
                return
            ok, msg = redeem_key(actor_id, user_info, subcmd)
            send_telegram_message(
                msg,
                chat_id=chat_id,
                reply_markup=get_main_hub_keyboard(is_admin_user=bool(admin_flag)) if ok else None,
            )
            return

        if command in {"/myplan", "/account", "/plan"}:
            send_telegram_message(
                get_user_plan_report(actor_id),
                chat_id=chat_id,
                reply_markup=get_main_hub_keyboard(is_admin_user=bool(admin_flag)),
            )
            return

        # -------------------------------------------------------------
        # 2. Admin Only Commands
        # -------------------------------------------------------------
        if command in {
            "/admin", "/genkey", "/users", "/subscribers", "/members", "/revoke", "/ban",
            "/unban", "/restore", "/grant", "/keys", "/broadcast",
            "/schedule", "/schedules", "/cancelschedule", "/delschedule", "/unschedule",
            "/autopilot", "/autopilot_status", "/autopilot_on", "/autopilot_off",
        }:
            if not admin_flag:
                send_telegram_message("🚫 <b>Access Denied:</b> This command is reserved for the Master Administrator.", chat_id=chat_id)
                return

            if command == "/admin":
                admin_msg = (
                    "👑 <b>Master Administrator Control Panel</b>\n\n"
                    "• <b>Status:</b> 🟢 Online (Cloud Database Connected)\n"
                    "• <b>Access:</b> Full Admin Authorization (Crypto + Kalshi Predictions)\n\n"
                    "<b>Generate 3-Tier Access Keys:</b>\n"
                    "• <code>/genkey 30d crypto</code> — Crypto Only Key\n"
                    "• <code>/genkey 30d poly</code> — Kalshi Prediction Only Key\n"
                    "• <code>/genkey 30d both</code> — Bundle Key (Both)\n\n"
                    "<b>Admin Controls:</b>\n"
                    "• <code>/users</code> — View all registered users & tiers\n"
                    "• <code>/grant &lt;id&gt; &lt;dur&gt; [crypto|poly|both]</code> — Direct VIP Grant\n"
                    "• <code>/revoke &lt;id&gt;</code> — Ban / Terminate User Access\n"
                    "• <code>/unban &lt;id&gt;</code> — Restore User Access\n"
                    "• <code>/keys</code> — View Available & Redeemed Keys\n"
                    "• <code>/autopilot</code> — Global 24/7 Auto-Pilot Controls\n"
                    "• <code>/broadcast &lt;msg&gt;</code> — Send Announcement to All\n"
                    "• <code>/schedule &lt;timing&gt; &lt;msg&gt;</code> — Schedule Announcement\n"
                    "• <code>/schedules</code> — View Active Schedules\n"
                    "• <code>/cancelschedule &lt;id&gt;</code> — Cancel Scheduled Alert"
                )
                send_telegram_message(admin_msg, chat_id=chat_id, reply_markup=get_admin_keyboard())
                return

            if command in {"/autopilot", "/autopilot_status", "/autopilot_on", "/autopilot_off"}:
                ap_kb = [
                    [
                        {"text": "🟢 Turn ON", "callback_data": "/autopilot on"},
                        {"text": "🔴 Turn OFF", "callback_data": "/autopilot off"},
                    ],
                    [
                        {"text": "🌟 Golden Hours Only (WAT)", "callback_data": "/autopilot golden"},
                        {"text": "🌐 24/7 All Hours", "callback_data": "/autopilot 24/7"},
                    ],
                    [
                        {"text": "👑 Admin Panel (/admin)", "callback_data": "/admin"},
                    ],
                ]
                sub_l = subcmd.lower()
                if command == "/autopilot_on" or sub_l == "on":
                    autopilot.resume()
                    mode_desc = (
                        "Golden Hours Only (8AM–1PM & 4PM–6PM WAT)"
                        if autopilot.schedule_mode == "golden_wat"
                        else "24/7 All Hours"
                    )
                    send_telegram_message(
                        f"🟢 <b>Auto-Pilot Live Calls Activated!</b>\n\n"
                        f"• <b>Scan Window:</b> <code>{mode_desc}</code>\n"
                        f"• <b>Markets:</b> <b>Crypto &amp; Memecoins</b> (setup score {autopilot.min_confidence}+/100; score is not a win probability)\n"
                        f"Whenever an A+ setup triggers, Admin + active Crypto/Bundle VIPs receive a live call with a 1-tap Enter button.",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": ap_kb},
                    )
                    return
                elif command == "/autopilot_off" or sub_l == "off":
                    autopilot.stop()
                    send_telegram_message(
                        "🔴 <b>Auto-Pilot Paused.</b>\n\nBackground scanning is suspended. Send <code>/autopilot on</code> to resume.",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": ap_kb},
                    )
                    return
                elif sub_l in ("golden", "golden_wat", "wat", "hours", "best", "24/7", "all", "247"):
                    new_mode = autopilot.set_schedule_mode(sub_l)
                    if new_mode == "golden_wat":
                        mode_msg = (
                            "🌟 <b>Auto-Pilot Set to Golden Hours Only!</b>\n\n"
                            "New live calls will only ring during:\n"
                            "• <b>Morning:</b> <code>8:00 AM – 1:00 PM WAT</code>\n"
                            "• <b>Afternoon:</b> <code>4:00 PM – 6:00 PM WAT</code>\n\n"
                            "<i>Open trades and targets are still watched 24/7!</i>"
                        )
                    else:
                        mode_msg = (
                            "🌐 <b>Auto-Pilot Set to 24/7 All Hours!</b>\n\n"
                            "The scanner will hunt around the clock and send BUY setups scoring <code>≥90/100</code> and SELL setups scoring <code>≥80/100</code> with ADX ≥20 (trend gate) day or night (setup score, not a win probability)."
                        )
                    send_telegram_message(mode_msg, chat_id=chat_id, reply_markup={"inline_keyboard": ap_kb})
                    return
                else:
                    send_telegram_message(autopilot.get_status_text(), chat_id=chat_id, reply_markup={"inline_keyboard": ap_kb})
                    return

            if command == "/genkey":
                dur = subcmd if subcmd else "30d"
                if subcmd and parse_duration_strict(dur) is None:
                    send_telegram_message(
                        "⚠️ Invalid duration. Put duration first and tier second.\n\n"
                        "Usage: <code>/genkey &lt;dur&gt; [crypto|poly|both] [note]</code>\n"
                        "Examples: <code>/genkey 30d poly</code>, <code>/genkey lifetime both</code>",
                        chat_id=chat_id,
                    )
                    return
                note_parts = parts[2:] if len(parts) > 2 else []
                tier_arg = None
                if note_parts and is_valid_tier_token(note_parts[0]):
                    tier_arg = normalize_access_tier(note_parts[0])
                    note = " ".join(note_parts[1:])
                else:
                    note = " ".join(note_parts)

                key_code, label = generate_key(dur, note, access_tier=tier_arg)
                key_tier = _STORE["keys"].get(key_code, {}).get("access_tier", "crypto")
                tier_display = format_tier_label(key_tier)
                msg = (
                    f"🔑 <b>New VIP Activation Key Generated!</b>\n\n"
                    f"• <b>Key:</b> <code>{key_code}</code>\n"
                    f"• <b>Package:</b> <b>{html.escape(tier_display)}</b>\n"
                    f"• <b>Duration:</b> <b>{label}</b>\n\n"
                    f"<i>Send this key to your subscriber. They can activate it with:</i>\n"
                    f"<code>/redeem {key_code}</code>"
                )
                send_telegram_message(msg, chat_id=chat_id)
                return

            if command in {"/users", "/subscribers", "/members"}:
                send_telegram_message(list_users_report(), chat_id=chat_id)
                return

            if command == "/keys":
                send_telegram_message(list_keys_report(), chat_id=chat_id)
                return

            if command in {"/revoke", "/ban"}:
                if not subcmd:
                    send_telegram_message("⚠️ Please specify user ID or username to revoke.\n\nUsage: <code>/revoke &lt;user_id or @username&gt;</code>", chat_id=chat_id)
                    return
                ok, msg = revoke_user(subcmd)
                send_telegram_message(msg, chat_id=chat_id)
                return

            if command in {"/unban", "/restore"}:
                if not subcmd:
                    send_telegram_message("⚠️ Please specify user ID or username to unban.\n\nUsage: <code>/unban &lt;user_id or @username&gt;</code>", chat_id=chat_id)
                    return
                ok, msg = unban_user(subcmd)
                send_telegram_message(msg, chat_id=chat_id)
                return

            if command == "/grant":
                if not subcmd:
                    send_telegram_message(
                        "⚠️ Usage: <code>/grant &lt;user_id or @username&gt; [duration] [crypto|poly|both]</code>\n"
                        "Example: <code>/grant 123456789 30d poly</code>",
                        chat_id=chat_id,
                    )
                    return
                dur = parts[2] if len(parts) > 2 else "30d"
                if parse_duration_strict(dur) is None:
                    send_telegram_message(
                        "⚠️ Invalid duration. Usage: <code>/grant &lt;id&gt; &lt;duration&gt; [crypto|poly|both]</code>\n"
                        "Example: <code>/grant 123456789 30d poly</code>",
                        chat_id=chat_id,
                    )
                    return
                tier_arg = parts[3] if len(parts) > 3 else "crypto"
                if len(parts) > 3 and not is_valid_tier_token(tier_arg):
                    send_telegram_message(
                        "⚠️ Invalid tier. Choose <code>crypto</code>, <code>poly</code> (or <code>kalshi</code>), or <code>both</code>.",
                        chat_id=chat_id,
                    )
                    return
                ok, msg = grant_user(subcmd, dur, access_tier=tier_arg)
                send_telegram_message(msg, chat_id=chat_id)
                return

            if command == "/broadcast":
                if len(parts) < 2:
                    send_telegram_message("⚠️ Usage: <code>/broadcast &lt;message text&gt;</code>", chat_id=chat_id)
                    return

                msg_body = raw_text[len(parts[0]):].strip()
                if msg_body.startswith("<") and msg_body.endswith(">"):
                    msg_body = msg_body[1:-1].strip()

                safe_msg = html.escape(msg_body)
                broadcast_text = f"📢 <b>ADMIN ANNOUNCEMENT</b>\n\n{safe_msg}"

                recipient_ids = get_all_active_chat_ids()
                sent_count = 0
                for cid in recipient_ids:
                    try:
                        send_telegram_message(broadcast_text, chat_id=cid)
                        sent_count += 1
                        time.sleep(0.04)
                    except Exception as e:
                        print(f"Failed broadcast to {cid}: {e}")
                send_telegram_message(f"✅ Broadcast sent to <b>{sent_count}</b> users.", chat_id=chat_id)
                return

            if command == "/schedule":
                if len(parts) < 3:
                    send_telegram_message(
                        "⚠️ <b>Usage:</b> <code>/schedule &lt;timing&gt; &lt;message&gt;</code>\n\n"
                        "<b>Examples:</b>\n"
                        "• One-time: <code>/schedule in 2h Market Open alert!</code>\n"
                        "• Recurring: <code>/schedule every 24h Daily market check</code>\n"
                        "• Daily UTC: <code>/schedule daily 08:30 Good morning traders!</code>",
                        chat_id=chat_id,
                    )
                    return

                sub_lower = subcmd.lower()
                if sub_lower in {"in", "every", "daily"} and len(parts) >= 4:
                    time_expr = f"{parts[1]} {parts[2]}"
                    msg_start_idx = 3
                else:
                    time_expr = parts[1]
                    msg_start_idx = 2

                msg_text = " ".join(parts[msg_start_idx:])
                if msg_text.startswith("<") and msg_text.endswith(">"):
                    msg_text = msg_text[1:-1].strip()

                ok, resp = create_scheduled_broadcast(time_expr, msg_text, target="all")
                send_telegram_message(resp, chat_id=chat_id)
                return

            if command in {"/schedules", "/scheduled"}:
                send_telegram_message(list_schedules_report(), chat_id=chat_id)
                return

            if command in {"/cancelschedule", "/delschedule", "/unschedule"}:
                if not subcmd:
                    send_telegram_message("⚠️ Usage: <code>/cancelschedule &lt;Schedule ID&gt;</code>\nExample: <code>/cancelschedule SB-101</code>", chat_id=chat_id)
                    return
                ok, resp = cancel_schedule(subcmd)
                send_telegram_message(resp, chat_id=chat_id)
                return

        # -------------------------------------------------------------
        # 3. Kalshi Prediction Engine Commands (Requires 'poly' Tier)
        # -------------------------------------------------------------
        if command in (
            {
                "/poly", "/p1", "/predict", "/predictions", "/kalshi", "/k1",
                "/polybet", "/pbet", "/kalshibet", "/kbet",
                "/penter", "/polyenter", "/kenter",
                "/pstatus", "/polystatus", "/pbets", "/kstatus", "/kbets",
                "/pclose", "/polyclose", "/pcashout", "/kclose",
                "/pflex", "/kflex", "/polyflex", "/kalshiflex",
                "/pwallet", "/polywallet", "/pstats", "/preset", "/kwallet", "/kstats", "/kreset",
            }
            | _POLY_SUMMARY_COMMANDS
        ):
            if not _verify_tier_access(actor_id, user_info, "poly", reply_chat_id=chat_id):
                return

            if command in {"/poly", "/p1", "/predict", "/predictions", "/kalshi", "/k1"}:
                topic = " ".join(parts[1:]).strip() if len(parts) > 1 else ""
                send_telegram_message("🔮 Scanning live Kalshi markets &amp; order flow (Goat Funded feed). One moment...", chat_id=chat_id)
                try:
                    check_open_poly_trades(user_id=actor_id)
                except Exception:
                    pass

                psettings = get_poly_settings(user_id=actor_id)
                bet_amt = psettings.get("bet_size_usd", 10.0)
                scan_msg, picks = _run_kalshi_scan(topic, bet_amt, actor_id)
                buttons = []
                bet_row = []
                for idx, sig in enumerate(picks, start=1):
                    btn_label = f"🎯 #{idx}: {sig.action} @ {sig.entry_price * 100:.0f}¢ (${bet_amt:g})"
                    cb_val = f"poly_enter:{sig.market_id}:{sig.side}"
                    if len(cb_val.encode("utf-8")) > 64:
                        cb_val = f"poly_enter:{sig.market_id}"
                    if len(cb_val.encode("utf-8")) > 64:
                        cb_val = f"poly_enter:{idx}"
                    bet_row.append({"text": btn_label, "callback_data": cb_val})
                    if len(bet_row) == 2:
                        buttons.append(bet_row)
                        bet_row = []
                if bet_row:
                    buttons.append(bet_row)

                buttons.append([
                    {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                    {"text": "💼 Wallet (/pwallet)", "callback_data": "/pwallet"},
                ])
                buttons.append([
                    {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                    {"text": "📱 Main Menu", "callback_data": "/menu"},
                ])
                send_telegram_message(scan_msg, chat_id=chat_id, reply_markup={"inline_keyboard": buttons})
                return

            if command in {"/polybet", "/pbet", "/kalshibet", "/kbet"}:
                if not subcmd:
                    psettings = get_poly_settings(user_id=actor_id)
                    bet_kb = [
                        [
                            {"text": "$5", "callback_data": "/polybet 5"},
                            {"text": "$10", "callback_data": "/polybet 10"},
                            {"text": "$25", "callback_data": "/polybet 25"},
                        ],
                        [
                            {"text": "$50", "callback_data": "/polybet 50"},
                            {"text": "$100", "callback_data": "/polybet 100"},
                            {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                        ],
                    ]
                    send_telegram_message(
                        f"💵 <b>Current Kalshi Bet Amount:</b> <code>${psettings['bet_size_usd']:,.2f}</code> per pick\n"
                        f"• <b>Prediction Wallet Balance:</b> <code>${psettings['virtual_balance']:,.2f}</code>\n\n"
                        f"Tap a button below or type: <code>/polybet &lt;amount&gt;</code>\n"
                        f"Example: <code>/polybet 10</code>",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": bet_kb},
                    )
                    return
                clean_val = subcmd.replace("$", "").replace(",", "").strip()
                try:
                    val = float(clean_val)
                    if not math.isfinite(val):
                        raise ValueError("non-finite")
                    ok, msg = set_poly_bet_size(val, user_id=actor_id)
                    send_telegram_message(
                        msg,
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": [[{"text": "🔮 Scan Kalshi (/poly)", "callback_data": "/poly"}]]},
                    )
                except ValueError:
                    send_telegram_message("❌ Invalid bet amount. Example: <code>/polybet 10</code>", chat_id=chat_id)
                return

            if command in {"/penter", "/polyenter", "/kenter"}:
                if not subcmd:
                    send_telegram_message(
                        "⚠️ Specify which prediction number from your <code>/poly</code> scan to enter.\n\n"
                        "Usage: <code>/penter &lt;1-5&gt;</code>\n"
                        "Example: <code>/penter 1</code>",
                        chat_id=chat_id,
                    )
                    return
                sig = get_cached_signal(actor_id, subcmd)
                if not sig:
                    send_telegram_message(
                        "⚠️ Could not find that signal number in your recent scan. Run <code>/poly</code> first and tap <b>Enter</b> or type <code>/penter 1</code>!",
                        chat_id=chat_id,
                    )
                    return
                ok, enter_msg, _ = open_poly_trade(sig, user_id=actor_id)
                send_telegram_message(
                    enter_msg,
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [
                        [
                            {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                            {"text": "💼 Wallet (/pwallet)", "callback_data": "/pwallet"},
                        ]
                    ]},
                )
                return

            if command in {"/pstatus", "/polystatus", "/pbets", "/kstatus", "/kbets"}:
                status_text, status_kb = get_poly_status_report(user_id=actor_id)
                send_telegram_message(status_text, chat_id=chat_id, reply_markup=status_kb)
                return

            if command in {"/pclose", "/polyclose", "/pcashout", "/kclose"}:
                if not subcmd:
                    send_telegram_message(
                        "⚠️ Specify the prediction number from <code>/pstatus</code> to cash out, or use <code>/pclose all</code>.\n"
                        "Example: <code>/pclose 1</code>",
                        chat_id=chat_id,
                    )
                    return
                if subcmd.lower() in ("all", "closeall"):
                    _, close_msg = close_all_poly_trades(user_id=actor_id)
                    send_telegram_message(close_msg, chat_id=chat_id)
                    return
                ok, close_msg, closed_obj = close_poly_trade(subcmd, reason="MANUAL_CLOSE", user_id=actor_id)
                close_kb = build_poly_flex_keyboard(closed_obj.pos_id) if (ok and closed_obj is not None) else None
                send_telegram_message(close_msg, chat_id=chat_id, reply_markup=close_kb)
                return

            if command in {"/pflex", "/kflex", "/polyflex", "/kalshiflex"}:
                _send_poly_flex_card(actor_id, chat_id, user_info, trade_ref=subcmd)
                return

            if command in {"/preset", "/kreset"} or (command in {"/pwallet", "/polywallet", "/kwallet"} and subcmd.lower() == "reset"):
                amt_str = parts[2] if (command not in {"/preset", "/kreset"} and len(parts) > 2) else (subcmd if command in {"/preset", "/kreset"} else "100")
                start_bal = 100.0
                if amt_str and amt_str.lower() != "reset":
                    try:
                        start_bal = float(amt_str.replace("$", "").replace(",", "").strip())
                        if not math.isfinite(start_bal):
                            raise ValueError("non-finite")
                    except ValueError:
                        send_telegram_message("❌ Invalid balance amount. Example: <code>/pwallet reset 100</code>", chat_id=chat_id)
                        return
                ok, msg = reset_poly_wallet(start_bal, user_id=actor_id)
                send_telegram_message(
                    msg,
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [[{"text": "🔮 Prediction Menu", "callback_data": "menu_poly"}]]},
                )
                return

            if command in _POLY_SUMMARY_COMMANDS:
                period_mode, target_date = _parse_summary_args(command, subcmd)
                _send_poly_summary(chat_id, period_mode=period_mode, target_date=target_date, user_id=actor_id)
                return

            if command in {"/pwallet", "/polywallet", "/pstats", "/kwallet", "/kstats"}:
                wallet_text, wallet_kb = get_poly_wallet_report(user_id=actor_id)
                send_telegram_message(wallet_text, chat_id=chat_id, reply_markup=wallet_kb)
                return

        # -------------------------------------------------------------
        # 4. Shared Commands (Scan Time & News)
        # -------------------------------------------------------------
        if command in {"/time", "/times", "/scantime", "/scantimes", "/tradingtime"}:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if not is_auth and not admin_flag:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
                return
            send_telegram_message(
                SCAN_TIME_TEXT,
                chat_id=chat_id,
                reply_markup={"inline_keyboard": [
                    [
                        {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                    ],
                    [
                        {"text": "📱 Main Menu (/menu)", "callback_data": "/menu"},
                    ],
                ]},
            )
            return

        if command in {"/pnlcard", "/setcard", "/cardsettings", "/flexsettings"}:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if not is_auth and not admin_flag:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
                return
            sub_low = subcmd.lower()
            if sub_low in ("upload", "photo", "pic", "picture", "bg"):
                mark_awaiting_custom_photo(actor_id, True)
                send_telegram_message(
                    "📸 <b>Send Your Custom PnL Card Picture Now!</b>\n\n"
                    "Drop any photo in this chat within the next 10 minutes to set it as your Flex PnL card background.",
                    chat_id=chat_id,
                )
                return
            if sub_low in ("clear", "clearphoto", "resetphoto", "default"):
                clear_custom_card_photo(actor_id)
            elif sub_low in ("name", "handle", "tag"):
                custom_val = " ".join(parts[2:]).strip()
                if custom_val.lower() in ("off", "hide", "none"):
                    update_pnl_card_config(actor_id, show_handle=False)
                elif custom_val.lower() in ("reset", "default"):
                    update_pnl_card_config(actor_id, custom_handle="", show_handle=True)
                elif custom_val:
                    update_pnl_card_config(actor_id, custom_handle=custom_val[:28], show_handle=True)
                else:
                    send_telegram_message(
                        "🏷️ Usage: <code>/pnlcard name @YourHandle</code> (or <code>/pnlcard name reset</code>)",
                        chat_id=chat_id,
                    )
                    return
            elif sub_low in ("usd", "dollar", "dollars", "profit", "profits"):
                arg2 = parts[2].lower() if len(parts) > 2 else ""
                curr_cfg = get_pnl_card_config(actor_id)
                new_usd = True if arg2 == "on" else (False if arg2 == "off" else (not curr_cfg.show_usd))
                update_pnl_card_config(actor_id, show_usd=new_usd)
            elif sub_low in ("stake", "margin", "amount", "entry"):
                arg2 = parts[2].lower() if len(parts) > 2 else ""
                curr_cfg = get_pnl_card_config(actor_id)
                new_stk = True if arg2 == "on" else (False if arg2 == "off" else (not curr_cfg.show_stake))
                update_pnl_card_config(actor_id, show_stake=new_stk)
            elif sub_low in ("hideall", "%only", "roionly"):
                update_pnl_card_config(actor_id, show_usd=False, show_stake=False)
            elif sub_low == "showall":
                update_pnl_card_config(actor_id, show_usd=True, show_stake=True)
            elif sub_low == "preview":
                m_arg = parts[2].lower() if len(parts) > 2 else ("poly" if get_user_access_tier(actor_id) == "poly" and not admin_flag else "crypto")
                _send_pnlcard_preview(actor_id, chat_id, user_info, market_type=("poly" if m_arg in ("poly", "kalshi", "prediction") else "crypto"))
                return

            studio_msg, studio_kb = _build_pnlcard_studio_message_and_kb(actor_id, user_info)
            send_telegram_message(studio_msg, chat_id=chat_id, reply_markup=studio_kb)
            return

        if command in {"/news", "/catalyst", "/catalysts"}:
            is_auth, _ = is_user_authorized(actor_id, user_info)
            if not is_auth and not admin_flag:
                send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
                return
            send_telegram_message("Fetching latest breaking catalysts. One moment...", chat_id=chat_id)
            news_text = format_news_summary(limit=5)
            send_telegram_message(news_text, chat_id=chat_id)
            return

        # -------------------------------------------------------------
        # 5. Crypto & Memecoin Commands (Requires 'crypto' Tier)
        # -------------------------------------------------------------
        crypto_commands = set(COMMANDS.keys()) | _CRYPTO_SUMMARY_COMMANDS | {
            "/status", "/trades", "/paper", "/wallet",
            "/history", "/trades_history",
            "/resethistory", "/resetpnl", "/clearhistory", "/clearpnl",
            "/resetaccount", "/resetpaper", "/resetall", "/factoryreset",
            "/setbalance", "/paper_balance",
            "/setsize", "/paper_size", "/lotsize", "/setlot", "/margin",
            "/setleverage", "/leverage", "/lev", "/setlev",
            "/enter", "/paper_enter", "/trade",
            "/close", "/closeall",
            "/flex", "/cflex", "/cryptoflex",
        }

        if command in crypto_commands:
            # If a Prediction-only user types /summary, /weekly, /monthly, or /flex, automatically show their Kalshi version
            if get_user_access_tier(actor_id) == "poly" and not admin_flag:
                if command in _CRYPTO_SUMMARY_COMMANDS:
                    period_mode, target_date = _parse_summary_args(command, subcmd)
                    _send_poly_summary(chat_id, period_mode=period_mode, target_date=target_date, user_id=actor_id)
                    return
                if command == "/flex":
                    _send_poly_flex_card(actor_id, chat_id, user_info, trade_ref=subcmd)
                    return

            if not _verify_tier_access(actor_id, user_info, "crypto", reply_chat_id=chat_id):
                return

            if command in {"/status", "/trades", "/paper", "/wallet"}:
                status_text, status_keyboard = get_status_report(user_id=actor_id)
                send_telegram_message(status_text, chat_id=chat_id, reply_markup=status_keyboard)
                return

            if command in _CRYPTO_SUMMARY_COMMANDS:
                period_mode, target_date = _parse_summary_args(command, subcmd)
                _send_crypto_summary(chat_id, period_mode=period_mode, target_date=target_date, user_id=actor_id)
                return

            if command in {"/history", "/trades_history"}:
                send_telegram_message(
                    get_trade_history_report(user_id=actor_id),
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [[{"text": "📈 Crypto Menu", "callback_data": "menu_crypto"}]]},
                )
                return

            if command in {"/resethistory", "/resetpnl", "/clearhistory", "/clearpnl"}:
                ok, msg = reset_trade_history(user_id=actor_id)
                send_telegram_message(
                    msg,
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [
                        [
                            {"text": "📊 View Status", "callback_data": "/status"},
                            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        ]
                    ]},
                )
                return

            if command in {"/resetaccount", "/resetpaper", "/resetall", "/factoryreset"}:
                if not subcmd:
                    reset_kb = [
                        [
                            {"text": "⚠️ Reset ($100)", "callback_data": "/resetaccount 100"},
                            {"text": "⚠️ Reset ($1,000)", "callback_data": "/resetaccount 1000"},
                        ],
                        [
                            {"text": "⚠️ Reset ($10,000)", "callback_data": "/resetaccount confirm"},
                            {"text": "⚠️ Reset ($25,000)", "callback_data": "/resetaccount 25000"},
                        ],
                        [
                            {"text": "❌ Cancel (Crypto Menu)", "callback_data": "menu_crypto"},
                        ],
                    ]
                    send_telegram_message(
                        "⚠️ <b>Confirm Crypto Paper Account Reset?</b>\n\n"
                        "This action will:\n"
                        "• Close and clear all active open crypto trades\n"
                        "• Wipe crypto trade history and PnL statistics\n"
                        "• Reset virtual balance to starting capital\n\n"
                        "Tap a button below or specify custom balance: <code>/resetaccount &lt;amount&gt;</code>",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": reset_kb},
                    )
                    return
                starting_balance = 10000.0
                if subcmd.lower() != "confirm":
                    clean_val = subcmd.replace("$", "").replace(",", "").strip()
                    try:
                        starting_balance = float(clean_val)
                        if not math.isfinite(starting_balance):
                            raise ValueError("non-finite")
                    except ValueError:
                        send_telegram_message("❌ Invalid balance. Usage: <code>/resetaccount [starting_balance]</code> (e.g. <code>/resetaccount 100</code>)", chat_id=chat_id)
                        return
                ok, msg = reset_paper_account(starting_balance, user_id=actor_id)
                send_telegram_message(
                    msg,
                    chat_id=chat_id,
                    reply_markup={"inline_keyboard": [
                        [
                            {"text": "📊 Live Status", "callback_data": "/status"},
                            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        ]
                    ]},
                )
                return

            if command in {"/setbalance", "/paper_balance"}:
                if not subcmd:
                    settings = get_paper_settings(user_id=actor_id)
                    bal_kb = [
                        [
                            {"text": "$100", "callback_data": "/setbalance 100"},
                            {"text": "$1,000", "callback_data": "/setbalance 1000"},
                            {"text": "$5,000", "callback_data": "/setbalance 5000"},
                        ],
                        [
                            {"text": "$10,000", "callback_data": "/setbalance 10000"},
                            {"text": "$25,000", "callback_data": "/setbalance 25000"},
                            {"text": "$50,000", "callback_data": "/setbalance 50000"},
                        ],
                        [
                            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        ],
                    ]
                    send_telegram_message(
                        f"💼 <b>Current Crypto Virtual Balance:</b> <code>${settings['virtual_balance']:,.2f}</code>\n\n"
                        f"Tap a quick-set button below or type: <code>/setbalance &lt;amount&gt;</code>\n"
                        f"Example: <code>/setbalance 100</code>",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": bal_kb},
                    )
                    return
                clean_val = subcmd.replace("$", "").replace(",", "").strip()
                try:
                    val = float(clean_val)
                    if not math.isfinite(val):
                        raise ValueError("non-finite")
                    ok, msg = set_virtual_balance(val, user_id=actor_id)
                    send_telegram_message(
                        msg,
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": [[{"text": "📈 Crypto Menu", "callback_data": "menu_crypto"}]]},
                    )
                except ValueError:
                    send_telegram_message("❌ Invalid balance amount. Example: <code>/setbalance 100</code>", chat_id=chat_id)
                return

            if command in {"/setsize", "/paper_size", "/lotsize", "/setlot", "/margin"}:
                if not subcmd:
                    settings = get_paper_settings(user_id=actor_id)
                    size_kb = [
                        [
                            {"text": "$10", "callback_data": "/setsize 10"},
                            {"text": "$25", "callback_data": "/setsize 25"},
                            {"text": "$50", "callback_data": "/setsize 50"},
                        ],
                        [
                            {"text": "$100", "callback_data": "/setsize 100"},
                            {"text": "$500", "callback_data": "/setsize 500"},
                            {"text": "$1,000", "callback_data": "/setsize 1000"},
                        ],
                        [
                            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        ],
                    ]
                    send_telegram_message(
                        f"⚙️ <b>Current Crypto Trade Margin:</b> <code>${settings['trade_size_usd']:,.2f}</code> per entry\n\n"
                        f"Tap a quick-set button below or type: <code>/setsize &lt;amount&gt;</code>\n"
                        f"Example: <code>/setsize 10</code>",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": size_kb},
                    )
                    return
                clean_val = subcmd.replace("$", "").replace(",", "").strip()
                try:
                    val = float(clean_val)
                    if not math.isfinite(val):
                        raise ValueError("non-finite")
                    ok, msg = set_trade_size(val, user_id=actor_id)
                    send_telegram_message(
                        msg,
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": [[{"text": "📈 Crypto Menu", "callback_data": "menu_crypto"}]]},
                    )
                except ValueError:
                    send_telegram_message("❌ Invalid size amount. Example: <code>/setsize 10</code>", chat_id=chat_id)
                return

            if command in {"/setleverage", "/leverage", "/lev", "/setlev"}:
                if not subcmd:
                    settings = get_paper_settings(user_id=actor_id)
                    lev = settings.get("leverage", 1.0)
                    margin = settings.get("trade_size_usd", 1000.0)
                    lev_kb = [
                        [
                            {"text": "1x Spot", "callback_data": "/setleverage 1x"},
                            {"text": "5x", "callback_data": "/setleverage 5x"},
                            {"text": "10x", "callback_data": "/setleverage 10x"},
                        ],
                        [
                            {"text": "20x", "callback_data": "/setleverage 20x"},
                            {"text": "25x", "callback_data": "/setleverage 25x"},
                            {"text": "50x", "callback_data": "/setleverage 50x"},
                        ],
                        [
                            {"text": "75x", "callback_data": "/setleverage 75x"},
                            {"text": "100x", "callback_data": "/setleverage 100x"},
                            {"text": "125x Max", "callback_data": "/setleverage 125x"},
                        ],
                        [
                            {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
                        ],
                    ]
                    send_telegram_message(
                        f"⚙️ <b>Current Paper Trading Leverage:</b> <code>{lev:g}x</code>\n"
                        f"• <b>Margin Per Trade:</b> <code>${margin:,.2f}</code>\n"
                        f"• <b>Total Buying Power:</b> <code>${margin * lev:,.2f}</code>\n\n"
                        f"Tap a quick-set button below or type: <code>/setleverage &lt;multiplier&gt;</code>\n"
                        f"<i>(Range: 1x to 125x)</i>",
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": lev_kb},
                    )
                    return
                clean_val = subcmd.lower().replace("x", "").strip()
                try:
                    val = float(clean_val)
                    if not math.isfinite(val):
                        raise ValueError("non-finite")
                    ok, msg = set_leverage(val, user_id=actor_id)
                    send_telegram_message(
                        msg,
                        chat_id=chat_id,
                        reply_markup={"inline_keyboard": [[{"text": "📈 Crypto Menu", "callback_data": "menu_crypto"}]]},
                    )
                except ValueError:
                    send_telegram_message("❌ Invalid leverage amount. Example: <code>/setleverage 25x</code>", chat_id=chat_id)
                return

            if command in {"/enter", "/paper_enter", "/trade"}:
                if not subcmd:
                    send_telegram_message(
                        "⚠️ Please specify a symbol to enter.\n\n"
                        "Usage: <code>/enter &lt;symbol&gt;</code>\n"
                        "Example: <code>/enter BTC</code> or <code>/enter SOL</code>",
                        chat_id=chat_id,
                    )
                    return
                target_sym = normalize_symbol(subcmd)
                explicit_side = parts[2].upper().strip() if len(parts) > 2 else ""
                if explicit_side in ("BUY", "LONG"):
                    req_action = "BUY"
                elif explicit_side in ("SELL", "SHORT"):
                    req_action = "SELL"
                else:
                    req_action = None

                try:
                    candles = fetch_live_candles(target_sym, interval="4h", outputsize=300)
                    report = _analyze_setup_fresh(target_sym, candles, min_confidence=MANUAL_SCAN_MIN_SCORE)
                    if req_action:
                        action = req_action
                    elif report.action in ("BUY", "LONG"):
                        action = "BUY"
                    elif report.action in ("SELL", "SHORT"):
                        action = "SELL"
                    else:
                        disp = html.escape(DISPLAY_NAMES.get(target_sym, target_sym.replace("_", "/")))
                        wait_msg = (
                            f"⏸️ <b>{disp} is currently on WAIT</b>\n\n"
                            f"{report.to_message()}\n\n"
                            f"<i>No setup scoring {MANUAL_SCAN_MIN_SCORE}+/100 is active right now (setup score is not a win probability). If you still want to force a manual entry on {disp}, choose a direction below:</i>"
                        )
                        force_kb = {
                            "inline_keyboard": [
                                [
                                    {"text": f"🟢 Force BUY {disp}", "callback_data": f"paper_force:{target_sym}:BUY"},
                                    {"text": f"🔴 Force SELL {disp}", "callback_data": f"paper_force:{target_sym}:SELL"},
                                ],
                                [{"text": "📈 Crypto Menu", "callback_data": "menu_crypto"}],
                            ]
                        }
                        send_telegram_message(wait_msg, chat_id=chat_id, reply_markup=force_kb)
                        return
                    _open_crypto_trade_from_signal(
                        actor_id,
                        target_sym,
                        action,
                        enforce_fresh_guard=False,
                        candles=candles,
                        report=report,
                        reply_chat_id=chat_id,
                    )
                except Exception as e:
                    send_telegram_message(
                        f"❌ Failed to enter paper trade for <code>{html.escape(target_sym)}</code>: {html.escape(sanitize_secrets(e))}",
                        chat_id=chat_id,
                    )
                return

            if command in {"/close", "/closeall"}:
                if command == "/closeall" or subcmd.lower() in ("all", "closeall"):
                    cnt, close_msg = close_all_open_trades(user_id=actor_id)
                    send_telegram_message(close_msg, chat_id=chat_id)
                    return
                if not subcmd:
                    send_telegram_message(
                        "⚠️ Specify a symbol to close, or use <code>/closeall</code>.\n"
                        "Example: <code>/close BTC</code>",
                        chat_id=chat_id,
                    )
                    return
                target_sym = normalize_symbol(subcmd)
                curr_price = None
                try:
                    candles = fetch_live_candles(target_sym)
                    if not candles.empty:
                        curr_price = float(candles.iloc[-1]["close"])
                except Exception:
                    pass
                if curr_price is None or curr_price <= 0:
                    disp = html.escape(DISPLAY_NAMES.get(target_sym, target_sym.replace("_", "/")))
                    send_telegram_message(
                        f"⚠️ Could not fetch live market price for <b>{disp}</b> right now. Please try <code>/close {html.escape(subcmd)}</code> again in a moment.",
                        chat_id=chat_id,
                    )
                    return
                ok, msg, closed_hist = close_paper_trade(target_sym, curr_price, reason="MANUAL_CLOSE", user_id=actor_id)
                close_kb = (
                    build_crypto_flex_keyboard(closed_hist.get("id", target_sym))
                    if (ok and isinstance(closed_hist, dict))
                    else None
                )
                send_telegram_message(msg, chat_id=chat_id, reply_markup=close_kb)
                return

            if command in {"/flex", "/cflex", "/cryptoflex"}:
                _send_crypto_flex_card(actor_id, chat_id, user_info, trade_ref=subcmd)
                return

            if command in COMMANDS:
                send_telegram_message("Scanning crypto market. One moment...", chat_id=chat_id)
                try:
                    check_open_trades(user_id=actor_id)
                except Exception:
                    pass
                message_text, setups = build_session_scan(COMMANDS[command], min_confidence=65)
                reply_markup = None
                if setups:
                    buttons = []
                    for stp in setups:
                        disp = DISPLAY_NAMES.get(stp.symbol, stp.symbol.replace("_", "/"))
                        record_signal_snapshot(
                            stp.symbol,
                            stp.action,
                            stp.entry,
                            stp.tp1 or stp.take_profit,
                            stp.stop_loss,
                            stp.confidence,
                        )
                        btn_text = f"🚀 Enter {disp} ({stp.action})"
                        buttons.append([{"text": btn_text, "callback_data": f"paper_enter:{stp.symbol}:{stp.action}:{stp.confidence}"}])
                    reply_markup = {"inline_keyboard": buttons}
                send_telegram_message(message_text, chat_id=chat_id, reply_markup=reply_markup)
                return

        # Check general auth before saying unknown command
        is_auth, auth_status = is_user_authorized(actor_id, user_info)
        if not is_auth and not admin_flag:
            send_telegram_message(UNAUTHORIZED_HELP_TEXT, chat_id=chat_id)
            return

        send_telegram_message("Unknown command. Send <code>/menu</code> to open the Crypto & Prediction menus.", chat_id=chat_id)
    except Exception as exc:
        safe_cmd = html.escape(command)
        safe_err = html.escape(sanitize_secrets(exc))
        print(f"Error handling command '{command}' for chat {chat_id}: {sanitize_secrets(exc)}")
        try:
            send_telegram_message(f"Error processing <code>{safe_cmd}</code>: {safe_err}", chat_id=chat_id)
        except Exception:
            pass


def main() -> None:
    print("Starting AutoPilot background engine...")
    autopilot.start_background()
    print("Telegram command bot is active and listening for messages...")
    offset = None

    while True:
        payload = {"timeout": 10}
        if offset is not None:
            payload["offset"] = offset

        try:
            try:
                process_due_broadcasts()
            except Exception as e:
                print(f"[ScheduledBroadcast] Loop error: {e}")

            updates = telegram_request("getUpdates", payload, timeout=25).get("result", [])

            for update in updates:
                offset = update["update_id"] + 1
                try:
                    if isinstance(update.get("message"), dict):
                        handle_message(update["message"])
                    elif isinstance(update.get("callback_query"), dict):
                        handle_callback_query(update["callback_query"])
                except Exception as upd_exc:
                    print(f"[Polling] Update {update.get('update_id')} error: {sanitize_secrets(upd_exc)}")

        except Exception as exc:
            print(f"Polling error: {sanitize_secrets(exc)}")
            time.sleep(3)


if __name__ == "__main__":
    main()
