import calendar
import contextlib
import copy
from dataclasses import dataclass, asdict, field, fields
from datetime import date, datetime, timedelta, timezone
import functools
import html
import json
import math
import os
from pathlib import Path
import threading
import time
import requests
from dotenv import load_dotenv

from bot.polymarket_engine import PolymarketSignal, get_live_share_price
try:  # provided by the Kalshi engine: {yes_bid,yes_ask,no_bid,no_ask,spread,ticker}
    from bot.polymarket_engine import fetch_kalshi_quote
except Exception:  # pragma: no cover - engine without quote helper
    fetch_kalshi_quote = None  # type: ignore[assignment]
from bot.telegram import send_telegram_message
from bot.web_security import acquire_redis_lock_token, release_redis_lock_token

MAX_OPEN_POSITIONS = 10
DAILY_LOSS_HALT_PCT = 0.10
MAX_ENTRY_MOVE = 0.03      # reject if ask moved >3c from the signal
MAX_ENTRY_SPREAD = 0.05    # reject if spread >5c at entry
BREAKEVEN_EPS = 0.005


def _is_win(pnl: float) -> bool:
    return pnl >= BREAKEVEN_EPS


def _is_loss(pnl: float) -> bool:
    return pnl <= -BREAKEVEN_EPS


def kalshi_fee_estimate(contracts: float, price: float) -> float:
    """Kalshi taker fee estimate for one side, rounded UP to the cent.

    fee = ceil_to_cent(0.07 * contracts * price * (1 - price)).
    Charged on entry and on exit (exit at 0/1 settlement => ~0 exit fee).
    This is an estimate of Kalshi's published formula, labelled as such.
    """
    if contracts <= 0 or price <= 0 or price >= 1:
        return 0.0
    raw = 0.07 * float(contracts) * float(price) * (1.0 - float(price))
    return math.ceil(raw * 100.0 - 1e-9) / 100.0


def _quote_for(ticker: str) -> dict | None:
    """Live Kalshi quote dict or None. In tests, only a mocked helper is used
    (no surprise network calls for fake tickers)."""
    fn = fetch_kalshi_quote
    if fn is None:
        return None
    if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(fn, "mock_calls"):
        return None
    try:
        q = fn(ticker)
    except Exception:
        return None
    return q if isinstance(q, dict) else None


def _side_bid_ask(quote: dict | None, side: str) -> tuple[float | None, float | None]:
    if not quote:
        return None, None
    prefix = "yes" if str(side).upper() == "YES" else "no"
    bid = _safe_float(quote.get(f"{prefix}_bid"), -1.0)
    ask = _safe_float(quote.get(f"{prefix}_ask"), -1.0)
    return (bid if 0 <= bid <= 1 else None), (ask if 0 < ask <= 1 else None)


# --- Store mutation mutex (see paper_engine: whole-blob store) --------------
_MUTATION_LOCAL = threading.local()


@contextlib.contextmanager
def _store_mutation_lock(ttl_seconds: int = 60, wait_seconds: float = 10.0):
    depth = getattr(_MUTATION_LOCAL, "depth", 0)
    if depth > 0:
        _MUTATION_LOCAL.depth = depth + 1
        try:
            yield True
        finally:
            _MUTATION_LOCAL.depth = depth
        return
    # Brief wait so a user tap during a cron check queues instead of failing;
    # the watcher itself passes wait_seconds=0 and simply skips a busy cycle.
    deadline = time.time() + max(0.0, wait_seconds)
    token = None
    while True:
        token = acquire_redis_lock_token(
            "poly_paper_store_mutation", ttl_seconds=max(60, int(ttl_seconds)),
            fail_closed_on_error=True,
        )
        if token is not None or time.time() >= deadline:
            break
        time.sleep(0.25)
    if token is None:
        yield False
        return
    _MUTATION_LOCAL.depth = 1
    try:
        yield True
    finally:
        _MUTATION_LOCAL.depth = 0
        release_redis_lock_token("poly_paper_store_mutation", token)


def _locked(failure, ttl_seconds: int = 60, wait_seconds: float = 10.0):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with _store_mutation_lock(ttl_seconds, wait_seconds) as ok:
                if not ok:
                    return failure() if callable(failure) else failure
                return fn(*args, **kwargs)
        return wrapper
    return deco


_SAVE_FAILED_MSG = "❌ Could not save your prediction wallet just now — nothing was changed. Please try again in a moment."


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def _filter_dataclass_kwargs(cls, raw: dict) -> dict:
    allowed = {f.name for f in fields(cls)}
    return {k: v for k, v in raw.items() if k in allowed}

load_dotenv()

DEFAULT_POLY_USER_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).split(",")[0].strip().strip("<>\"'").lstrip("@") or "default"


def _clean_uid(user_id: int | str | None) -> str:
    if user_id is None:
        return DEFAULT_POLY_USER_ID
    s = str(user_id).strip().strip("<>\"'")
    return s if s else DEFAULT_POLY_USER_ID


@dataclass
class PolyPosition:
    pos_id: str
    market_id: str
    question: str
    category: str
    side: str            # "YES" or "NO"
    confidence: int
    entry_price: float   # Share price ($0.01 - $0.99)
    tp1: float
    tp2: float
    sl: float
    bet_size_usd: float  # e.g. $10.00
    shares: float        # bet_size_usd / entry_price
    entry_time: str
    entry_ts: float
    user_id: str = DEFAULT_POLY_USER_ID
    close_ts: float = 0.0
    entry_fee_usd: float = 0.0


@dataclass
class PolyClosedTrade:
    pos_id: str
    market_id: str
    question: str
    side: str
    entry_price: float
    exit_price: float
    bet_size_usd: float
    shares: float
    pnl_usd: float
    pnl_pct: float
    exit_reason: str     # "TP1_HIT", "SL_HIT", "RESOLVED_WIN", "RESOLVED_LOSS", "MANUAL_CLOSE"
    entry_time: str
    exit_time: str
    exit_date: str
    confidence: int | None = None
    fees_usd: float = 0.0


@dataclass
class UserPolyState:
    virtual_balance: float = 100.0
    initial_balance: float = 100.0
    bet_size_usd: float = 10.0
    positions: dict[str, PolyPosition] = field(default_factory=dict)
    closed_trades: list[PolyClosedTrade] = field(default_factory=list)


class MultiUserPolyStore:
    def __init__(self) -> None:
        self.users: dict[str, UserPolyState] = {}

    def get_user_state(self, user_id: int | str | None = None) -> UserPolyState:
        uid = _clean_uid(user_id)
        if uid not in self.users:
            self.users[uid] = UserPolyState()
        return self.users[uid]


_POLY_STORE: MultiUserPolyStore | None = None
_LAST_POLY_SYNC_TS: float = 0.0
_POLY_CLOUD_LOAD_FAILED: bool = False
_POLY_HAS_CLOUD_STATE: bool = False


def _get_poly_store_path() -> Path:
    try:
        data_dir = Path("data")
        data_dir.mkdir(parents=True, exist_ok=True)
        test_file = data_dir / ".write_test_poly"
        test_file.touch()
        test_file.unlink()
        return data_dir / "poly_paper_store.json"
    except (OSError, PermissionError):
        tmp_dir = Path("/tmp/forex_bot_data")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir / "poly_paper_store.json"


def _load_poly_from_cloud() -> dict | None:
    global _POLY_CLOUD_LOAD_FAILED, _POLY_HAS_CLOUD_STATE
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(2):
        try:
            res = requests.get(f"{url}/get/poly_paper_multi_store", headers=headers, timeout=5)
            if res.status_code == 200:
                val = res.json().get("result")
                if val:
                    parsed = json.loads(val) if isinstance(val, str) else val
                    if isinstance(parsed, dict):
                        _POLY_CLOUD_LOAD_FAILED = False
                        _POLY_HAS_CLOUD_STATE = True
                        return parsed
                else:
                    _POLY_CLOUD_LOAD_FAILED = False
                    return None
            else:
                time.sleep(0.3)
        except Exception as exc:
            if attempt == 1:
                print(f"[PolyPaperEngine] Cloud load error: {exc}")
            time.sleep(0.3)
    _POLY_CLOUD_LOAD_FAILED = True
    return None


def _save_poly_to_cloud(data: dict) -> bool:
    global _POLY_CLOUD_LOAD_FAILED, _POLY_HAS_CLOUD_STATE
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return False
    headers = {"Authorization": f"Bearer {token}"}
    payload_str = json.dumps(data)
    for attempt in range(2):
        try:
            res = requests.post(
                url,
                headers=headers,
                json=["SET", "poly_paper_multi_store", payload_str],
                timeout=5,
            )
            if res.status_code == 200:
                _POLY_CLOUD_LOAD_FAILED = False
                _POLY_HAS_CLOUD_STATE = True
                return True
        except Exception as exc:
            if attempt == 1:
                print(f"[PolyPaperEngine] Cloud save error: {exc}")
            time.sleep(0.3)
    return False


def _deserialize_user_poly(u_raw: dict) -> UserPolyState:
    ustate = UserPolyState(
        virtual_balance=_safe_float(u_raw.get("virtual_balance"), 100.0),
        initial_balance=_safe_float(u_raw.get("initial_balance"), 100.0),
        bet_size_usd=_safe_float(u_raw.get("bet_size_usd"), 10.0),
    )
    raw_positions = u_raw.get("positions") if isinstance(u_raw.get("positions"), dict) else {}
    for k, v in raw_positions.items():
        if not isinstance(v, dict):
            continue
        try:
            ustate.positions[k] = PolyPosition(**_filter_dataclass_kwargs(PolyPosition, v))
        except Exception:
            continue
    raw_closed = u_raw.get("closed_trades") if isinstance(u_raw.get("closed_trades"), list) else []
    for t in raw_closed:
        if not isinstance(t, dict):
            continue
        try:
            ustate.closed_trades.append(PolyClosedTrade(**_filter_dataclass_kwargs(PolyClosedTrade, t)))
        except Exception:
            continue
    return ustate


def _serialize_poly_store(store: MultiUserPolyStore) -> dict:
    users_dict = {}
    for uid, ustate in store.users.items():
        users_dict[uid] = {
            "virtual_balance": ustate.virtual_balance,
            "initial_balance": ustate.initial_balance,
            "bet_size_usd": ustate.bet_size_usd,
            "positions": {k: asdict(v) for k, v in ustate.positions.items()},
            "closed_trades": [asdict(t) for t in ustate.closed_trades[-1500:]],
        }
    return {"users": users_dict}


def _load_poly_store(force: bool = False) -> MultiUserPolyStore:
    global _POLY_STORE, _LAST_POLY_SYNC_TS
    now = time.time()
    if _POLY_STORE is not None and (os.getenv("PYTEST_CURRENT_TEST") or (not force and (now - _LAST_POLY_SYNC_TS < 2.0))):
        return _POLY_STORE

    store = MultiUserPolyStore()
    raw = None
    cloud_configured = bool(
        os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
        and os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    )
    if not os.getenv("PYTEST_CURRENT_TEST"):
        raw = _load_poly_from_cloud()
        if cloud_configured and not raw and (_POLY_HAS_CLOUD_STATE or _POLY_CLOUD_LOAD_FAILED):
            # Cloud is source of truth and is faulting / empty after having
            # data: keep last known state, never resurrect stale local file.
            globals()["_POLY_CLOUD_LOAD_FAILED"] = True
            if _POLY_STORE is not None:
                return _POLY_STORE
            _LAST_POLY_SYNC_TS = now
            globals()["_POLY_STORE"] = store
            return store

    if not raw:
        path = _get_poly_store_path()
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception as exc:
                print(f"[PolyPaperEngine] Local load error: {exc}")

    if raw and isinstance(raw, dict):
        for uid, u_data in raw.get("users", {}).items():
            if isinstance(u_data, dict):
                try:
                    store.users[str(uid)] = _deserialize_user_poly(u_data)
                except Exception as e:
                    print(f"[PolyPaperEngine] Deserialize error for {uid}: {e}")

    _POLY_STORE = store
    _LAST_POLY_SYNC_TS = now
    return store


def _save_poly_store(store: MultiUserPolyStore) -> bool:
    """Persist; False if the authoritative copy failed (callers must not
    report success). Cloud is authoritative when configured."""
    global _POLY_STORE, _LAST_POLY_SYNC_TS
    _POLY_STORE = store
    _LAST_POLY_SYNC_TS = time.time()
    if os.getenv("PYTEST_CURRENT_TEST"):
        return True
    data = _serialize_poly_store(store)
    local_ok = True
    try:
        path = _get_poly_store_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as exc:
        print(f"[PolyPaperEngine] Local save error: {exc}")
        local_ok = False
    cloud_configured = bool(
        os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
        and os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    )
    if not cloud_configured:
        return local_ok
    if _POLY_CLOUD_LOAD_FAILED:
        print("[PolyPaperEngine] Skipping cloud save because initial cloud load failed (protecting cloud state).")
        return False
    return _save_poly_to_cloud(data)


def get_poly_settings(user_id: int | str | None = None) -> dict:
    store = _load_poly_store()
    ustate = store.get_user_state(user_id)
    return {
        "virtual_balance": ustate.virtual_balance,
        "initial_balance": ustate.initial_balance,
        "bet_size_usd": ustate.bet_size_usd,
        "open_positions_count": len(ustate.positions),
    }


@_locked((False, _SAVE_FAILED_MSG))
def set_poly_bet_size(amount: float, user_id: int | str | None = None) -> tuple[bool, str]:
    if not math.isfinite(amount) or amount <= 0:
        return False, "❌ Bet amount must be greater than $0."
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(user_id)
    ustate.bet_size_usd = round(float(amount), 2)
    if not _save_poly_store(store):
        return False, _SAVE_FAILED_MSG
    return True, (
        f"✅ <b>Kalshi Bet Amount Updated!</b>\n\n"
        f"• <b>New Bet Per Pick:</b> <code>${ustate.bet_size_usd:,.2f}</code>\n"
        f"• <b>Prediction Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>\n\n"
        f"<i>Every new prediction you enter via <code>/poly</code>, <code>/kalshi</code>, or <code>/penter</code> will now use <code>${ustate.bet_size_usd:,.2f}</code>.</i>"
    )


@_locked((False, _SAVE_FAILED_MSG))
def reset_poly_wallet(starting_balance: float = 100.0, user_id: int | str | None = None) -> tuple[bool, str]:
    if not math.isfinite(starting_balance) or starting_balance <= 0:
        return False, "❌ Starting balance must be greater than $0."
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(user_id)
    ustate.virtual_balance = round(float(starting_balance), 2)
    ustate.initial_balance = round(float(starting_balance), 2)
    ustate.positions.clear()
    ustate.closed_trades.clear()
    if not _save_poly_store(store):
        return False, _SAVE_FAILED_MSG
    return True, (
        f"🔄 <b>Kalshi Paper Wallet Reset!</b>\n\n"
        f"• <b>Starting Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>\n"
        f"• <b>Default Bet Size:</b> <code>${ustate.bet_size_usd:,.2f}</code>\n"
        f"• <b>Open Bets & History:</b> Cleared"
    )


@_locked((False, _SAVE_FAILED_MSG, None))
def open_poly_trade(
    signal: PolymarketSignal,
    user_id: int | str | None = None,
) -> tuple[bool, str, PolyPosition | None]:
    """Open a Kalshi paper bet at the live ASK (re-quoted), integer contracts.

    Rejects when the ask moved >3c from the signal, spread >5c, geometry is
    invalid, the opposite side is already held, position/daily-loss limits
    are hit, or (live) no quote is available.  In tests without a mocked
    quote helper it falls back to the signal's ask/entry price.
    """
    uid = _clean_uid(user_id)
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)

    side = str(getattr(signal, "side", "") or "").upper()
    if side not in ("YES", "NO"):
        return False, "❌ Invalid pick side (must be YES or NO).", None

    pos_id = f"{signal.market_id}_{side}"
    opposite_id = f"{signal.market_id}_{'NO' if side == 'YES' else 'YES'}"
    if pos_id in ustate.positions:
        existing = ustate.positions[pos_id]
        return False, (
            f"⚠️ You already have an active <b>{existing.side}</b> prediction on:\n"
            f"<i>{html.escape(existing.question)}</i>\n\n"
            f"Use <code>/pstatus</code> to view or cash it out."
        ), existing
    if opposite_id in ustate.positions or any(
        p.market_id == signal.market_id for p in ustate.positions.values()
    ):
        return False, (
            "⚠️ You already hold the opposite side of this market. "
            "Holding YES and NO on the same market just locks up both stakes — "
            "cash out the existing bet first with <code>/pstatus</code>."
        ), None

    if len(ustate.positions) >= MAX_OPEN_POSITIONS:
        return False, (
            f"❌ <b>Position limit reached:</b> you already have <code>{len(ustate.positions)}</code> "
            f"open prediction bets (max {MAX_OPEN_POSITIONS}). Cash one out before opening another."
        ), None

    locked_stakes = sum(float(p.bet_size_usd) for p in ustate.positions.values())
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    realized_today = sum(t.pnl_usd for t in ustate.closed_trades if _get_poly_trade_date(t) == today_str)
    equity = ustate.virtual_balance + locked_stakes
    if equity > 0 and realized_today <= -DAILY_LOSS_HALT_PCT * equity:
        return False, (
            f"🛑 <b>Daily loss limit hit:</b> today's realized prediction PnL is "
            f"<code>{_fmt_poly_signed_usd(realized_today)}</code> (limit −{DAILY_LOSS_HALT_PCT * 100:.0f}% of equity). "
            f"No new bets until tomorrow (UTC). Open bets can still be cashed out."
        ), None

    signal_entry = _safe_float(getattr(signal, "entry_price", 0.0), 0.0)
    signal_ask = _safe_float(getattr(signal, "ask_price", 0.0), 0.0)
    reference_entry = signal_ask if 0 < signal_ask < 1 else signal_entry
    if not (0.0 < reference_entry < 1.0):
        return False, "❌ Invalid contract entry odds (must be between 0¢ and 100¢).", None

    # Re-quote: entry is the current ask for the held side.
    quote = _quote_for(signal.market_id)
    entry_price = reference_entry
    if quote is not None:
        bid, ask = _side_bid_ask(quote, side)
        spread = _safe_float(quote.get("spread"), -1.0)
        if spread < 0 and bid is not None and ask is not None:
            spread = ask - bid
        if ask is None or ask <= 0 or ask >= 1:
            return False, "❌ Live odds unavailable for this market right now — bet not opened. Try scanning again.", None
        if spread > MAX_ENTRY_SPREAD:
            return False, (
                f"❌ <b>Spread too wide:</b> buy/sell prices are <code>{spread * 100:.1f}¢</code> apart "
                f"(max {MAX_ENTRY_SPREAD * 100:.0f}¢). The gap would eat the edge — bet not opened."
            ), None
        if abs(ask - reference_entry) > MAX_ENTRY_MOVE:
            return False, (
                f"⚠️ <b>Price moved:</b> this pick was <code>{reference_entry * 100:.1f}¢</code> on the card "
                f"but is <code>{ask * 100:.1f}¢</code> now (moved more than {MAX_ENTRY_MOVE * 100:.0f}¢). "
                f"Bet not opened at a stale price — scan again for fresh picks."
            ), None
        entry_price = ask
    elif not os.getenv("PYTEST_CURRENT_TEST"):
        return False, "❌ Live odds unavailable for this market right now — bet not opened at a stale card price. Try scanning again.", None
    # else: tests without a mocked quote helper fall back to signal ask/entry.

    entry_price = round(float(entry_price), 4)
    tp1 = _safe_float(getattr(signal, "tp1", 0.0), 0.0)
    sl = _safe_float(getattr(signal, "sl", 0.0), 0.0)
    if not (0.0 < sl < entry_price < tp1 < 1.0):
        return False, (
            f"❌ <b>Invalid trade levels:</b> entry <code>{entry_price * 100:.1f}¢</code>, "
            f"SL <code>{sl * 100:.1f}¢</code>, TP1 <code>{tp1 * 100:.1f}¢</code>. "
            f"A bet needs 0 &lt; SL &lt; entry &lt; TP1 &lt; 100¢ — price may have already moved past a level."
        ), None

    bet_budget = float(ustate.bet_size_usd)
    contracts = int(math.floor(bet_budget / entry_price)) if entry_price > 0 else 0
    if contracts < 1:
        return False, (
            f"❌ Bet size <code>${bet_budget:,.2f}</code> cannot buy even 1 whole contract "
            f"at <code>{entry_price * 100:.1f}¢</code>. Increase it with <code>/polybet &lt;amount&gt;</code>."
        ), None
    stake = round(contracts * entry_price, 2)
    entry_fee = kalshi_fee_estimate(contracts, entry_price)

    available_bal = ustate.virtual_balance - locked_stakes
    if available_bal < stake - 1e-9:
        return False, (
            f"❌ <b>Insufficient Available Prediction Balance!</b>\n\n"
            f"• <b>Free Balance:</b> <code>${max(0.0, available_bal):,.2f}</code> (<code>${locked_stakes:,.2f}</code> staked in open bets)\n"
            f"• <b>Required Stake:</b> <code>${stake:,.2f}</code> ({contracts} contracts)\n\n"
            f"Lower your bet size with <code>/polybet &lt;amount&gt;</code> or reset your wallet with <code>/pwallet reset 100</code>."
        ), None

    now = datetime.now(timezone.utc)
    tp1_profit = contracts * (tp1 - entry_price) - entry_fee - kalshi_fee_estimate(contracts, tp1)
    sl_loss = contracts * (entry_price - sl) + entry_fee + kalshi_fee_estimate(contracts, sl)

    pos = PolyPosition(
        pos_id=pos_id,
        market_id=signal.market_id,
        question=signal.question,
        category=signal.category,
        side=side,
        confidence=signal.confidence,
        entry_price=entry_price,
        tp1=tp1,
        tp2=_safe_float(getattr(signal, "tp2", tp1), tp1),
        sl=sl,
        bet_size_usd=stake,
        shares=float(contracts),
        entry_time=now.strftime("%Y-%m-%d %H:%M UTC"),
        entry_ts=now.timestamp(),
        user_id=uid,
        close_ts=float(getattr(signal, "close_ts", 0.0) or 0.0),
        entry_fee_usd=entry_fee,
    )

    ustate.positions[pos_id] = pos
    if not _save_poly_store(store):
        ustate.positions.pop(pos_id, None)
        return False, _SAVE_FAILED_MSG, None

    side_emoji = "🟢" if side == "YES" else "🔴"
    gf_search = str(getattr(signal, "event_title", "") or signal.question).strip()
    gf_opt = str(getattr(signal, "option_label", "") or getattr(signal, "group_item", "") or "").strip()
    opt_line = f"• <b>Goat Funded Option:</b> <code>{html.escape(gf_opt)}</code>\n" if (gf_opt and gf_opt.lower() != gf_search.lower()) else ""
    tp_roi = (tp1_profit / stake * 100.0) if stake > 0 else 0.0
    sl_roi = (-sl_loss / stake * 100.0) if stake > 0 else 0.0
    msg = (
        f"🎯 <b>KALSHI PAPER BET OPENED!</b>\n\n"
        f"📌 <b>{html.escape(gf_search)}</b>\n"
        f"{opt_line}"
        f"• <b>Ticker:</b> <code>{html.escape(signal.market_id)}</code>\n"
        f"• <b>Pick:</b> {side_emoji} <b>BUY {side}</b> (Setup score <code>{signal.confidence}/100</code>)\n"
        f"• <b>Bet Amount:</b> <code>${stake:,.2f}</code> (<code>{contracts} contracts</code>, whole contracts only)\n"
        f"• <b>Entry Odds (ask):</b> <code>{entry_price * 100:.1f}¢</code> (<code>${entry_price:.3f}</code>)\n"
        f"• <b>TP 1 (Auto Cash-Out):</b> <code>{tp1 * 100:.1f}¢</code> (<code>{_fmt_poly_signed_usd(tp1_profit)}</code> / <b>{tp_roi:+.1f}%</b> after est. fees)\n"
        f"• <b>Stop Loss:</b> <code>{sl * 100:.1f}¢</code> (<code>{_fmt_poly_signed_usd(-sl_loss)}</code> / <b>{sl_roi:.1f}%</b> after est. fees)\n\n"
        f"🤖 <i>Watcher cashes out at the live bid (what a buyer would actually pay you), "
        f"not the midpoint. Paper estimate after fees.</i>"
    )
    return True, msg, pos


@_locked((False, _SAVE_FAILED_MSG, None))
def close_poly_trade(
    target: str,
    exit_price: float | None = None,
    reason: str = "MANUAL_CLOSE",
    user_id: int | str | None = None,
) -> tuple[bool, str, PolyClosedTrade | None]:
    """Cash out a Kalshi paper bet at the BID for the held side.

    PnL is net of estimated Kalshi fees on entry and exit.  Callers (the
    watcher) pass the observed bid explicitly, so a gap through the SL exits
    at that bid, never at the exact SL level.
    """
    uid = _clean_uid(user_id)
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)

    if not ustate.positions:
        return False, "ℹ️ You have no open Kalshi prediction bets to close.", None

    clean_t = str(target).strip().lstrip("#")
    found_key = None
    if clean_t in ustate.positions:
        found_key = clean_t
    elif clean_t.isdigit():
        pos_keys = list(ustate.positions.keys())
        idx = int(clean_t) - 1
        if 0 <= idx < len(pos_keys):
            found_key = pos_keys[idx]
        else:
            return False, f"❌ Open prediction bet <code>#{html.escape(clean_t)}</code> not found. Use <code>/pstatus</code> to check your active bet numbers.", None
    else:
        for k, p in ustate.positions.items():
            if p.market_id == clean_t or clean_t.lower() in p.question.lower():
                found_key = k
                break

    if not found_key:
        return False, f"❌ Could not find open prediction matching '<code>{html.escape(clean_t)}</code>'. Use <code>/pstatus</code> to check your active bet numbers.", None

    peek_pos = ustate.positions[found_key]
    if exit_price is None or not math.isfinite(exit_price) or exit_price < 0:
        live_p, is_res, win_side = get_live_share_price(peek_pos.market_id, peek_pos.side)
        if is_res and win_side is not None:
            exit_price = 1.00 if win_side == peek_pos.side else 0.00
        else:
            bid, _ask = _side_bid_ask(_quote_for(peek_pos.market_id), peek_pos.side)
            if bid is not None:
                exit_price = bid
            elif live_p is not None and live_p >= 0:
                exit_price = live_p
            elif os.getenv("PYTEST_CURRENT_TEST") and not hasattr(get_live_share_price, "mock_calls"):
                exit_price = peek_pos.entry_price
            else:
                return False, "❌ Live market odds temporarily unavailable; position kept open.", None

    snapshot = copy.deepcopy(ustate)
    pos = ustate.positions.pop(found_key)
    exit_price = round(min(1.0, max(0.0, float(exit_price))), 4)
    contracts = float(pos.shares)
    entry_fee = float(getattr(pos, "entry_fee_usd", 0.0) or 0.0) or kalshi_fee_estimate(contracts, pos.entry_price)
    exit_fee = kalshi_fee_estimate(contracts, exit_price)
    fees_usd = round(entry_fee + exit_fee, 2)
    pnl_usd = round(contracts * (exit_price - pos.entry_price) - fees_usd, 2)
    pnl_pct = round((pnl_usd / pos.bet_size_usd) * 100.0, 2) if pos.bet_size_usd > 0 else 0.0

    ustate.virtual_balance = max(0.0, round(ustate.virtual_balance + pnl_usd, 2))
    now = datetime.now(timezone.utc)

    closed = PolyClosedTrade(
        pos_id=pos.pos_id,
        market_id=pos.market_id,
        question=pos.question,
        side=pos.side,
        entry_price=pos.entry_price,
        exit_price=exit_price,
        bet_size_usd=pos.bet_size_usd,
        shares=pos.shares,
        pnl_usd=pnl_usd,
        pnl_pct=pnl_pct,
        exit_reason=reason,
        entry_time=pos.entry_time,
        exit_time=now.strftime("%Y-%m-%d %H:%M UTC"),
        exit_date=now.strftime("%Y-%m-%d"),
        confidence=getattr(pos, "confidence", None),
        fees_usd=fees_usd,
    )
    ustate.closed_trades.append(closed)
    if not _save_poly_store(store):
        store.users[uid] = snapshot
        return False, _SAVE_FAILED_MSG, None

    header_map = {
        "TP1_HIT": "✅ <b>KALSHI TP1 HIT — PROFIT LOCKED!</b> 💰",
        "SL_HIT": "🛑 <b>KALSHI STOP LOSS HIT — RISK CAPPED</b>",
        "RESOLVED_WIN": "🏆 <b>KALSHI EVENT RESOLVED — FULL $1.00 WIN!</b> 🎉",
        "RESOLVED_LOSS": "❌ <b>KALSHI EVENT RESOLVED — LOSS</b>",
        "PRE_CLOSE_EXIT": "🛡️ <b>KALSHI PRE-RELEASE EXIT — GAP RISK AVOIDED</b>",
        "MANUAL_CLOSE": "💼 <b>KALSHI PREDICTION CASHED OUT</b>",
    }
    header = header_map.get(reason, "💼 <b>KALSHI PREDICTION CLOSED</b>")
    sign = "+" if pnl_usd >= 0 else ""
    emoji_pnl = "🟢" if pnl_usd >= 0 else "🔴"
    pos_conf = getattr(pos, "confidence", None)
    conf_line = f"• <b>Setup score:</b> <code>{pos_conf}/100</code>\n" if pos_conf is not None else ""
    msg = (
        f"{header}\n\n"
        f"📌 <b>{html.escape(pos.question)}</b>\n"
        f"{conf_line}"
        f"• <b>Position:</b> BUY {pos.side} (<code>${pos.bet_size_usd:,.2f}</code> bet, <code>{contracts:g} contracts</code>)\n"
        f"• <b>Entry Odds (ask):</b> <code>{pos.entry_price * 100:.1f}¢</code> → <b>Exit Odds (bid):</b> <code>{exit_price * 100:.1f}¢</code>\n"
        f"• <b>Realized PnL:</b> {emoji_pnl} <b>{sign}${pnl_usd:,.2f} ({sign}{pnl_pct:.1f}%)</b> — paper estimate after fees (est. fees <code>${fees_usd:,.2f}</code>)\n"
        f"• <b>New Prediction Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>"
    )
    return True, msg, closed


def build_poly_flex_keyboard(pos_id: str) -> dict:
    """Inline buttons attached after a Kalshi prediction settles/closes (manual Flex PnL card trigger)."""
    short_ref = str(pos_id or "").strip()[-48:] or "-1"
    return {
        "inline_keyboard": [
            [
                {"text": "🔥 Flex PnL", "callback_data": f"flex_p:{short_ref}"},
                {"text": "🖼️ Customize Card", "callback_data": "/pnlcard"},
            ],
            [
                {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                {"text": "🔮 Scan More (/poly)", "callback_data": "/poly"},
            ],
        ]
    }


@_locked((0, _SAVE_FAILED_MSG))
def close_all_poly_trades(user_id: int | str | None = None) -> tuple[int, str]:
    uid = _clean_uid(user_id)
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)
    if not ustate.positions:
        return 0, "ℹ️ You have no open Kalshi prediction bets to close."

    keys = list(ustate.positions.keys())
    total_pnl = 0.0
    count = 0
    for k in keys:
        ok, _, closed = close_poly_trade(k, reason="MANUAL_CLOSE", user_id=uid)
        if ok and closed:
            total_pnl += closed.pnl_usd
            count += 1

    store = _load_poly_store()
    new_bal = store.get_user_state(uid).virtual_balance
    sign = "+" if total_pnl >= 0 else ""
    return count, (
        f"✅ <b>Cashed Out All {count} Kalshi Predictions!</b>\n\n"
        f"• <b>Net Realized PnL:</b> <code>{sign}${total_pnl:,.2f}</code>\n"
        f"• <b>Prediction Wallet Balance:</b> <code>${new_bal:,.2f}</code>"
    )


@_locked(lambda: [], ttl_seconds=120, wait_seconds=0)
def check_open_poly_trades(user_id: int | str | None = None) -> list[str]:
    """
    24/7 watcher for Kalshi paper predictions.  Exits are priced at the BID
    for the held side: TP when bid >= TP1 (exit at bid, capped 99c), SL when
    bid <= SL (exit at the observed bid, so gaps lose what they really lose),
    macro pre-close at bid, settlement at $1/$0.
    """
    store = _load_poly_store(force=True)
    alerts_sent: list[str] = []
    target_uids = [_clean_uid(user_id)] if user_id is not None else list(store.users.keys())

    for uid in target_uids:
        ustate = store.users.get(uid)
        if not ustate or not ustate.positions:
            continue
        for pos_id, pos in list(ustate.positions.items()):
            curr_price, is_resolved, winning_side = get_live_share_price(pos.market_id, pos.side)
            bid, _ask = _side_bid_ask(_quote_for(pos.market_id), pos.side)
            # Prefer the real bid; fall back to the legacy live price (mid)
            # only when no quote helper/quote is available.
            exit_basis = bid if bid is not None else curr_price

            trigger_reason = None
            exit_p = exit_basis
            if is_resolved and winning_side is not None:
                trigger_reason = "RESOLVED_WIN" if winning_side == pos.side else "RESOLVED_LOSS"
                exit_p = 1.00 if winning_side == pos.side else 0.00
            elif exit_basis is None:
                continue
            elif exit_basis >= pos.tp1:
                trigger_reason, exit_p = "TP1_HIT", min(float(exit_basis), 0.99)
            elif exit_basis <= pos.sl:
                trigger_reason, exit_p = "SL_HIT", float(exit_basis)  # gap: observed bid, not exact SL
            elif (
                getattr(pos, "category", "") == "Economics & Macro"
                and getattr(pos, "close_ts", 0.0) > 0
                and 0 < (pos.close_ts - time.time()) <= 7200
            ):
                trigger_reason, exit_p = "PRE_CLOSE_EXIT", float(exit_basis)

            if trigger_reason:
                ok, alert_msg, closed_obj = close_poly_trade(
                    pos_id, exit_price=exit_p, reason=trigger_reason, user_id=uid,
                )
                if ok:
                    alerts_sent.append(alert_msg)
                    try:
                        c_pid = closed_obj.pos_id if closed_obj is not None else pos_id
                        send_telegram_message(
                            alert_msg, chat_id=uid,
                            reply_markup=build_poly_flex_keyboard(c_pid),
                        )
                    except Exception as exc:
                        print(f"[PolyPaperEngine] Failed to send alert to {uid}: {exc}")
    return alerts_sent


def get_poly_status_report(user_id: int | str | None = None) -> tuple[str, dict | None]:
    """
    Formats /pstatus showing all open Polymarket predictions, live share prices,
    live dollar PnL, and 1-tap Cash Out buttons.
    """
    uid = _clean_uid(user_id)
    try:
        check_open_poly_trades(user_id=uid)
    except Exception as exc:
        print(f"[PolyPaperEngine] Auto-check error in /pstatus: {exc}")

    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)

    if not ustate.positions:
        msg = (
            f"🔮 <b>Kalshi Active Predictions (/pstatus)</b>\n"
            f"• <b>Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>\n"
            f"• <b>Bet Size Per Pick:</b> <code>${ustate.bet_size_usd:,.2f}</code>\n\n"
            f"<i>You currently have no open predictions.</i>\n"
            f"Send <code>/kalshi</code> (or <code>/poly</code>) to scan the Top 10 picks by setup score!"
        )
        kb = {
            "inline_keyboard": [
                [{"text": "🔮 Scan Top 10 Kalshi (/poly)", "callback_data": "/poly"}],
                [
                    {"text": "📈 Daily Summary (/psummary)", "callback_data": "/psummary"},
                    {"text": "🗓️ 7-Day PnL (/pweekly)", "callback_data": "/pweekly"},
                ],
                [
                    {"text": "💼 Wallet (/pwallet)", "callback_data": "/pwallet"},
                    {"text": "📱 Main Menu (/menu)", "callback_data": "/menu"},
                ],
            ]
        }
        return msg, kb

    lines = [
        "🔮 <b>Active Kalshi Predictions (Watched 24/7)</b>",
        f"💼 <b>Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code> | 🎯 <b>Bet Size:</b> <code>${ustate.bet_size_usd:,.2f}</code>",
        "",
    ]

    buttons = []
    total_floating_pnl = 0.0

    rendered_idx = 0
    for pos_id, pos in list(ustate.positions.items()):
        live_p, is_resolved, winning_side = get_live_share_price(pos.market_id, pos.side)
        bid, _ask = _side_bid_ask(_quote_for(pos.market_id), pos.side)
        if bid is not None:
            live_p = bid  # value the position at what a buyer would pay
        has_live_quote = live_p is not None and live_p >= 0
        curr_p = live_p if has_live_quote else pos.entry_price

        # Second-pass safety check: never show an open trade past settlement, TP1, or SL without closing it!
        if is_resolved and winning_side is not None:
            res_reason = "RESOLVED_WIN" if winning_side == pos.side else "RESOLVED_LOSS"
            res_exit = 1.00 if winning_side == pos.side else 0.00
            ok, alert_msg, _ = close_poly_trade(pos_id, exit_price=res_exit, reason=res_reason, user_id=uid)
            if ok:
                try:
                    send_telegram_message(alert_msg, chat_id=uid)
                except Exception:
                    pass
                continue
        elif has_live_quote and curr_p >= pos.tp1:
            ok, alert_msg, _ = close_poly_trade(pos_id, exit_price=min(curr_p, 0.99), reason="TP1_HIT", user_id=uid)
            if ok:
                try:
                    send_telegram_message(alert_msg, chat_id=uid)
                except Exception:
                    pass
                continue
        elif has_live_quote and curr_p <= pos.sl:
            ok, alert_msg, _ = close_poly_trade(pos_id, exit_price=curr_p, reason="SL_HIT", user_id=uid)
            if ok:
                try:
                    send_telegram_message(alert_msg, chat_id=uid)
                except Exception:
                    pass
                continue
        elif (
            has_live_quote
            and getattr(pos, "category", "") == "Economics & Macro"
            and getattr(pos, "close_ts", 0.0) > 0
            and 0 < (pos.close_ts - time.time()) <= 7200
        ):
            ok, alert_msg, _ = close_poly_trade(pos_id, exit_price=curr_p, reason="PRE_CLOSE_EXIT", user_id=uid)
            if ok:
                try:
                    send_telegram_message(alert_msg, chat_id=uid)
                except Exception:
                    pass
                continue

        rendered_idx += 1
        est_fees = (float(getattr(pos, "entry_fee_usd", 0.0) or 0.0)
                    or kalshi_fee_estimate(pos.shares, pos.entry_price)) + kalshi_fee_estimate(pos.shares, curr_p)
        pnl_usd = pos.shares * (curr_p - pos.entry_price) - est_fees
        pnl_pct = (pnl_usd / pos.bet_size_usd) * 100.0 if pos.bet_size_usd > 0 else 0.0
        total_floating_pnl += pnl_usd

        sign = "+" if pnl_usd >= 0 else ""
        pnl_icon = "🟢" if pnl_usd >= 0 else "🔴"
        live_tag = f"{curr_p * 100:.1f}¢" if has_live_quote else f"{curr_p * 100:.1f}¢ (cached)"

        lines.append(
            f"<b>#{rendered_idx}. {html.escape(pos.question)}</b>\n"
            f"• Pick: <b>BUY {pos.side}</b> (Setup score <code>{pos.confidence}/100</code>) | Bet: <code>${pos.bet_size_usd:,.2f}</code> (<code>{pos.shares:g} contracts</code>)\n"
            f"• Entry: <code>{pos.entry_price * 100:.1f}¢</code> → <b>Live: <code>{live_tag}</code></b>\n"
            f"• Live PnL: {pnl_icon} <b>{sign}${pnl_usd:,.2f} ({sign}{pnl_pct:.1f}%)</b>\n"
            f"• Targets: TP1 <code>{pos.tp1 * 100:.1f}¢</code> | SL <code>{pos.sl * 100:.1f}¢</code>"
        )
        lines.append("")
        cb_close = f"poly_close:{pos_id}"
        if len(cb_close.encode("utf-8")) > 64:
            cb_close = f"poly_close:{rendered_idx}"
        buttons.append([
            {"text": f"💰 Cash Out #{rendered_idx}: {pos.side} ({sign}${pnl_usd:.2f})", "callback_data": cb_close}
        ])

    net_sign = "+" if total_floating_pnl >= 0 else ""
    lines.append(f"📊 <b>Total Floating PnL:</b> <code>{net_sign}${total_floating_pnl:,.2f}</code>")

    buttons.append([
        {"text": "🔄 Refresh Live Odds", "callback_data": "/pstatus"},
        {"text": "❌ Cash Out All", "callback_data": "/pclose all"},
    ])
    buttons.append([
        {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
        {"text": "📱 Main Menu", "callback_data": "/menu"},
    ])

    return "\n".join(lines).strip(), {"inline_keyboard": buttons}


def get_poly_wallet_report(user_id: int | str | None = None) -> tuple[str, dict]:
    """
    Formats /pwallet showing the user's Polymarket paper balance, bet size,
    win rate, total profit/loss, and recent closed bets.
    """
    uid = _clean_uid(user_id)
    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)

    closed = ustate.closed_trades
    wins = [t for t in closed if _is_win(t.pnl_usd)]
    losses = [t for t in closed if _is_loss(t.pnl_usd)]
    total_trades = len(closed)
    decided = len(wins) + len(losses)
    win_rate = (len(wins) / decided * 100.0) if decided > 0 else 0.0
    realized_pnl = sum(t.pnl_usd for t in closed)
    net_growth_pct = ((ustate.virtual_balance - ustate.initial_balance) / ustate.initial_balance * 100.0) if ustate.initial_balance > 0 else 0.0

    sign = "+" if realized_pnl >= 0 else ""
    growth_sign = "+" if net_growth_pct >= 0 else ""

    lines = [
        "💼 <b>Kalshi Prediction Wallet (/pwallet)</b>",
        "",
        f"• <b>Current Balance:</b> <code>${ustate.virtual_balance:,.2f}</code> (<b>{growth_sign}{net_growth_pct:.1f}%</b>)",
        f"• <b>Starting Balance:</b> <code>${ustate.initial_balance:,.2f}</code>",
        f"• <b>Bet Amount Per Pick:</b> <code>${ustate.bet_size_usd:,.2f}</code>",
        f"• <b>Active Open Bets:</b> <code>{len(ustate.positions)}</code>",
        "",
        "📈 <b>Prediction Performance:</b>",
        f"• <b>Total Realized PnL:</b> <code>{sign}${realized_pnl:,.2f}</code>",
        f"• <b>Win / Loss Record:</b> <code>{len(wins)}W - {len(losses)}L</code> (<b>{win_rate:.1f}% Win Rate</b>)",
        "",
    ]

    if closed:
        lines.append("📜 <b>Recent Closed Predictions:</b>")
        for t in reversed(closed[-5:]):
            t_sign = "+" if t.pnl_usd >= 0 else ""
            icon = "✅" if _is_win(t.pnl_usd) else ("🛑" if _is_loss(t.pnl_usd) else "⚪")
            short_q = t.question[:38] + "..." if len(t.question) > 38 else t.question
            lines.append(
                f"• {icon} <b>{html.escape(short_q)}</b> ({t.side})\n"
                f"  <code>{t.entry_price * 100:.0f}¢ → {t.exit_price * 100:.0f}¢</code> | <b>{t_sign}${t.pnl_usd:.2f}</b> ({t.exit_reason})"
            )
        lines.append("")

    lines.append("<i>Change bet size anytime with <code>/polybet &lt;amount&gt;</code> or reset with <code>/pwallet reset 100</code>.</i>")

    kb = {
        "inline_keyboard": [
            [
                {"text": "💵 Bet $5", "callback_data": "/polybet 5"},
                {"text": "💵 Bet $10", "callback_data": "/polybet 10"},
                {"text": "💵 Bet $25", "callback_data": "/polybet 25"},
                {"text": "💵 Bet $50", "callback_data": "/polybet 50"},
            ],
            [
                {"text": "🔮 Scan Predictions (/poly)", "callback_data": "/poly"},
                {"text": "📊 Open Bets (/pstatus)", "callback_data": "/pstatus"},
            ],
            [
                {"text": "📈 24h (/psummary)", "callback_data": "/psummary"},
                {"text": "🗓️ 7-Day (/pweekly)", "callback_data": "/pweekly"},
                {"text": "📆 Monthly (/pmonthly)", "callback_data": "/pmonthly"},
            ],
            [
                {"text": "🔄 Reset Wallet ($100)", "callback_data": "/pwallet reset 100"},
            ],
            [
                {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
                {"text": "📱 Main Menu (/menu)", "callback_data": "/menu"},
            ],
        ]
    }
    return "\n".join(lines).strip(), kb


def _resolve_poly_period_dates(
    days: int = 1,
    target_date: str | None = None,
) -> tuple[list[date], str, str, str | None]:
    """
    Resolve inclusive UTC calendar dates [start .. end] for 1-day, 7-day, 30-day rolling,
    or calendar-month ('YYYY-MM' / 'mtd') Poly reports.
    """
    today_dt = datetime.now(timezone.utc).date()
    t_clean = str(target_date or "").strip().lower()
    if t_clean in ("mtd", "thismonth", "this_month"):
        start_dt = today_dt.replace(day=1)
        span_days = (today_dt - start_dt).days + 1
        dates = [start_dt + timedelta(days=i) for i in range(span_days)]
        return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), today_dt.strftime("%B %Y (MTD)")

    if len(t_clean) == 7 and t_clean[:4].isdigit() and t_clean[4] == "-" and t_clean[5:7].isdigit():
        yr, mo = int(t_clean[:4]), int(t_clean[5:7])
        if 1 <= mo <= 12:
            start_dt = date(yr, mo, 1)
            last_day = calendar.monthrange(yr, mo)[1]
            end_dt = min(today_dt, date(yr, mo, last_day)) if (yr, mo) == (today_dt.year, today_dt.month) else date(yr, mo, last_day)
            if end_dt < start_dt:
                end_dt = start_dt
            span_days = (end_dt - start_dt).days + 1
            dates = [start_dt + timedelta(days=i) for i in range(span_days)]
            suffix = " (MTD)" if (yr, mo) == (today_dt.year, today_dt.month) else ""
            return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), f"{start_dt.strftime('%B %Y')}{suffix}"

    span = max(1, int(days))
    end_dt = today_dt
    if target_date:
        try:
            end_dt = date.fromisoformat(str(target_date).strip())
        except ValueError:
            pass
    dates = [end_dt - timedelta(days=offset) for offset in range(span - 1, -1, -1)]
    return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), None


def _get_poly_trade_date(trade: PolyClosedTrade) -> str:
    """Return the effective YYYY-MM-DD UTC settlement date for a closed prediction bet."""
    if trade.exit_date:
        return str(trade.exit_date).strip()[:10]
    if trade.exit_time:
        return str(trade.exit_time).strip()[:10]
    if trade.entry_time:
        return str(trade.entry_time).strip()[:10]
    return ""


def _build_poly_summary_keyboard(period_mode: str = "daily") -> dict:
    """Build inline action keyboard for daily (/psummary), weekly (/pweekly), or monthly (/pmonthly) prediction reports."""
    if period_mode == "daily":
        top_row = [
            {"text": "🔄 Refresh 24h", "callback_data": "/psummary"},
            {"text": "🗓️ 7-Day (/pweekly)", "callback_data": "/pweekly"},
            {"text": "📆 Monthly (/pmonthly)", "callback_data": "/pmonthly"},
        ]
    elif period_mode == "monthly":
        top_row = [
            {"text": "🔄 Refresh Monthly", "callback_data": "/pmonthly"},
            {"text": "🔮 24h (/psummary)", "callback_data": "/psummary"},
            {"text": "🗓️ 7-Day (/pweekly)", "callback_data": "/pweekly"},
        ]
    else:
        top_row = [
            {"text": "🔄 Refresh 7-Day", "callback_data": "/pweekly"},
            {"text": "🔮 24h (/psummary)", "callback_data": "/psummary"},
            {"text": "📆 Monthly (/pmonthly)", "callback_data": "/pmonthly"},
        ]
    return {
        "inline_keyboard": [
            top_row,
            [
                {"text": "📊 Active Bets (/pstatus)", "callback_data": "/pstatus"},
                {"text": "🔮 Scan Top 10 (/poly)", "callback_data": "/poly"},
            ],
            [
                {"text": "💼 Prediction Wallet (/pwallet)", "callback_data": "/pwallet"},
                {"text": "🔮 Prediction Menu", "callback_data": "menu_poly"},
            ],
            [{"text": "📱 Main Menu (/menu)", "callback_data": "/menu"}],
        ]
    }


def _fmt_poly_signed_usd(value: float) -> str:
    """Format signed USD amounts cleanly as +$12.34 or -$12.34."""
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _format_poly_side_split(period_trades: list[PolyClosedTrade]) -> str:
    """Summarize YES vs NO prediction performance separately from crypto long/short."""
    parts = []
    for side in ("YES", "NO"):
        side_trades = [t for t in period_trades if str(t.side).upper() == side]
        if not side_trades:
            continue
        pnl = sum(t.pnl_usd for t in side_trades)
        wins = sum(1 for t in side_trades if _is_win(t.pnl_usd))
        losses = sum(1 for t in side_trades if _is_loss(t.pnl_usd))
        icon = "🟢" if pnl >= 0 else "🔴"
        parts.append(f"<code>{side}</code> {icon} <b>{_fmt_poly_signed_usd(pnl)}</b> (<code>{wins}W-{losses}L</code>)")
    return f"⚖️ <b>YES vs NO Split:</b> {' | '.join(parts)}" if parts else ""


def _format_poly_exit_breakdown(period_trades: list[PolyClosedTrade]) -> str:
    """Summarize how prediction bets exited (Early TP1, $1 Resolution, Pre-Close, Manual Cash-Out, Stop-Loss)."""
    tp1_hits = sum(1 for t in period_trades if t.exit_reason == "TP1_HIT")
    res_wins = sum(1 for t in period_trades if t.exit_reason == "RESOLVED_WIN")
    pre_closes = sum(1 for t in period_trades if t.exit_reason == "PRE_CLOSE_EXIT")
    manual_closes = sum(1 for t in period_trades if t.exit_reason == "MANUAL_CLOSE")
    sl_hits = sum(1 for t in period_trades if t.exit_reason == "SL_HIT")
    res_losses = sum(1 for t in period_trades if t.exit_reason == "RESOLVED_LOSS")
    parts = [f"<code>{tp1_hits}</code> Early TP1", f"<code>{res_wins}</code> Full Resolution"]
    if pre_closes:
        parts.append(f"<code>{pre_closes}</code> Pre-Close")
    if manual_closes:
        parts.append(f"<code>{manual_closes}</code> Manual")
    parts.append(f"<code>{sl_hits}</code> SL")
    if res_losses:
        parts.append(f"<code>{res_losses}</code> Resolved Loss")
    return f"📌 <b>How Bets Settled:</b> {' | '.join(parts)}"


def _compute_poly_trade_volumes(trade: PolyClosedTrade) -> tuple[float, float, float]:
    """Return (buy_stake_usd, two_way_tx_volume_usd, contracts_count) for a settled prediction."""
    buy_usd = max(0.0, float(getattr(trade, "bet_size_usd", 0.0) or 0.0))
    shares = max(0.0, float(getattr(trade, "shares", 0.0) or 0.0))
    exit_p = max(0.0, float(getattr(trade, "exit_price", 0.0) or 0.0))
    exit_usd = round(shares * exit_p, 2)
    return buy_usd, buy_usd + exit_usd, shares


def _format_poly_monthly_breakdown(
    period_trades: list[PolyClosedTrade],
    dates: list[date],
    today_utc_str: str,
) -> list[str]:
    """Render compact week-by-week PnL + Volume buckets and active prediction days for 30-day / monthly reports."""
    by_day: dict[str, list[PolyClosedTrade]] = {}
    for trade in period_trades:
        d_key = _get_poly_trade_date(trade)
        by_day.setdefault(d_key, []).append(trade)

    lines = ["📆 <b>Prediction Week-by-Week Volume &amp; PnL:</b>"]
    chunks: list[list[date]] = [dates[idx : idx + 7] for idx in range(0, len(dates), 7)]
    for w_idx, w_dates in enumerate(chunks, 1):
        w_keys = {d.strftime("%Y-%m-%d") for d in w_dates}
        w_trades = [t for d_k in w_keys for t in by_day.get(d_k, [])]
        lbl = f"{w_dates[0].strftime('%b %d')} – {w_dates[-1].strftime('%b %d')}"
        if not w_trades:
            lines.append(f"   • <code>W{w_idx} ({lbl})</code>: ⚪ <i>No settled bets</i> (Vol: <code>$0.00</code>)")
            continue
        w_pnl = sum(t.pnl_usd for t in w_trades)
        w_wins = sum(1 for t in w_trades if _is_win(t.pnl_usd))
        w_losses = sum(1 for t in w_trades if _is_loss(t.pnl_usd))
        w_tx_vol = sum(_compute_poly_trade_volumes(t)[1] for t in w_trades)
        w_contracts = sum(_compute_poly_trade_volumes(t)[2] for t in w_trades)
        w_icon = "🟢" if w_pnl >= 0 else "🔴"
        lines.append(
            f"   • <code>W{w_idx} ({lbl})</code>: {w_icon} <b>{_fmt_poly_signed_usd(w_pnl)}</b> "
            f"(<code>{w_wins}W-{w_losses}L</code>) | Vol: <code>${w_tx_vol:,.2f}</code> (<code>{w_contracts:,.1f}</code> cts)"
        )
    lines.append("")

    active_days = [d for d in reversed(dates) if by_day.get(d.strftime("%Y-%m-%d"))]
    if active_days:
        lines.append(f"📅 <b>Active Prediction Days ({len(active_days)}):</b>")
        for d_obj in active_days[:12]:
            d_key = d_obj.strftime("%Y-%m-%d")
            d_label = d_obj.strftime("%b %d (%a)") + (" · Today" if d_key == today_utc_str else "")
            d_trades = by_day[d_key]
            d_pnl = sum(t.pnl_usd for t in d_trades)
            d_wins = sum(1 for t in d_trades if _is_win(t.pnl_usd))
            d_losses = sum(1 for t in d_trades if _is_loss(t.pnl_usd))
            d_tx_vol = sum(_compute_poly_trade_volumes(t)[1] for t in d_trades)
            d_icon = "🟢" if d_pnl >= 0 else "🔴"
            lines.append(
                f"   • <code>{d_label}</code>: {d_icon} <b>{_fmt_poly_signed_usd(d_pnl)}</b> "
                f"(<code>{d_wins}W-{d_losses}L</code> | Vol: <code>${d_tx_vol:,.2f}</code>)"
            )
        lines.append("")
    return lines


def _format_poly_day_breakdown(
    period_trades: list[PolyClosedTrade],
    dates: list[date],
    today_utc_str: str,
) -> list[str]:
    """Render compact day-by-day realized PnL rows for multi-day prediction reports."""
    by_day: dict[str, list[PolyClosedTrade]] = {}
    for trade in period_trades:
        d_key = _get_poly_trade_date(trade)
        by_day.setdefault(d_key, []).append(trade)

    lines = [f"📆 <b>Prediction Day-by-Day PnL (Last {len(dates)} Days):</b>"]
    for d_obj in reversed(dates):
        d_key = d_obj.strftime("%Y-%m-%d")
        d_label = d_obj.strftime("%b %d (%a)")
        if d_key == today_utc_str:
            d_label += " · Today"
        d_trades = by_day.get(d_key, [])
        if not d_trades:
            lines.append(f"   • <code>{d_label}</code>: ⚪ <i>No closed predictions</i>")
            continue
        d_pnl = sum(t.pnl_usd for t in d_trades)
        d_wins = sum(1 for t in d_trades if _is_win(t.pnl_usd))
        d_losses = sum(1 for t in d_trades if _is_loss(t.pnl_usd))
        d_icon = "🟢" if d_pnl >= 0 else "🔴"
        lines.append(
            f"   • <code>{d_label}</code>: {d_icon} <b>{_fmt_poly_signed_usd(d_pnl)}</b> "
            f"(<code>{d_wins}W-{d_losses}L</code>)"
        )
    lines.append("")
    return lines


def _format_poly_closed_lines(
    trades: list[PolyClosedTrade],
    header_label: str,
    time_ref_date: str,
    max_items: int | None = None,
) -> list[str]:
    """Format settled Polymarket prediction bets for daily or weekly reports."""
    if not trades:
        return []
    display_trades = trades if max_items is None or len(trades) <= max_items else list(reversed(trades[-max_items:]))
    if max_items is not None and len(trades) > max_items:
        header = f"🎫 <b>{header_label} (Latest {max_items} of {len(trades)}):</b>"
    else:
        header = f"🎫 <b>{header_label} ({len(trades)}):</b>"

    lines = [header]
    for idx, t in enumerate(display_trades, 1):
        short_q = t.question[:42] + "..." if len(t.question) > 42 else t.question
        if time_ref_date and t.entry_time and t.entry_time.startswith(time_ref_date):
            t_taken = t.entry_time[len(time_ref_date):].strip()
        else:
            t_taken = t.entry_time or "N/A"
        t_conf = getattr(t, "confidence", None)
        conf_tag = f" | 🎯 Setup score: <code>{t_conf}/100</code>" if t_conf is not None else ""
        t_sign = "+" if t.pnl_usd >= 0 else ""
        if _is_win(t.pnl_usd):
            res_badge = f"✅ WIN ({t.exit_reason})"
            p_icon = "🟢"
        elif _is_loss(t.pnl_usd):
            res_badge = f"🛑 LOSS ({t.exit_reason})"
            p_icon = "🔴"
        else:
            res_badge = f"⚖️ BREAK-EVEN ({t.exit_reason})"
            p_icon = "⚪"
        lines.append(
            f"   <b>{idx}. {html.escape(short_q)}</b> (BET {t.side}) — <b>{res_badge}</b>\n"
            f"      ⏰ Taken: <code>{html.escape(t_taken)}</code>{conf_tag} | Stake: <code>${t.bet_size_usd:,.2f}</code> | <code>{t.entry_price * 100:.1f}¢ → {t.exit_price * 100:.1f}¢</code>\n"
            f"      💵 Payout PnL: {p_icon} <b>{_fmt_poly_signed_usd(t.pnl_usd)} ({t_sign}{t.pnl_pct:.1f}%)</b>"
        )
    lines.append("")
    return lines


def _format_poly_ongoing_lines(open_positions: list[PolyPosition], time_ref_date: str) -> list[str]:
    """Format currently open Polymarket positions with live share prices and floating PnL."""
    if not open_positions:
        return []
    lines = [f"⏳ <b>Live Open Prediction Bets ({len(open_positions)}):</b>"]
    total_floating_pnl = 0.0
    for idx, pos in enumerate(open_positions, 1):
        short_q = pos.question[:42] + "..." if len(pos.question) > 42 else pos.question
        if time_ref_date and pos.entry_time and pos.entry_time.startswith(time_ref_date):
            t_taken = pos.entry_time[len(time_ref_date):].strip()
        else:
            t_taken = pos.entry_time or "N/A"
        pos_conf = getattr(pos, "confidence", None)
        conf_tag = f" | 🎯 Setup score: <code>{pos_conf}/100</code>" if pos_conf is not None else ""
        live_p, _, _ = get_live_share_price(pos.market_id, pos.side)
        curr_p = live_p if (live_p is not None and live_p >= 0) else pos.entry_price
        fl_usd = pos.shares * (curr_p - pos.entry_price)
        fl_pct = ((curr_p - pos.entry_price) / pos.entry_price) * 100.0 if pos.entry_price > 0 else 0.0
        total_floating_pnl += fl_usd
        fl_sign = "+" if fl_usd >= 0 else ""
        fl_icon = "🟢" if fl_usd >= 0 else "🔴"
        lines.append(
            f"   <b>{idx}. {html.escape(short_q)}</b> (BET {pos.side}) — ⚡ <b>LIVE</b>\n"
            f"      ⏰ Taken: <code>{html.escape(t_taken)}</code>{conf_tag} | Stake: <code>${pos.bet_size_usd:,.2f}</code> | <code>{pos.entry_price * 100:.1f}¢ → {curr_p * 100:.1f}¢</code>\n"
            f"      📊 Live Odds PnL: {fl_icon} <b>{_fmt_poly_signed_usd(fl_usd)} ({fl_sign}{fl_pct:.1f}%)</b>"
        )
    tot_fl_icon = "🟢" if total_floating_pnl >= 0 else "🔴"
    lines.append(f"   📈 <b>Total Open Prediction PnL So Far:</b> {tot_fl_icon} <b>{_fmt_poly_signed_usd(total_floating_pnl)}</b>")
    lines.append("")
    return lines


def _format_poly_rankings(
    wins: list[PolyClosedTrade],
    losses: list[PolyClosedTrade],
    suffix_title: str,
    period_noun: str,
) -> list[str]:
    """Render top winning and worst losing Polymarket predictions for the period."""
    if not wins and not losses:
        return []
    sorted_wins = sorted(wins, key=lambda t: t.pnl_usd, reverse=True)
    sorted_losses = sorted(losses, key=lambda t: t.pnl_usd)

    lines = [f"🏆 <b>Top Winning Predictions {suffix_title}:</b>"]
    if sorted_wins:
        for t in sorted_wins[:4]:
            short_q = t.question[:40] + "..." if len(t.question) > 40 else t.question
            lines.append(
                f"   • <b>{html.escape(short_q)}</b> (BET {t.side})\n"
                f"     <code>{t.entry_price * 100:.1f}¢ → {t.exit_price * 100:.1f}¢</code> | 🟢 <b>+${t.pnl_usd:,.2f}</b> (+{t.pnl_pct:.1f}% | {t.exit_reason})"
            )
    else:
        lines.append(f"   • <i>None with positive PnL {period_noun}</i>")

    lines.append("")
    lines.append(f"📉 <b>Losing Predictions {suffix_title}:</b>")
    if sorted_losses:
        for t in sorted_losses[:3]:
            short_q = t.question[:40] + "..." if len(t.question) > 40 else t.question
            lines.append(
                f"   • <b>{html.escape(short_q)}</b> (BET {t.side})\n"
                f"     <code>{t.entry_price * 100:.1f}¢ → {t.exit_price * 100:.1f}¢</code> | 🔴 <b>-${abs(t.pnl_usd):,.2f}</b> ({t.pnl_pct:.1f}% | {t.exit_reason})"
            )
    else:
        lines.append(f"   • <i>None with negative PnL {period_noun} (100% Green!)</i>")

    lines.append("")
    return lines


def _build_poly_period_summary_report(
    days: int = 1,
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> tuple[str, dict]:
    """Build a 1-day or multi-day Polymarket prediction report distinct from crypto trading."""
    uid = _clean_uid(user_id)
    try:
        check_open_poly_trades(user_id=uid)
    except Exception as exc:
        print(f"[PolyPaperEngine] Auto-check error in summary ({days}d): {exc}")

    store = _load_poly_store(force=True)
    ustate = store.get_user_state(uid)

    dates, start_str, end_str, cal_month_label = _resolve_poly_period_dates(days=days, target_date=target_date)
    today_utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    is_daily = (len(dates) == 1) and (cal_month_label is None)
    is_monthly = (len(dates) >= 20) or (cal_month_label is not None)
    p_mode = "daily" if is_daily else ("monthly" if is_monthly else "weekly")
    kb = _build_poly_summary_keyboard(period_mode=p_mode)

    if is_daily:
        period_trades = [
            t for t in ustate.closed_trades
            if _get_poly_trade_date(t) == end_str
        ]
        lines = [
            "🔮 <b>KALSHI END-OF-DAY SUMMARY</b>",
            f"<i>Kalshi Prediction Trades Only (Separate from Crypto) · {html.escape(end_str)} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = "ℹ️ <i>No prediction bets were taken or settled on this day yet.</i>"
        pnl_label = "Daily Realized PnL:"
        count_label = "Prediction Bets Today:"
        closed_header = "Settled Predictions Today"
        time_ref_date = end_str
        max_closed = None
        suffix_title = "Today"
        period_noun = "today"
    elif is_monthly:
        date_set = {d.strftime("%Y-%m-%d") for d in dates}
        period_trades = [t for t in ustate.closed_trades if _get_poly_trade_date(t) in date_set]
        title_span = html.escape(cal_month_label.upper()) if cal_month_label else f"MONTHLY ({len(dates)}-DAY)"
        lines = [
            f"🔮 <b>KALSHI {title_span} SUMMARY — PREDICTION VOLUME &amp; PNL</b>",
            f"<i>Kalshi Prediction Markets Only (Separate from Crypto) · {html.escape(start_str)} → {html.escape(end_str)} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = f"ℹ️ <i>No prediction bets were taken or settled in this {len(dates)}-day monthly window yet.</i>"
        pnl_label = "Prediction Monthly Net PnL:"
        count_label = f"Prediction Bets ({len(dates)}d):"
        closed_header = f"Settled Predictions ({len(dates)}d)"
        time_ref_date = ""
        max_closed = 10
        suffix_title = f"({len(dates)}d)"
        period_noun = "this month"
    else:
        date_set = {d.strftime("%Y-%m-%d") for d in dates}
        period_trades = [t for t in ustate.closed_trades if _get_poly_trade_date(t) in date_set]
        lines = [
            f"🔮 <b>KALSHI {len(dates)}-DAY SUMMARY — PREDICTION TRADES</b>",
            f"<i>Kalshi Prediction Markets Only (Separate from Crypto) · {html.escape(start_str)} → {html.escape(end_str)} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = f"ℹ️ <i>No prediction bets were taken or settled in the past {len(dates)} days yet.</i>"
        pnl_label = f"Prediction {len(dates)}-Day Realized PnL:"
        count_label = f"Prediction Bets ({len(dates)}d):"
        closed_header = f"Settled Predictions ({len(dates)}d)"
        time_ref_date = ""
        max_closed = 12
        suffix_title = f"({len(dates)}d)"
        period_noun = f"in the last {len(dates)} days"

    open_positions = list(ustate.positions.values()) if (not is_daily or end_str == today_utc_str) else []

    if not period_trades and not open_positions:
        all_closed = ustate.closed_trades
        all_wins = [t for t in all_closed if _is_win(t.pnl_usd)]
        all_losses = [t for t in all_closed if _is_loss(t.pnl_usd)]
        all_decided = len(all_wins) + len(all_losses)
        all_wr = (len(all_wins) / all_decided * 100.0) if all_decided else 0.0
        all_pnl = sum(t.pnl_usd for t in all_closed)

        lines.append(empty_msg)
        lines.append("")
        lines.append(f"🏦 <b>Prediction Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>")
        lines.append(f"💵 <b>Bet Stake Per Pick:</b> <code>${ustate.bet_size_usd:,.2f}</code>")
        if is_monthly:
            lines.append("🔄 <b>Monthly Transaction Volume:</b> <code>$0.00</code> (<code>0</code> contracts)")
        lines.append("🔮 <b>Active Prediction Bets:</b> <code>0</code>")
        if all_closed:
            lines.append("")
            lines.append("🏆 <b>All-Time Prediction Record:</b>")
            lines.append(f"• <b>Settled Bets:</b> <code>{len(all_closed)}</code> (<code>{len(all_wins)}W - {len(all_losses)}L</code> | <b>{all_wr:.1f}% WR</b>)")
            lines.append(f"• <b>Total Prediction PnL:</b> <code>{_fmt_poly_signed_usd(all_pnl)}</code>")
        return "\n".join(lines).strip(), kb

    total_closed = len(period_trades)
    wins = [t for t in period_trades if _is_win(t.pnl_usd)]
    losses = [t for t in period_trades if _is_loss(t.pnl_usd)]
    decided = len(wins) + len(losses)
    win_rate = (len(wins) / decided) * 100.0 if decided > 0 else 0.0

    gross_profit_usd = sum(t.pnl_usd for t in wins)
    gross_loss_usd = abs(sum(t.pnl_usd for t in losses))
    period_pnl_usd = sum(t.pnl_usd for t in period_trades)
    pnl_icon = "🟢" if period_pnl_usd >= 0 else "🔴"

    closed_vols = [_compute_poly_trade_volumes(t) for t in period_trades]
    total_staked = sum(v[0] for v in closed_vols)
    closed_tx_vol = sum(v[1] for v in closed_vols)
    closed_contracts = sum(v[2] for v in closed_vols)

    # Volume counts only bets settled in the period; open stakes are not
    # period volume.  ROI is on equity (balance + locked stakes), not on
    # recycled staked amount.
    open_staked = sum(max(0.0, float(p.bet_size_usd)) for p in open_positions)
    total_buy_vol = total_staked
    total_tx_vol = closed_tx_vol
    total_contracts = closed_contracts
    equity_usd = ustate.virtual_balance + open_staked
    roi_pct = (period_pnl_usd / equity_usd) * 100.0 if equity_usd > 0 else 0.0
    roi_sign = "+" if roi_pct >= 0 else ""

    lines.append(f"🎟️ <b>{pnl_label}</b> {pnl_icon} <b>{_fmt_poly_signed_usd(period_pnl_usd)}</b>")
    if is_monthly or total_closed > 0:
        lines.append(
            f"📊 <b>Gross Profit / Loss:</b> 🟢 <b>+${gross_profit_usd:,.2f}</b> (<code>{len(wins)}W</code>) | "
            f"🔴 <b>-${gross_loss_usd:,.2f}</b> (<code>{len(losses)}L</code>)"
        )
    lines.append(f"🏦 <b>Prediction Wallet Balance:</b> <code>${ustate.virtual_balance:,.2f}</code>")
    lines.append(f"🎯 <b>Prediction Win Rate:</b> <code>{win_rate:.1f}%</code> (<b>{len(wins)}</b> Wins / <b>{len(losses)}</b> Losses)")
    if is_monthly:
        lines.append("")
        lines.append("📦 <b>Prediction Monthly Volume Breakdown:</b>")
        lines.append(
            f"   • <b>Total Transaction Volume (Buy + Payout/Exit):</b> <code>${total_tx_vol:,.2f}</code>"
        )
        open_stake_note = f" (plus <code>${open_staked:,.2f}</code> still live, not counted as period volume)" if open_staked > 0 else ""
        lines.append(
            f"   • <b>Total Staked (Buy-In Volume):</b> <code>${total_buy_vol:,.2f}</code>{open_stake_note} (<b>ROI on equity: {roi_sign}{roi_pct:.1f}%</b>)"
        )
        lines.append(
            f"   • <b>Total Contracts Traded:</b> <code>{total_contracts:,.0f}</code> contracts"
        )
        if cal_month_label is None:
            mtd_prefix = today_utc_str[:7]
            mtd_trades = [t for t in ustate.closed_trades if _get_poly_trade_date(t).startswith(mtd_prefix)]
            mtd_pnl = sum(t.pnl_usd for t in mtd_trades)
            mtd_vol = sum(_compute_poly_trade_volumes(t)[1] for t in mtd_trades)
            mtd_lbl = datetime.now(timezone.utc).strftime("%b %Y")
            lines.append(
                f"   • <b>{mtd_lbl} Calendar MTD:</b> PnL <b>{_fmt_poly_signed_usd(mtd_pnl)}</b> | Vol <code>${mtd_vol:,.2f}</code> (<code>{len(mtd_trades)}</code> settled)"
            )
        lines.append("")
    elif total_closed > 0:
        lines.append(f"💵 <b>Total Staked:</b> <code>${total_staked:,.2f}</code> (<b>ROI on equity: {roi_sign}{roi_pct:.1f}%</b>)")
        lines.append(f"🔄 <b>Transaction Volume (Buy + Exit):</b> <code>${total_tx_vol:,.2f}</code> (<code>{total_contracts:,.0f}</code> contracts)")
    lines.append(f"📊 <b>{count_label}</b> <code>{total_closed + len(open_positions)}</code> (<code>{total_closed}</code> Settled | <code>{len(open_positions)}</code> Live)")
    side_split_line = _format_poly_side_split(period_trades)
    if side_split_line:
        lines.append(side_split_line)
    if total_closed > 0:
        lines.append(_format_poly_exit_breakdown(period_trades))
    lines.append("")

    if is_monthly:
        lines.extend(_format_poly_monthly_breakdown(period_trades, dates, today_utc_str))
    elif not is_daily:
        lines.extend(_format_poly_day_breakdown(period_trades, dates, today_utc_str))

    lines.extend(_format_poly_closed_lines(period_trades, closed_header, time_ref_date, max_items=max_closed))
    lines.extend(_format_poly_ongoing_lines(open_positions, time_ref_date))
    if period_trades:
        lines.extend(_format_poly_rankings(wins, losses, suffix_title, period_noun))

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🔮 <b>Open Prediction Bets Running:</b> <code>{len(open_positions)}</code>")
    lines.append("<i>Send <code>/pstatus</code> for open bets, or <code>/pmonthly YYYY-MM</code> for a specific calendar month.</i>")

    return "\n".join(lines).strip(), kb


def get_poly_daily_summary_report(
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> tuple[str, dict]:
    """Build the 24-hour end-of-day Polymarket prediction summary report."""
    return _build_poly_period_summary_report(days=1, target_date=target_date, user_id=user_id)


def get_poly_weekly_summary_report(
    days: int = 7,
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> tuple[str, dict]:
    """Build the rolling 7-day Polymarket prediction summary report with daily breakdown."""
    return _build_poly_period_summary_report(days=days, target_date=target_date, user_id=user_id)


def get_poly_monthly_summary_report(
    days: int = 30,
    target_date: str | None = None,
    user_id: int | str | None = None,
) -> tuple[str, dict]:
    """Build the 30-day rolling (or YYYY-MM / MTD calendar month) Kalshi prediction volume & PnL report."""
    return _build_poly_period_summary_report(days=days, target_date=target_date, user_id=user_id)
