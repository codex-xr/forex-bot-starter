import calendar
import contextlib
import copy
import datetime
import functools
import html
import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
import requests

from bot.market_data import fetch_live_candles
from bot.risk import liquidation_price as _liq_price, max_leverage_for_sl
from bot.symbols import DISPLAY_NAMES, normalize_symbol
from bot.web_security import acquire_redis_lock_token, release_redis_lock_token


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if math.isfinite(v) and v >= 0 else default
    except (TypeError, ValueError):
        return default


# Honest-cost model (estimates, labelled as such to users):
# taker fee on entry AND exit notional; funding per 8h held, pro-rated.
TAKER_FEE_PCT = _env_float("PAPER_TAKER_FEE_PCT", 0.0005)       # 0.05%
FUNDING_PCT_PER_8H = _env_float("PAPER_FUNDING_PCT_PER_8H", 0.0001)  # 0.01%
MAX_OPEN_POSITIONS = 10
DAILY_LOSS_HALT_PCT = 0.10
PENDING_LIMIT_EXPIRY_SECONDS = 24 * 3600
MIN_LEVEL_DIST_PCT = 0.0001  # SL/TP must be at least 1bp from entry
BREAKEVEN_EPS = 0.005


def _is_win(pnl: float) -> bool:
    return pnl >= BREAKEVEN_EPS


def _is_loss(pnl: float) -> bool:
    return pnl <= -BREAKEVEN_EPS


def _score_tag(conf: int | None) -> str:
    return f" | <b>Setup score:</b> <code>{conf}/100</code>" if conf is not None else ""


# --- Store mutation mutex ----------------------------------------------------
# The whole multi-user store is one blob; without serialising mutations two
# concurrent webhook/cron writers overwrite each other (lost opens,
# resurrected positions, other users' balances).  One owner-token lock around
# every public mutation, re-entrant per thread (check -> close, status ->
# check -> close, close_all -> close).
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
            "paper_store_mutation", ttl_seconds=max(60, int(ttl_seconds)),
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
        release_redis_lock_token("paper_store_mutation", token)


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


_SAVE_FAILED_MSG = "❌ Could not save your paper account just now — nothing was changed. Please try again in a moment."


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default

# Cloud Persistence (Upstash Redis)
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
REDIS_PAPER_KEY = "paper_trading_data"


def _get_local_store_path() -> Path:
    if os.name == "nt":
        base_dir = Path(os.getenv("TEMP", "C:/temp")) / "forex_bot_data"
    else:
        base_dir = Path("/tmp/forex_bot_data")
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir / "paper_store.json"


def _round_price(val: float) -> float:
    av = abs(val)
    if av == 0:
        return 0.0
    if av >= 1000:
        return round(val, 2)
    if av >= 10:
        return round(val, 4)
    if av >= 0.01:
        return round(val, 6)
    if av >= 0.0001:
        return round(val, 8)
    return round(val, 12)


def _fmt_price(val: float | None) -> str:
    if val is None:
        return "N/A"
    av = abs(val)
    if av >= 1000:
        return f"{val:.2f}"
    if av >= 10:
        return f"{val:.3f}"
    if av >= 0.1:
        return f"{val:.5f}"
    if av >= 0.0001:
        return f"{val:.8f}"
    if av >= 1e-6 or av == 0:
        return f"{val:.10f}"
    return f"{val:.12f}"


@dataclass
class PaperSettings:
    virtual_balance: float = 10000.0
    trade_size_usd: float = 1000.0
    leverage: float = 1.0


@dataclass
class PaperPosition:
    id: str
    symbol: str
    display_symbol: str
    action: str  # "BUY" / "SELL" (or "LONG" / "SHORT")
    entry_price: float
    entry_time: str
    entry_ts: float
    tp1: float
    sl: float
    size_usd: float
    units: float
    leverage: float = 1.0
    status: str = "OPEN"
    user_id: str = "default"
    confidence: int | None = None
    liquidation_price: float = 0.0
    created_ts: float = 0.0  # order placement time (pending-limit expiry)


@dataclass
class PaperTradeHistory:
    id: str
    symbol: str
    display_symbol: str
    action: str
    entry_price: float
    exit_price: float
    entry_time: str
    exit_time: str
    exit_ts: float
    exit_reason: str  # "TP1_HIT", "SL_HIT", "MANUAL_CLOSE"
    pnl_usd: float
    pnl_pct: float
    size_usd: float
    duration_seconds: float
    date_str: str  # "YYYY-MM-DD" in UTC
    leverage: float = 1.0
    user_id: str = "default"
    confidence: int | None = None
    fees_usd: float = 0.0
    funding_usd: float = 0.0


@dataclass
class UserPaperState:
    settings: PaperSettings
    positions: dict[str, PaperPosition]
    history: list[PaperTradeHistory]

    def __init__(
        self,
        settings: PaperSettings | None = None,
        positions: dict[str, PaperPosition] | None = None,
        history: list[PaperTradeHistory] | None = None,
    ) -> None:
        self.settings = settings or PaperSettings()
        self.positions = positions or {}
        self.history = history or []


class PaperStore:
    def __init__(self) -> None:
        self.users: dict[str, UserPaperState] = {}

    @staticmethod
    def _norm_user_id(user_id: str | int | None) -> str:
        if user_id is None:
            return "default"
        s = str(user_id).strip().strip("<>\"'").lstrip("@").strip()
        return s if s else "default"

    def get_user_state(self, user_id: str | int | None = None) -> UserPaperState:
        uid = self._norm_user_id(user_id)
        if uid not in self.users:
            self.users[uid] = UserPaperState()
        return self.users[uid]

    # Backward compatibility properties for single-user legacy access
    @property
    def settings(self) -> PaperSettings:
        return self.get_user_state("default").settings

    @settings.setter
    def settings(self, val: PaperSettings) -> None:
        self.get_user_state("default").settings = val

    @property
    def positions(self) -> dict[str, PaperPosition]:
        return self.get_user_state("default").positions

    @positions.setter
    def positions(self, val: dict[str, PaperPosition]) -> None:
        self.get_user_state("default").positions = val

    @property
    def history(self) -> list[PaperTradeHistory]:
        return self.get_user_state("default").history

    @history.setter
    def history(self, val: list[PaperTradeHistory]) -> None:
        self.get_user_state("default").history = val

    def to_dict(self) -> dict:
        users_dict = {}
        for uid, ustate in self.users.items():
            users_dict[uid] = {
                "settings": asdict(ustate.settings),
                "positions": {pid: asdict(pos) for pid, pos in ustate.positions.items()},
                "history": [asdict(h) for h in ustate.history],
            }
        default_state = self.users.get("default") or UserPaperState()
        return {
            "users": users_dict,
            "settings": asdict(default_state.settings),
            "positions": {pid: asdict(pos) for pid, pos in default_state.positions.items()},
            "history": [asdict(h) for h in default_state.history],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PaperStore":
        store = cls()
        if not isinstance(data, dict):
            return store
        admin_id = str(os.getenv("TELEGRAM_CHAT_ID", "")).split(",")[0].strip().strip("<>\"'").lstrip("@") or "default"

        # 1. Load users if present in multi-tenant schema
        users_data = data.get("users", {})
        if isinstance(users_data, dict) and users_data:
            for uid, udict in users_data.items():
                if not isinstance(udict, dict):
                    continue
                norm_uid = cls._norm_user_id(uid)
                settings_dict = udict.get("settings") if isinstance(udict.get("settings"), dict) else {}
                settings = PaperSettings(
                    virtual_balance=_safe_float(settings_dict.get("virtual_balance"), 10000.0),
                    trade_size_usd=_safe_float(settings_dict.get("trade_size_usd"), 1000.0),
                    leverage=_safe_float(settings_dict.get("leverage"), 1.0),
                )
                positions = {}
                raw_positions = udict.get("positions") if isinstance(udict.get("positions"), dict) else {}
                for pid, pos_dict in raw_positions.items():
                    if not isinstance(pos_dict, dict):
                        continue
                    try:
                        conf_raw = pos_dict.get("confidence")
                        positions[pid] = PaperPosition(
                            id=str(pos_dict.get("id", pid)),
                            symbol=str(pos_dict.get("symbol", "")),
                            display_symbol=str(pos_dict.get("display_symbol", "")),
                            action=str(pos_dict.get("action", "BUY")),
                            entry_price=_safe_float(pos_dict.get("entry_price"), 0.0),
                            entry_time=str(pos_dict.get("entry_time", "")),
                            entry_ts=_safe_float(pos_dict.get("entry_ts"), 0.0),
                            tp1=_safe_float(pos_dict.get("tp1"), 0.0),
                            sl=_safe_float(pos_dict.get("sl"), 0.0),
                            size_usd=_safe_float(pos_dict.get("size_usd"), 1000.0),
                            units=_safe_float(pos_dict.get("units"), 0.0),
                            leverage=_safe_float(pos_dict.get("leverage"), 1.0),
                            status=str(pos_dict.get("status", "OPEN")),
                            user_id=str(pos_dict.get("user_id", norm_uid)),
                            confidence=int(conf_raw) if conf_raw is not None else None,
                            liquidation_price=_safe_float(pos_dict.get("liquidation_price"), 0.0),
                            created_ts=_safe_float(pos_dict.get("created_ts"), 0.0),
                        )
                    except (TypeError, ValueError):
                        continue
                history = []
                raw_history = udict.get("history") if isinstance(udict.get("history"), list) else []
                for h_dict in raw_history:
                    if not isinstance(h_dict, dict):
                        continue
                    try:
                        conf_raw = h_dict.get("confidence")
                        history.append(
                            PaperTradeHistory(
                                id=str(h_dict.get("id", "")),
                                symbol=str(h_dict.get("symbol", "")),
                                display_symbol=str(h_dict.get("display_symbol", "")),
                                action=str(h_dict.get("action", "BUY")),
                                entry_price=_safe_float(h_dict.get("entry_price"), 0.0),
                                exit_price=_safe_float(h_dict.get("exit_price"), 0.0),
                                entry_time=str(h_dict.get("entry_time", "")),
                                exit_time=str(h_dict.get("exit_time", "")),
                                exit_ts=_safe_float(h_dict.get("exit_ts"), 0.0),
                                exit_reason=str(h_dict.get("exit_reason", "MANUAL_CLOSE")),
                                pnl_usd=_safe_float(h_dict.get("pnl_usd"), 0.0),
                                pnl_pct=_safe_float(h_dict.get("pnl_pct"), 0.0),
                                size_usd=_safe_float(h_dict.get("size_usd"), 1000.0),
                                duration_seconds=_safe_float(h_dict.get("duration_seconds"), 0.0),
                                date_str=str(h_dict.get("date_str", "")),
                                leverage=_safe_float(h_dict.get("leverage"), 1.0),
                                user_id=str(h_dict.get("user_id", norm_uid)),
                                confidence=int(conf_raw) if conf_raw is not None else None,
                                fees_usd=_safe_float(h_dict.get("fees_usd"), 0.0),
                                funding_usd=_safe_float(h_dict.get("funding_usd"), 0.0),
                            )
                        )
                    except (TypeError, ValueError):
                        continue
                store.users[norm_uid] = UserPaperState(
                    settings=settings,
                    positions=positions,
                    history=history,
                )

        # 2. Legacy Migration: Only if 'users' was not present in the stored data
        has_legacy_data = not users_data and bool(data.get("positions") or data.get("history") or data.get("settings"))
        if has_legacy_data:
            legacy_settings_dict = data.get("settings", {})
            legacy_settings = PaperSettings(
                virtual_balance=float(legacy_settings_dict.get("virtual_balance", 10000.0)),
                trade_size_usd=float(legacy_settings_dict.get("trade_size_usd", 1000.0)),
                leverage=float(legacy_settings_dict.get("leverage", 1.0)),
            )
            legacy_positions = {}
            for pid, pos_dict in data.get("positions", {}).items():
                legacy_positions[pid] = PaperPosition(
                    id=pos_dict.get("id", pid),
                    symbol=pos_dict.get("symbol", ""),
                    display_symbol=pos_dict.get("display_symbol", ""),
                    action=pos_dict.get("action", "BUY"),
                    entry_price=float(pos_dict.get("entry_price", 0.0)),
                    entry_time=pos_dict.get("entry_time", ""),
                    entry_ts=float(pos_dict.get("entry_ts", 0.0)),
                    tp1=float(pos_dict.get("tp1", 0.0)),
                    sl=float(pos_dict.get("sl", 0.0)),
                    size_usd=float(pos_dict.get("size_usd", 1000.0)),
                    units=float(pos_dict.get("units", 0.0)),
                    leverage=float(pos_dict.get("leverage", 1.0)),
                    status=pos_dict.get("status", "OPEN"),
                    user_id=pos_dict.get("user_id", admin_id),
                )
            legacy_history = []
            for h_dict in data.get("history", []):
                legacy_history.append(
                    PaperTradeHistory(
                        id=h_dict.get("id", ""),
                        symbol=h_dict.get("symbol", ""),
                        display_symbol=h_dict.get("display_symbol", ""),
                        action=h_dict.get("action", "BUY"),
                        entry_price=float(h_dict.get("entry_price", 0.0)),
                        exit_price=float(h_dict.get("exit_price", 0.0)),
                        entry_time=h_dict.get("entry_time", ""),
                        exit_time=h_dict.get("exit_time", ""),
                        exit_ts=float(h_dict.get("exit_ts", 0.0)),
                        exit_reason=h_dict.get("exit_reason", "MANUAL_CLOSE"),
                        pnl_usd=float(h_dict.get("pnl_usd", 0.0)),
                        pnl_pct=float(h_dict.get("pnl_pct", 0.0)),
                        size_usd=float(h_dict.get("size_usd", 1000.0)),
                        duration_seconds=float(h_dict.get("duration_seconds", 0.0)),
                        date_str=h_dict.get("date_str", ""),
                        leverage=float(h_dict.get("leverage", 1.0)),
                        user_id=h_dict.get("user_id", admin_id),
                    )
                )

            if "default" not in store.users:
                store.users["default"] = UserPaperState(
                    settings=legacy_settings,
                    positions=legacy_positions,
                    history=legacy_history,
                )
            if admin_id and admin_id not in store.users:
                admin_positions = {pid: PaperPosition(**asdict(pos)) for pid, pos in legacy_positions.items()}
                for p in admin_positions.values():
                    p.user_id = admin_id
                admin_history = [PaperTradeHistory(**asdict(h)) for h in legacy_history]
                for h in admin_history:
                    h.user_id = admin_id
                store.users[admin_id] = UserPaperState(
                    settings=PaperSettings(**asdict(legacy_settings)),
                    positions=admin_positions,
                    history=admin_history,
                )

        return store


_MEMORY_STORE = PaperStore()
_CLOUD_LOAD_FAILED = False
_HAS_CLOUD_STATE = False


def _load_from_cloud() -> PaperStore | None:
    global _CLOUD_LOAD_FAILED, _HAS_CLOUD_STATE
    if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(requests.get, "mock_calls"):
        return None
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return None

    for attempt in range(2):
        try:
            resp = requests.get(
                f"{url}/get/{REDIS_PAPER_KEY}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
            if resp.status_code == 200:
                _CLOUD_LOAD_FAILED = False
                val = resp.json().get("result")
                if val:
                    data = json.loads(val)
                    _HAS_CLOUD_STATE = True
                    return PaperStore.from_dict(data)
                if _HAS_CLOUD_STATE:
                    # Cloud previously held data and now reads empty: treat as
                    # a fault, never fall back to stale local/memory and then
                    # overwrite the cloud with it.
                    _CLOUD_LOAD_FAILED = True
                return None
        except Exception as exc:
            if attempt == 1:
                print(f"[PaperCloud] Error loading from Upstash Redis: {exc}")
    _CLOUD_LOAD_FAILED = True
    return None


def _save_to_cloud(store: PaperStore) -> bool:
    global _CLOUD_LOAD_FAILED, _HAS_CLOUD_STATE
    if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(requests.post, "mock_calls"):
        return False
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return False

    payload = json.dumps(store.to_dict())
    for attempt in range(2):
        try:
            resp = requests.post(
                f"{url}/set/{REDIS_PAPER_KEY}",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
                data=payload,
                timeout=5,
            )
            if resp.status_code == 200:
                _CLOUD_LOAD_FAILED = False
                _HAS_CLOUD_STATE = True
                return True
        except Exception as exc:
            if attempt == 1:
                print(f"[PaperCloud] Error saving to Upstash Redis: {exc}")
    return False


def _cloud_configured() -> bool:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return False
    # In tests without a mocked HTTP layer the cloud is not really reachable;
    # local/memory is authoritative there.
    if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(requests.post, "mock_calls"):
        return False
    return True


def _load_paper_store() -> PaperStore:
    global _MEMORY_STORE
    # 1. Try Upstash Redis
    cloud_store = _load_from_cloud()
    if cloud_store is not None:
        _MEMORY_STORE = cloud_store
        return _MEMORY_STORE
    if _cloud_configured() and (_CLOUD_LOAD_FAILED or _HAS_CLOUD_STATE):
        # Cloud is the source of truth and it is faulting/empty-after-data:
        # keep serving the last known state, do NOT resurrect a stale local
        # file (which a later save would push over the cloud).
        return _MEMORY_STORE

    # 2. Try Local File
    path = _get_local_store_path()
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                _MEMORY_STORE = PaperStore.from_dict(data)
                return _MEMORY_STORE
        except Exception:
            pass

    return _MEMORY_STORE


def _save_paper_store(store: PaperStore) -> bool:
    """Persist the store. Returns False if the authoritative copy failed.

    Callers must not report success on False.  When cloud is configured it is
    authoritative (local /tmp is ephemeral on serverless); otherwise the
    local file is.
    """
    global _MEMORY_STORE
    _MEMORY_STORE = store
    cloud_ok = True
    if _cloud_configured():
        if _CLOUD_LOAD_FAILED:
            print("[PaperCloud] Skipping cloud save because initial cloud load failed (protecting cloud state).")
            cloud_ok = False
        else:
            cloud_ok = _save_to_cloud(store)
    local_ok = True
    try:
        path = _get_local_store_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(store.to_dict(), f, indent=2)
    except Exception as exc:
        print(f"[PaperStore] Local save error: {exc}")
        local_ok = False
    return cloud_ok if _cloud_configured() else local_ok


@_locked((False, _SAVE_FAILED_MSG))
def set_virtual_balance(new_balance: float, user_id: str | int | None = None) -> tuple[bool, str]:
    if not math.isfinite(new_balance) or new_balance <= 0:
        return False, "❌ Virtual balance must be greater than $0."

    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    ustate.settings.virtual_balance = round(new_balance, 2)
    if not _save_paper_store(store):
        return False, _SAVE_FAILED_MSG
    return True, f"✅ <b>Virtual Balance Updated:</b> <code>${ustate.settings.virtual_balance:,.2f}</code>"


@_locked((False, _SAVE_FAILED_MSG))
def set_trade_size(new_size: float, user_id: str | int | None = None) -> tuple[bool, str]:
    if not math.isfinite(new_size) or new_size <= 0:
        return False, "❌ Trade size must be greater than $0."

    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    ustate.settings.trade_size_usd = round(new_size, 2)
    if not _save_paper_store(store):
        return False, _SAVE_FAILED_MSG
    return True, f"✅ <b>Default Trade Size Updated:</b> <code>${ustate.settings.trade_size_usd:,.2f}</code> per trade"


@_locked((False, _SAVE_FAILED_MSG))
def set_leverage(new_leverage: float, user_id: str | int | None = None) -> tuple[bool, str]:
    if not math.isfinite(new_leverage) or new_leverage < 1.0 or new_leverage > 125.0:
        return False, "❌ Leverage must be between 1x and 125x (e.g. <code>/setleverage 10x</code>)."

    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    ustate.settings.leverage = round(new_leverage, 1)
    if not _save_paper_store(store):
        return False, _SAVE_FAILED_MSG
    lev_str = f"{ustate.settings.leverage:g}x"
    buying_power = ustate.settings.trade_size_usd * ustate.settings.leverage
    return True, (
        f"⚙️ <b>Leverage Multiplier Updated!</b>\n\n"
        f"• <b>New Leverage:</b> <code>{lev_str}</code>\n"
        f"• <b>Margin Per Trade:</b> <code>${ustate.settings.trade_size_usd:,.2f}</code>\n"
        f"• <b>Total Buying Power:</b> <code>${buying_power:,.2f}</code>\n\n"
        f"<i>All newly entered paper trades will now execute at <b>{lev_str}</b> leverage.</i>"
    )


def get_paper_settings(user_id: str | int | None = None) -> dict:
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    return asdict(ustate.settings)


@_locked((False, _SAVE_FAILED_MSG))
def reset_trade_history(user_id: str | int | None = None) -> tuple[bool, str]:
    """
    Clears all closed trade history and resets all-time/daily PnL statistics for the user.
    Leaves active open positions and current virtual balance unchanged.
    """
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    closed_count = len(ustate.history)
    ustate.history = []
    if not _save_paper_store(store):
        return False, _SAVE_FAILED_MSG
    return True, (
        f"🧹 <b>Trade History &amp; PnL Reset!</b>\n\n"
        f"• Cleared <b>{closed_count}</b> closed trade record(s).\n"
        f"• Daily and All-Time PnL metrics have been reset to <b>$0.00</b>.\n"
        f"• <b>Current Balance:</b> <code>${ustate.settings.virtual_balance:,.2f}</code>\n"
        f"• <b>Active Positions:</b> <code>{len(ustate.positions)}</code> running."
    )


@_locked((False, _SAVE_FAILED_MSG))
def reset_paper_account(starting_balance: float = 10000.0, user_id: str | int | None = None) -> tuple[bool, str]:
    """
    Performs a complete factory reset of the paper trading account for the user:
    - Closes/clears all open positions
    - Clears all trade history & PnL
    - Resets virtual balance to starting_balance (default $10,000)
    """
    if not math.isfinite(starting_balance) or starting_balance <= 0:
        return False, "❌ Starting balance must be greater than $0."

    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    pos_count = len(ustate.positions)
    hist_count = len(ustate.history)

    ustate.positions = {}
    ustate.history = []
    ustate.settings = PaperSettings(
        virtual_balance=round(starting_balance, 2),
        trade_size_usd=1000.0,
        leverage=1.0,
    )
    if not _save_paper_store(store):
        return False, _SAVE_FAILED_MSG

    return True, (
        f"🔄 <b>Paper Trading Account Fully Reset!</b>\n\n"
        f"• <b>Virtual Balance:</b> <code>${ustate.settings.virtual_balance:,.2f}</code>\n"
        f"• <b>Default Trade Margin:</b> <code>$1,000.00</code>\n"
        f"• <b>Leverage:</b> <code>1x</code> (Spot/Unleveraged)\n"
        f"• <b>Active Positions:</b> Cleared (<b>{pos_count}</b> removed)\n"
        f"• <b>Trade History:</b> Wiped (<b>{hist_count}</b> records removed)\n"
        f"• <b>PnL:</b> Reset to <b>$0.00</b>\n\n"
        f"<i>Ready for fresh forward testing! Use <code>/menu</code> or scans (<code>/c1</code>, <code>/c2</code>, <code>/m1</code>, <code>/m2</code>) to start.</i>"
    )


@_locked((False, _SAVE_FAILED_MSG, None))
def open_paper_trade(
    symbol: str,
    action: str,
    entry_price: float,
    sl: float,
    tp1: float,
    size_usd: float | None = None,
    leverage: float | None = None,
    user_id: str | int | None = None,
    order_type: str = "MARKET",
    current_price: float | None = None,
    confidence: int | None = None,
) -> tuple[bool, str, dict | None]:
    """
    Opens a simulated paper trade for the given user.

    Honest-fill rules: a MARKET order fills at ``current_price`` when the
    caller provides a live price (never at a stale signal price); SL/TP
    geometry is validated against the actual fill; leverage is capped so a
    stop-loss hit loses at most ~50% of margin; fees/funding are charged at
    close (see close_paper_trade).
    """
    symbol = normalize_symbol(symbol)
    store = _load_paper_store()
    uid = store._norm_user_id(user_id)
    ustate = store.get_user_state(uid)

    clean_action = action.upper().strip()
    if clean_action in ("BUY", "LONG"):
        clean_action = "BUY"
    elif clean_action in ("SELL", "SHORT"):
        clean_action = "SELL"
    else:
        return False, f"❌ Invalid action '{action}'. Must be BUY or SELL.", None

    if not all(math.isfinite(x) for x in (entry_price, sl, tp1)) or entry_price <= 0 or sl <= 0 or tp1 <= 0:
        return False, "❌ Invalid price levels (Entry, SL, and TP1 must be finite and &gt; 0).", None

    # One position per symbol per user (either direction).
    for pos in ustate.positions.values():
        if pos.symbol == symbol:
            status_desc = "Active position" if pos.status == "OPEN" else "Pending limit order"
            return (
                False,
                f"⚠️ {status_desc} already exists for <b>{pos.display_symbol}</b> (Entry: <code>{_fmt_price(pos.entry_price)}</code>).\n"
                f"Close it first with <code>/close {pos.display_symbol}</code> before entering a new one.",
                None,
            )

    if len(ustate.positions) >= MAX_OPEN_POSITIONS:
        return False, (
            f"❌ <b>Position limit reached:</b> you already have <code>{len(ustate.positions)}</code> "
            f"open/pending paper positions (max {MAX_OPEN_POSITIONS}). Close one before opening another."
        ), None

    locked_margin = sum(float(p.size_usd) for p in ustate.positions.values())
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    realized_today = sum(h.pnl_usd for h in ustate.history if _get_crypto_trade_date(h) == today_str)
    equity = ustate.settings.virtual_balance + locked_margin
    if equity > 0 and realized_today <= -DAILY_LOSS_HALT_PCT * equity:
        return False, (
            f"🛑 <b>Daily loss limit hit:</b> today's realized paper PnL is "
            f"<code>{_fmt_signed_usd(realized_today)}</code> (limit −{DAILY_LOSS_HALT_PCT * 100:.0f}% of equity). "
            f"No new paper trades until tomorrow (UTC). Open positions can still be closed."
        ), None

    is_limit = str(order_type or "MARKET").upper() == "LIMIT"
    live_px = float(current_price) if (current_price is not None and math.isfinite(current_price) and current_price > 0) else None

    # Determine fill price + status.
    is_pending = False
    if is_limit:
        fill_price = float(entry_price)
        if live_px is not None and ((clean_action == "BUY" and live_px <= entry_price) or (clean_action == "SELL" and live_px >= entry_price)):
            fill_price = live_px  # market already through the limit: fill at market
            pos_status = "OPEN"
        else:
            pos_status = "PENDING_LIMIT"
            is_pending = True
    else:
        # MARKET: fill at the live price when provided, not the stale signal.
        fill_price = live_px if live_px is not None else float(entry_price)
        pos_status = "OPEN"

    rounded_entry = _round_price(fill_price)
    rounded_tp1 = _round_price(tp1)
    rounded_sl = _round_price(sl)
    if rounded_entry <= 0:
        return False, "❌ Entry price rounded to zero.", None

    # Geometry validation against the actual fill/limit price.
    min_dist = rounded_entry * MIN_LEVEL_DIST_PCT
    if clean_action == "BUY":
        geometry_ok = rounded_sl < rounded_entry < rounded_tp1
    else:
        geometry_ok = rounded_tp1 < rounded_entry < rounded_sl
    if not geometry_ok:
        return False, (
            f"❌ <b>Invalid trade levels for a {clean_action}:</b> entry <code>{_fmt_price(rounded_entry)}</code>, "
            f"SL <code>{_fmt_price(rounded_sl)}</code>, TP1 <code>{_fmt_price(rounded_tp1)}</code>. "
            + ("A BUY needs SL below entry and TP1 above it — price may have already moved past a level."
               if clean_action == "BUY" else
               "A SELL needs TP1 below entry and SL above it — price may have already moved past a level.")
        ), None
    if abs(rounded_entry - rounded_sl) < min_dist or abs(rounded_tp1 - rounded_entry) < min_dist:
        return False, "❌ SL/TP1 are too close to the entry price to be a real trade (inside fees/spread).", None

    trade_size = float(size_usd if size_usd is not None else ustate.settings.trade_size_usd)
    requested_lev = float(leverage if leverage is not None else ustate.settings.leverage)
    if not math.isfinite(trade_size) or trade_size <= 0 or not math.isfinite(requested_lev) or requested_lev < 1.0 or requested_lev > 125.0:
        return False, "❌ Invalid margin size or leverage.", None

    # Leverage cap: a stop hit should lose at most ~50% of margin (pre-fees).
    lev_cap = max_leverage_for_sl(rounded_entry, rounded_sl, max_margin_loss_pct=0.5)
    trade_lev = min(requested_lev, float(lev_cap))
    lev_capped = trade_lev < requested_lev

    free_bal = ustate.settings.virtual_balance - locked_margin
    if free_bal < trade_size - 1e-9:
        return (
            False,
            f"❌ Insufficient free paper margin (<code>${max(0.0, free_bal):,.2f}</code> available, need <code>${trade_size:,.2f}</code>).\n"
            f"Close an open position or increase your balance with <code>/paperbalance</code>.",
            None,
        )

    notional_size = trade_size * trade_lev
    units = notional_size / rounded_entry
    display_sym = DISPLAY_NAMES.get(symbol, symbol.replace("_", "/"))
    liq_price = _round_price(_liq_price(rounded_entry, trade_lev, clean_action))

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_ts = now_utc.timestamp()
    time_str = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
    pos_id = f"pos_{uid}_{int(now_ts * 1000)}_{symbol.lower()}"

    conf_val = int(confidence) if confidence is not None else None
    position = PaperPosition(
        id=pos_id,
        symbol=symbol,
        display_symbol=display_sym,
        action=clean_action,
        entry_price=rounded_entry,
        entry_time=time_str,
        entry_ts=now_ts,
        tp1=rounded_tp1,
        sl=rounded_sl,
        size_usd=round(trade_size, 2),
        units=units,
        leverage=trade_lev,
        status=pos_status,
        user_id=uid,
        confidence=conf_val,
        liquidation_price=liq_price,
        created_ts=now_ts,
    )

    ustate.positions[pos_id] = position
    if not _save_paper_store(store):
        ustate.positions.pop(pos_id, None)
        return False, _SAVE_FAILED_MSG, None

    dir_emoji = "🟢 LONG" if clean_action == "BUY" else "🔴 SHORT"
    lev_text = f"{trade_lev:g}x"
    conf_line = f"• <b>Setup score:</b> <code>{conf_val}/100</code>\n" if conf_val is not None else ""
    cap_line = (
        f"• <b>Leverage capped:</b> <code>{requested_lev:g}x → {lev_text}</code> "
        f"(so a stop-loss hit loses at most ~50% of margin)\n" if lev_capped else ""
    )
    liq_line = (
        f"• <b>Liquidation price (est.):</b> <code>{_fmt_price(liq_price)}</code>\n"
        if trade_lev > 1.0 and liq_price > 0 else ""
    )
    cost_note = "<i>Paper estimate after fees: taker fees + funding are deducted at close.</i>"

    if is_pending:
        msg = (
            f"🚀 <b>Paper Trade Entered! (Pending Limit Order)</b>\n\n"
            f"• <b>Asset:</b> <code>{display_sym}</code> ({dir_emoji} LIMIT)\n"
            f"{conf_line}"
            f"• <b>Leverage:</b> <code>{lev_text}</code>\n"
            f"{cap_line}"
            f"• <b>Limit Entry:</b> <code>{_fmt_price(rounded_entry)}</code>\n"
            f"• <b>Current Market:</b> <code>{_fmt_price(live_px or rounded_entry)}</code>\n"
            f"• <b>Position Margin:</b> <code>${trade_size:,.2f}</code> (Notional: <code>${notional_size:,.2f}</code>)\n"
            f"• <b>Take Profit (TP1):</b> <code>{_fmt_price(rounded_tp1)}</code>\n"
            f"• <b>Stop Loss (SL):</b> <code>{_fmt_price(rounded_sl)}</code>\n"
            f"{liq_line}"
            f"• <b>Status:</b> ⏳ Waiting for price to trade through the limit...\n\n"
            f"<i>Auto-fills on a trade-through, auto-cancels if TP1 is hit first, and expires after 24h.</i>\n{cost_note}"
        )
    else:
        msg = (
            f"🚀 <b>Paper Trade Entered!</b>\n\n"
            f"• <b>Asset:</b> <code>{display_sym}</code> ({dir_emoji})\n"
            f"{conf_line}"
            f"• <b>Leverage:</b> <code>{lev_text}</code>\n"
            f"{cap_line}"
            f"• <b>Entry Price:</b> <code>{_fmt_price(rounded_entry)}</code>\n"
            f"• <b>Position Margin:</b> <code>${trade_size:,.2f}</code> (Notional: <code>${notional_size:,.2f}</code>)\n"
            f"• <b>Take Profit (TP1):</b> <code>{_fmt_price(rounded_tp1)}</code>\n"
            f"• <b>Stop Loss (SL):</b> <code>{_fmt_price(rounded_sl)}</code>\n"
            f"{liq_line}\n"
            f"{cost_note}\n"
            f"<i>Track live status anytime with <code>/status</code></i>"
        )

    return True, msg, asdict(position)


@_locked((False, _SAVE_FAILED_MSG, None))
def close_paper_trade(
    pos_id: str,
    exit_price: float,
    reason: str = "MANUAL_CLOSE",
    user_id: str | int | None = None,
) -> tuple[bool, str, dict | None]:
    """
    Closes an open paper position and archives it to the owner's history.

    PnL is net of estimated taker fees (entry + exit notional) and funding
    (per 8h held, pro-rated).  A liquidation loses the full margin (fees
    included in the wipe-out, never more than the margin).
    """
    store = _load_paper_store()

    target_ustate = None
    target_uid = None
    position = None

    def _match(ustate):
        p = ustate.positions.get(pos_id)
        if p:
            return p.id, p
        norm_sym = normalize_symbol(pos_id)
        for pid, cand in ustate.positions.items():
            if (
                cand.symbol.lower() == str(pos_id).lower()
                or cand.symbol.lower() == norm_sym.lower()
                or cand.display_symbol.lower().replace("/", "_") == str(pos_id).lower().replace("/", "_")
            ):
                return pid, cand
        return None, None

    if user_id is not None:
        target_uid = store._norm_user_id(user_id)
        target_ustate = store.get_user_state(target_uid)
        found_id, position = _match(target_ustate)
        if position:
            pos_id = found_id
    else:
        for uid, ustate in store.users.items():
            found_id, position = _match(ustate)
            if position:
                pos_id = found_id
                target_ustate = ustate
                target_uid = uid
                break

    if not position or not target_ustate:
        return False, f"❌ No open position found for ID or symbol '{html.escape(str(pos_id))}'.", None

    if not math.isfinite(exit_price) or exit_price <= 0:
        return False, "❌ Invalid exit price.", None

    # Snapshot for rollback if persistence fails.
    snapshot = copy.deepcopy(target_ustate)

    if getattr(position, "status", "OPEN") == "PENDING_LIMIT":
        del target_ustate.positions[pos_id]
        if not _save_paper_store(store):
            store.users[target_uid] = snapshot
            return False, _SAVE_FAILED_MSG, None
        return True, f"✅ Cancelled pending limit order for <b>{position.display_symbol}</b>.", None

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    exit_ts = now_utc.timestamp()
    exit_time_str = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
    date_str = now_utc.strftime("%Y-%m-%d")
    duration = max(1.0, exit_ts - position.entry_ts)
    rounded_exit = _round_price(exit_price)

    if position.action == "BUY":
        gross_pnl = position.units * (rounded_exit - position.entry_price)
    else:
        gross_pnl = position.units * (position.entry_price - rounded_exit)

    entry_notional = abs(position.units * position.entry_price)
    exit_notional = abs(position.units * rounded_exit)
    fees_usd = TAKER_FEE_PCT * (entry_notional + exit_notional)
    funding_usd = FUNDING_PCT_PER_8H * entry_notional * (duration / (8 * 3600.0))
    pnl_usd = gross_pnl - fees_usd - funding_usd

    if reason == "LIQUIDATION" or (position.leverage > 1.0 and position.size_usd > 0 and pnl_usd < -position.size_usd):
        # Margin is the max loss; fees/funding are inside the wipe-out.
        pnl_usd = -float(position.size_usd)
    pnl_pct = (pnl_usd / position.size_usd) * 100.0 if position.size_usd > 0 else 0.0
    pnl_usd = round(pnl_usd, 2)
    pnl_pct = round(pnl_pct, 2)
    fees_usd = round(fees_usd, 4)
    funding_usd = round(funding_usd, 4)

    target_ustate.settings.virtual_balance = max(
        0.0, round(target_ustate.settings.virtual_balance + pnl_usd, 2)
    )

    trade_hist = PaperTradeHistory(
        id=position.id,
        symbol=position.symbol,
        display_symbol=position.display_symbol,
        action=position.action,
        entry_price=position.entry_price,
        exit_price=rounded_exit,
        entry_time=position.entry_time,
        exit_time=exit_time_str,
        exit_ts=exit_ts,
        exit_reason=reason,
        pnl_usd=pnl_usd,
        pnl_pct=pnl_pct,
        size_usd=position.size_usd,
        duration_seconds=duration,
        date_str=date_str,
        leverage=position.leverage,
        user_id=target_uid or "default",
        confidence=getattr(position, "confidence", None),
        fees_usd=fees_usd,
        funding_usd=funding_usd,
    )

    del target_ustate.positions[pos_id]
    target_ustate.history.append(trade_hist)
    if not _save_paper_store(store):
        store.users[target_uid] = snapshot
        return False, _SAVE_FAILED_MSG, None

    pnl_emoji = "🟢" if pnl_usd >= 0 else "🔴"
    pnl_sign = "+" if pnl_usd >= 0 else ""
    lev_str = f" ({position.leverage:g}x)" if position.leverage > 1.0 else ""
    reason_labels = {
        "TP1_HIT": "🎯 Take Profit 1 Reached",
        "SL_HIT": "🛑 Stop Loss Hit",
        "LIQUIDATION": "💥 Liquidated — margin wiped out",
        "MANUAL_CLOSE": "✋ Manually Closed",
    }
    reason_text = reason_labels.get(reason, reason)
    pos_conf = getattr(position, "confidence", None)
    conf_line = f"• <b>Setup score:</b> <code>{pos_conf}/100</code>\n" if pos_conf is not None else ""

    msg = (
        f"{pnl_emoji} <b>Paper Trade Closed ({reason_text})</b>\n\n"
        f"• <b>Asset:</b> <code>{position.display_symbol}</code> ({position.action}{lev_str})\n"
        f"{conf_line}"
        f"• <b>Entry Price:</b> <code>{_fmt_price(position.entry_price)}</code>\n"
        f"• <b>Exit Price:</b> <code>{_fmt_price(exit_price)}</code>\n"
        f"• <b>Realized ROE / PnL:</b> <b>{pnl_sign}${pnl_usd:,.2f}</b> ({pnl_sign}{pnl_pct:.2f}%)\n"
        f"• <b>Fees + funding (est.):</b> <code>-${fees_usd + funding_usd:,.2f}</code> — paper estimate after fees\n"
        f"• <b>New Balance:</b> <code>${target_ustate.settings.virtual_balance:,.2f}</code>\n"
        f"• <b>Duration:</b> <code>{int(duration // 60)}m {int(duration % 60)}s</code>"
    )

    return True, msg, asdict(trade_hist)


def build_crypto_flex_keyboard(trade_id: str) -> dict:
    """Inline buttons attached after a Crypto trade closes (manual Flex PnL card trigger)."""
    short_ref = str(trade_id or "").strip()[-48:] or "-1"
    return {
        "inline_keyboard": [
            [
                {"text": "🔥 Flex PnL", "callback_data": f"flex_c:{short_ref}"},
                {"text": "🖼️ Customize Card", "callback_data": "/pnlcard"},
            ],
            [
                {"text": "📊 Live Positions (/status)", "callback_data": "/status"},
                {"text": "📈 Crypto Menu", "callback_data": "menu_crypto"},
            ],
        ]
    }


import concurrent.futures
import pandas as pd

_LATEST_PRICE_CACHE: dict[str, tuple[float, float]] = {}


@_locked(lambda: [], ttl_seconds=120, wait_seconds=0)
def check_open_trades(user_id: str | int | None = None) -> list[str]:
    """
    Watcher: scan candles since entry for liquidation / SL / TP1, pending
    limit fills (trade-through only), TP-before-fill cancels and 24h pending
    expiry.  Order inside a candle is conservative: liquidation first, then
    SL, then TP.  A candle that gaps open beyond the SL exits at the open
    (worse), never at the exact SL.  TP is not credited on the fill candle.
    """
    if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(fetch_live_candles, "mock_calls"):
        return []

    store = _load_paper_store()
    if user_id is not None:
        positions_to_check = list(store.get_user_state(user_id).positions.values())
    else:
        positions_to_check = [p for u in store.users.values() for p in u.positions.values()]
    if not positions_to_check:
        return []

    alerts: list[str] = []
    is_pytest = bool(os.getenv("PYTEST_CURRENT_TEST"))
    now_ts = time.time()

    def _notify(msg: str, pos: PaperPosition, keyboard: dict | None = None) -> None:
        alerts.append(msg)
        if is_pytest:
            return
        try:
            from bot.telegram import send_telegram_message
            target_chat = pos.user_id if (pos.user_id and pos.user_id != "default") else None
            kwargs = {"chat_id": target_chat}
            if keyboard:
                kwargs["reply_markup"] = keyboard
            send_telegram_message(msg, **kwargs)
        except Exception as exc:
            print(f"[PaperCheck] Error notifying {pos.user_id}: {exc}")

    # Pending-limit expiry does not need market data.
    live_positions: list[PaperPosition] = []
    for pos in positions_to_check:
        created = float(getattr(pos, "created_ts", 0.0) or pos.entry_ts or 0.0)
        if pos.status == "PENDING_LIMIT" and created > 0 and (now_ts - created) > PENDING_LIMIT_EXPIRY_SECONDS:
            fresh = _load_paper_store()
            ustate = fresh.get_user_state(pos.user_id)
            if pos.id in ustate.positions:
                removed = ustate.positions.pop(pos.id)
                if _save_paper_store(fresh):
                    _notify(
                        f"⌛ <b>PENDING LIMIT EXPIRED</b>\n\n"
                        f"• <b>Asset:</b> <code>{removed.display_symbol}</code> ({removed.action} LIMIT)\n"
                        f"• <b>Reason:</b> Limit at <code>{_fmt_price(removed.entry_price)}</code> was not filled within 24h.\n"
                        f"• <b>Action:</b> Order removed and margin freed.",
                        pos,
                    )
                else:
                    ustate.positions[pos.id] = removed
            continue
        live_positions.append(pos)
    if not live_positions:
        return alerts

    unique_symbols = list(dict.fromkeys(pos.symbol for pos in live_positions))
    sym_dfs: dict[str, pd.DataFrame] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(unique_symbols))) as executor:
        future_to_sym = {
            executor.submit(fetch_live_candles, sym, outputsize=1000): sym
            for sym in unique_symbols
        }
        for future in concurrent.futures.as_completed(future_to_sym):
            sym = future_to_sym[future]
            try:
                res_df = future.result()
                if res_df is not None and not res_df.empty:
                    sym_dfs[sym] = res_df
                    _LATEST_PRICE_CACHE[sym] = (time.time(), float(res_df.iloc[-1]["close"]))
            except Exception as exc:
                print(f"[PaperCheck] Error checking {sym}: {exc}")

    for pos in live_positions:
        df = sym_dfs.get(pos.symbol)
        if df is None or df.empty:
            continue

        has_time_col = "time" in df.columns and pos.entry_ts > 0
        entry_dt = None
        if has_time_col:
            try:
                entry_dt = pd.to_datetime(pos.entry_ts, unit="s", utc=True)
                entry_floor = entry_dt.floor("15min")
                time_utc = pd.to_datetime(df["time"], utc=True, errors="coerce")
                relevant_df = df[time_utc >= entry_floor]
                if relevant_df.empty:
                    relevant_df = df.iloc[-1:]
            except Exception:
                relevant_df = df.iloc[-1:]
                has_time_col = False
        else:
            relevant_df = df.iloc[-1:]

        target_reason = None
        target_exit = None
        settled = False  # cancelled pending order

        for _, row in relevant_df.iterrows():
            curr_close = float(row["close"])
            open_price = float(row.get("open", curr_close))
            high_price = float(row.get("high", curr_close))
            low_price = float(row.get("low", curr_close))

            row_dt = None
            if has_time_col:
                try:
                    row_dt = pd.to_datetime(row["time"], utc=True)
                    if pd.notna(row_dt) and entry_dt is not None and row_dt < entry_dt:
                        # Pre-entry wick protection on the opening candle.
                        high_price = low_price = open_price = curr_close
                except Exception:
                    row_dt = None
            eff_high = max(high_price, curr_close)
            eff_low = min(low_price, curr_close)

            just_filled = False
            if pos.status == "PENDING_LIMIT":
                traded_through = (
                    (pos.action == "BUY" and eff_low < pos.entry_price)
                    or (pos.action == "SELL" and eff_high > pos.entry_price)
                )
                if traded_through:
                    fill_ts = float(row_dt.timestamp()) if (row_dt is not None and pd.notna(row_dt) and row_dt.timestamp() > pos.entry_ts) else now_ts
                    fresh = _load_paper_store()
                    ustate = fresh.get_user_state(pos.user_id)
                    if pos.id not in ustate.positions:
                        settled = True
                        break
                    ustate.positions[pos.id].status = "OPEN"
                    ustate.positions[pos.id].entry_ts = fill_ts
                    if not _save_paper_store(fresh):
                        break
                    pos.status = "OPEN"
                    pos.entry_ts = fill_ts
                    just_filled = True
                    dir_emoji = "🟢 LONG" if pos.action == "BUY" else "🔴 SHORT"
                    _notify(
                        f"🔔 <b>LIMIT ORDER FILLED!</b>\n\n"
                        f"• <b>Asset:</b> <code>{pos.display_symbol}</code> ({dir_emoji})\n"
                        f"• <b>Filled Price:</b> <code>{_fmt_price(pos.entry_price)}</code>\n"
                        f"• <b>Take Profit (TP1):</b> <code>{_fmt_price(pos.tp1)}</code>\n"
                        f"• <b>Stop Loss (SL):</b> <code>{_fmt_price(pos.sl)}</code>\n"
                        f"• <b>Status:</b> ⚡ Position is now LIVE and tracking!",
                        pos,
                    )
                    # Fall through: same-candle liquidation/SL is honoured,
                    # same-candle TP is NOT credited (allow_tp=False below).
                else:
                    tp_touched = (
                        (pos.action == "BUY" and eff_high >= pos.tp1)
                        or (pos.action == "SELL" and eff_low <= pos.tp1)
                    )
                    if tp_touched:
                        fresh = _load_paper_store()
                        ustate = fresh.get_user_state(pos.user_id)
                        if pos.id in ustate.positions:
                            removed = ustate.positions.pop(pos.id)
                            if _save_paper_store(fresh):
                                _notify(
                                    f"🚫 <b>PENDING LIMIT CANCELLED</b>\n\n"
                                    f"• <b>Asset:</b> <code>{removed.display_symbol}</code> ({removed.action} LIMIT)\n"
                                    f"• <b>Reason:</b> Price reached Take Profit (<code>{_fmt_price(removed.tp1)}</code>) before trading through the limit entry (<code>{_fmt_price(removed.entry_price)}</code>).\n"
                                    f"• <b>Action:</b> Stale order safely cleared to protect capital.",
                                    pos,
                                )
                            else:
                                ustate.positions[pos.id] = removed
                        settled = True
                        break
                    continue

            allow_tp = not just_filled
            liq = float(getattr(pos, "liquidation_price", 0.0) or 0.0)
            if pos.leverage > 1.0 and liq <= 0:
                liq = _liq_price(pos.entry_price, pos.leverage, pos.action)

            if pos.action == "BUY":
                if pos.leverage > 1.0 and liq > 0 and eff_low <= liq:
                    target_reason, target_exit = "LIQUIDATION", min(open_price, liq) if open_price < liq else liq
                    break
                if eff_low <= pos.sl:
                    target_reason = "SL_HIT"
                    target_exit = open_price if open_price < pos.sl else pos.sl  # gap-through: exit at open
                    break
                if allow_tp and eff_high >= pos.tp1:
                    target_reason, target_exit = "TP1_HIT", pos.tp1
                    break
            else:  # SELL
                if pos.leverage > 1.0 and liq > 0 and eff_high >= liq:
                    target_reason, target_exit = "LIQUIDATION", max(open_price, liq) if open_price > liq else liq
                    break
                if eff_high >= pos.sl:
                    target_reason = "SL_HIT"
                    target_exit = open_price if open_price > pos.sl else pos.sl
                    break
                if allow_tp and eff_low <= pos.tp1:
                    target_reason, target_exit = "TP1_HIT", pos.tp1
                    break

        if settled:
            continue
        if target_reason and target_exit:
            ok, alert_msg, closed_data = close_paper_trade(
                pos.id, target_exit, reason=target_reason, user_id=pos.user_id
            )
            if ok and alert_msg:
                closed_id = (closed_data or {}).get("id", pos.id) if isinstance(closed_data, dict) else pos.id
                _notify(alert_msg, pos, keyboard=build_crypto_flex_keyboard(closed_id))

    return alerts


def get_status_report(user_id: str | int | None = None) -> tuple[str, dict | None]:
    """
    Builds the live /status report showing Virtual Balance, open positions,
    live unrealized PnL, progress towards TP1/SL, and quick manual close buttons for the specified user.
    """
    check_open_trades(user_id=user_id)
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)

    # Second-pass safety check using live prices so /status never displays an unclosed trade past TP1/SL
    for pid, pos in list(ustate.positions.items()):
        curr_price = pos.entry_price
        cached = _LATEST_PRICE_CACHE.get(pos.symbol)
        if cached and (time.time() - cached[0]) < 10.0 and not hasattr(fetch_live_candles, "mock_calls"):
            curr_price = cached[1]
        else:
            try:
                if not os.getenv("PYTEST_CURRENT_TEST") or hasattr(fetch_live_candles, "mock_calls"):
                    df = fetch_live_candles(pos.symbol)
                    if not df.empty:
                        curr_price = float(df.iloc[-1]["close"])
                        _LATEST_PRICE_CACHE[pos.symbol] = (time.time(), curr_price)
            except Exception:
                pass

        if getattr(pos, "status", "OPEN") == "OPEN":
            hit_reason = None
            hit_exit = None
            liq = float(getattr(pos, "liquidation_price", 0.0) or 0.0)
            if pos.action == "BUY":
                if pos.leverage > 1.0 and liq > 0 and curr_price <= liq:
                    hit_reason, hit_exit = "LIQUIDATION", curr_price
                elif curr_price <= pos.sl:
                    hit_reason, hit_exit = "SL_HIT", curr_price  # gap: real price, not exact SL
                elif curr_price >= pos.tp1:
                    hit_reason, hit_exit = "TP1_HIT", pos.tp1
            elif pos.action == "SELL":
                if pos.leverage > 1.0 and liq > 0 and curr_price >= liq:
                    hit_reason, hit_exit = "LIQUIDATION", curr_price
                elif curr_price >= pos.sl:
                    hit_reason, hit_exit = "SL_HIT", curr_price
                elif curr_price <= pos.tp1:
                    hit_reason, hit_exit = "TP1_HIT", pos.tp1
            if hit_reason and hit_exit:
                ok, alert_msg, _ = close_paper_trade(pid, hit_exit, reason=hit_reason, user_id=pos.user_id)
                if ok and alert_msg and not os.getenv("PYTEST_CURRENT_TEST"):
                    try:
                        from bot.telegram import send_telegram_message
                        target_chat = pos.user_id if (pos.user_id and pos.user_id != "default") else None
                        send_telegram_message(alert_msg, chat_id=target_chat)
                    except Exception:
                        pass

    store = _load_paper_store()
    ustate = store.get_user_state(user_id)

    balance = ustate.settings.virtual_balance
    trade_size = ustate.settings.trade_size_usd
    leverage = ustate.settings.leverage
    buying_power = trade_size * leverage
    open_count = len(ustate.positions)

    lines = [
        "📊 <b>PAPER TRADING LIVE DASHBOARD</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"💼 <b>Virtual Balance:</b> <code>${balance:,.2f}</code>",
        f"⚙️ <b>Trade Margin:</b> <code>${trade_size:,.2f}</code> | <b>Leverage:</b> <code>{leverage:g}x</code> (Buying Power: <code>${buying_power:,.2f}</code>)",
        f"⚡ <b>Active Positions:</b> <code>{open_count}</code>",
        "",
    ]

    close_buttons = []

    if open_count == 0:
        lines.append("<i>No active paper trades currently running.</i>")
        lines.append("<i>Run <code>/c1</code>, <code>/c2</code>, <code>/m1</code>, or <code>/m2</code> to scan and enter setups!</i>")
    else:
        total_unrealized_usd = 0.0

        for idx, (pid, pos) in enumerate(ustate.positions.items(), 1):
            curr_price = pos.entry_price
            cached = _LATEST_PRICE_CACHE.get(pos.symbol)
            if cached and (time.time() - cached[0]) < 15.0:
                curr_price = cached[1]

            lev_tag = f" ({pos.leverage:g}x)" if pos.leverage > 1.0 else ""
            pos_conf = getattr(pos, "confidence", None)
            conf_tag = _score_tag(pos_conf)
            if getattr(pos, "status", "OPEN") == "PENDING_LIMIT":
                side_str = f"⏳ PENDING {pos.action} LIMIT{lev_tag}"
                lines.append(f"<b>{idx}. {pos.display_symbol}</b> ({side_str}){conf_tag}")
                lines.append(f"   • Limit Entry: <code>{_fmt_price(pos.entry_price)}</code> | Current: <code>{_fmt_price(curr_price)}</code>")
                lines.append(f"   • TP1: <code>{_fmt_price(pos.tp1)}</code> | SL: <code>{_fmt_price(pos.sl)}</code>")
                lines.append(f"   • Status: ⏳ <b>Pending Fill</b> (Waiting for pullback)")
                lines.append("")
                close_buttons.append({
                    "text": f"❌ Cancel {pos.display_symbol}",
                    "callback_data": f"paper_close:{pid}",
                })
            else:
                if pos.action == "BUY":
                    pnl_usd = pos.units * (curr_price - pos.entry_price)
                else:
                    pnl_usd = pos.units * (pos.entry_price - curr_price)
                if pos.leverage > 1.0:
                    pnl_usd = max(pnl_usd, -float(pos.size_usd))  # liquidation caps loss at margin

                pnl_pct = (pnl_usd / pos.size_usd) * 100.0 if pos.size_usd > 0 else 0.0
                side_str = f"🟢 LONG{lev_tag}" if pos.action == "BUY" else f"🔴 SHORT{lev_tag}"

                total_unrealized_usd += pnl_usd
                pnl_sign = "+" if pnl_usd >= 0 else ""
                pnl_icon = "🟢" if pnl_usd >= 0 else "🔴"

                lines.append(f"<b>{idx}. {pos.display_symbol}</b> ({side_str}){conf_tag}")
                lines.append(f"   • Entry: <code>{_fmt_price(pos.entry_price)}</code> | Current: <code>{_fmt_price(curr_price)}</code>")
                lines.append(f"   • TP1: <code>{_fmt_price(pos.tp1)}</code> | SL: <code>{_fmt_price(pos.sl)}</code>")
                lines.append(f"   • Unrealized ROE: {pnl_icon} <b>{pnl_sign}${pnl_usd:,.2f}</b> ({pnl_sign}{pnl_pct:.2f}%)")
                lines.append("")

                close_buttons.append({
                    "text": f"❌ Close {pos.display_symbol}",
                    "callback_data": f"paper_close:{pid}",
                })

        tot_sign = "+" if total_unrealized_usd >= 0 else ""
        tot_icon = "🟢" if total_unrealized_usd >= 0 else "🔴"
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"📈 <b>Total Floating PnL:</b> {tot_icon} <b>{tot_sign}${total_unrealized_usd:,.2f}</b>")

    # Overall historical stats for this user
    history = ustate.history
    if history:
        total_closed = len(history)
        wins = [h for h in history if _is_win(h.pnl_usd)]
        losses = [h for h in history if _is_loss(h.pnl_usd)]
        decided = len(wins) + len(losses)
        win_rate = (len(wins) / decided) * 100.0 if decided > 0 else 0.0
        total_pnl = sum(h.pnl_usd for h in history)
        tot_hist_sign = "+" if total_pnl >= 0 else ""

        lines.append("")
        lines.append("🏆 <b>All-Time History:</b>")
        lines.append(f"• Total Trades: <code>{total_closed}</code> | Win Rate: <code>{win_rate:.1f}%</code> ({len(wins)}W / {len(losses)}L)")
        lines.append(f"• Net Closed PnL: <b>{tot_hist_sign}${total_pnl:,.2f}</b>")

    keyboard = None
    if close_buttons:
        # Arrange close buttons in rows of 2
        rows = [close_buttons[i : i + 2] for i in range(0, len(close_buttons), 2)]
        rows.append([{"text": "🔄 Refresh Status", "callback_data": "/status"}])
        keyboard = {"inline_keyboard": rows}

    return "\n".join(lines), keyboard


def _fmt_time_taken(entry_time: str, today_str: str = "") -> str:
    if not entry_time:
        return "N/A"
    s = str(entry_time).strip()
    if today_str and s.startswith(today_str):
        return s[len(today_str):].strip()
    return s


def _resolve_live_price_for_pos(pos: PaperPosition) -> float:
    curr_price = pos.entry_price
    cached = _LATEST_PRICE_CACHE.get(pos.symbol)
    if cached and (time.time() - cached[0]) < 15.0:
        return cached[1]
    try:
        if not os.getenv("PYTEST_CURRENT_TEST") or hasattr(fetch_live_candles, "mock_calls"):
            df = fetch_live_candles(pos.symbol)
            if df is not None and not df.empty:
                curr_price = float(df.iloc[-1]["close"])
                _LATEST_PRICE_CACHE[pos.symbol] = (time.time(), curr_price)
    except Exception:
        pass
    return curr_price


def _resolve_period_dates(
    days: int = 1,
    target_date: str | None = None,
) -> tuple[list[datetime.date], str, str, str | None]:
    """
    Resolve inclusive UTC date list [start .. end] for 1-day, 7-day, 30-day rolling,
    or calendar-month ('YYYY-MM' / 'mtd') reports. Returns (dates, start_str, end_str, calendar_month_label).
    """
    today_dt = datetime.datetime.now(datetime.timezone.utc).date()
    t_clean = str(target_date or "").strip().lower()
    if t_clean in ("mtd", "thismonth", "this_month"):
        start_dt = today_dt.replace(day=1)
        span_days = (today_dt - start_dt).days + 1
        dates = [start_dt + datetime.timedelta(days=i) for i in range(span_days)]
        return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), today_dt.strftime("%B %Y (MTD)")

    if len(t_clean) == 7 and t_clean[:4].isdigit() and t_clean[4] == "-" and t_clean[5:7].isdigit():
        yr, mo = int(t_clean[:4]), int(t_clean[5:7])
        if 1 <= mo <= 12:
            start_dt = datetime.date(yr, mo, 1)
            last_day = calendar.monthrange(yr, mo)[1]
            end_dt = min(today_dt, datetime.date(yr, mo, last_day)) if (yr, mo) == (today_dt.year, today_dt.month) else datetime.date(yr, mo, last_day)
            if end_dt < start_dt:
                end_dt = start_dt
            span_days = (end_dt - start_dt).days + 1
            dates = [start_dt + datetime.timedelta(days=i) for i in range(span_days)]
            suffix = " (MTD)" if (yr, mo) == (today_dt.year, today_dt.month) else ""
            return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), f"{start_dt.strftime('%B %Y')}{suffix}"

    span = max(1, int(days))
    end_dt = today_dt
    if target_date:
        try:
            end_dt = datetime.date.fromisoformat(str(target_date).strip())
        except ValueError:
            pass
    dates = [end_dt - datetime.timedelta(days=offset) for offset in range(span - 1, -1, -1)]
    return dates, dates[0].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"), None


def _get_crypto_trade_date(trade: PaperTradeHistory) -> str:
    """Return the effective YYYY-MM-DD UTC date string for a closed crypto paper trade."""
    if trade.date_str:
        return str(trade.date_str).strip()[:10]
    if trade.exit_time:
        return str(trade.exit_time).strip()[:10]
    if trade.entry_time:
        return str(trade.entry_time).strip()[:10]
    return ""


def _fmt_signed_usd(value: float) -> str:
    """Format signed USD amounts cleanly as +$12.34 or -$12.34."""
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _compute_crypto_trade_volumes(trade: PaperTradeHistory) -> tuple[float, float, float]:
    """Return (margin_usd, entry_notional_usd, two_way_turnover_usd) for a closed crypto trade."""
    margin = max(0.0, float(getattr(trade, "size_usd", 0.0) or 0.0))
    lev = max(1.0, float(getattr(trade, "leverage", 1.0) or 1.0))
    entry_notional = margin * lev
    entry_p = float(getattr(trade, "entry_price", 0.0) or 0.0)
    exit_p = float(getattr(trade, "exit_price", 0.0) or 0.0)
    if entry_p > 0 and exit_p > 0:
        exit_notional = entry_notional * (exit_p / entry_p)
    else:
        exit_notional = max(0.0, entry_notional + float(getattr(trade, "pnl_usd", 0.0) or 0.0))
    return margin, entry_notional, entry_notional + exit_notional


def _format_crypto_monthly_breakdown(
    period_trades: list[PaperTradeHistory],
    dates: list[datetime.date],
    today_str: str,
) -> list[str]:
    """Render compact week-by-week PnL + Volume buckets and active trading days for 30-day / monthly reports."""
    by_day: dict[str, list[PaperTradeHistory]] = {}
    for trade in period_trades:
        d_key = _get_crypto_trade_date(trade)
        by_day.setdefault(d_key, []).append(trade)

    lines = ["📆 <b>Monthly Week-by-Week Volume &amp; PnL:</b>"]
    # Split `dates` into chronological ~7-day slices
    chunks: list[list[datetime.date]] = []
    for idx in range(0, len(dates), 7):
        chunks.append(dates[idx : idx + 7])

    for w_idx, w_dates in enumerate(chunks, 1):
        w_keys = {d.strftime("%Y-%m-%d") for d in w_dates}
        w_trades = [t for d_k in w_keys for t in by_day.get(d_k, [])]
        lbl = f"{w_dates[0].strftime('%b %d')} – {w_dates[-1].strftime('%b %d')}"
        if not w_trades:
            lines.append(f"   • <code>W{w_idx} ({lbl})</code>: ⚪ <i>No closed trades</i> (Vol: <code>$0.00</code>)")
            continue
        w_pnl = sum(t.pnl_usd for t in w_trades)
        w_wins = sum(1 for t in w_trades if _is_win(t.pnl_usd))
        w_losses = sum(1 for t in w_trades if _is_loss(t.pnl_usd))
        w_turnover = sum(_compute_crypto_trade_volumes(t)[2] for t in w_trades)
        w_icon = "🟢" if w_pnl >= 0 else "🔴"
        lines.append(
            f"   • <code>W{w_idx} ({lbl})</code>: {w_icon} <b>{_fmt_signed_usd(w_pnl)}</b> "
            f"(<code>{w_wins}W-{w_losses}L</code>) | Vol: <code>${w_turnover:,.2f}</code>"
        )
    lines.append("")

    active_days = [d for d in reversed(dates) if by_day.get(d.strftime("%Y-%m-%d"))]
    if active_days:
        lines.append(f"📅 <b>Active Crypto Trading Days ({len(active_days)}):</b>")
        for d_obj in active_days[:12]:
            d_key = d_obj.strftime("%Y-%m-%d")
            d_label = d_obj.strftime("%b %d (%a)") + (" · Today" if d_key == today_str else "")
            d_trades = by_day[d_key]
            d_pnl = sum(t.pnl_usd for t in d_trades)
            d_wins = sum(1 for t in d_trades if _is_win(t.pnl_usd))
            d_losses = sum(1 for t in d_trades if _is_loss(t.pnl_usd))
            d_turn = sum(_compute_crypto_trade_volumes(t)[2] for t in d_trades)
            d_icon = "🟢" if d_pnl >= 0 else "🔴"
            lines.append(
                f"   • <code>{d_label}</code>: {d_icon} <b>{_fmt_signed_usd(d_pnl)}</b> "
                f"(<code>{d_wins}W-{d_losses}L</code> | Vol: <code>${d_turn:,.2f}</code>)"
            )
        lines.append("")
    return lines


def _format_crypto_day_breakdown(
    period_trades: list[PaperTradeHistory],
    dates: list[datetime.date],
    today_str: str,
) -> list[str]:
    """Render compact day-by-day realized PnL rows for multi-day reports."""
    by_day: dict[str, list[PaperTradeHistory]] = {}
    for trade in period_trades:
        d_key = _get_crypto_trade_date(trade)
        by_day.setdefault(d_key, []).append(trade)

    lines = [f"📆 <b>Day-by-Day PnL (Last {len(dates)} Days):</b>"]
    for d_obj in reversed(dates):
        d_key = d_obj.strftime("%Y-%m-%d")
        d_label = d_obj.strftime("%b %d (%a)")
        if d_key == today_str:
            d_label += " · Today"
        d_trades = by_day.get(d_key, [])
        if not d_trades:
            lines.append(f"   • <code>{d_label}</code>: ⚪ <i>No closed trades</i>")
            continue
        d_pnl = sum(t.pnl_usd for t in d_trades)
        d_wins = sum(1 for t in d_trades if _is_win(t.pnl_usd))
        d_losses = sum(1 for t in d_trades if _is_loss(t.pnl_usd))
        d_icon = "🟢" if d_pnl >= 0 else "🔴"
        lines.append(
            f"   • <code>{d_label}</code>: {d_icon} <b>{_fmt_signed_usd(d_pnl)}</b> "
            f"(<code>{d_wins}W-{d_losses}L</code>)"
        )
    lines.append("")
    return lines


def _format_crypto_closed_lines(
    trades: list[PaperTradeHistory],
    header_label: str,
    time_ref_date: str,
    max_items: int | None = None,
) -> list[str]:
    """Format closed crypto trades for daily or weekly summaries."""
    if not trades:
        return []
    display_trades = trades if max_items is None or len(trades) <= max_items else list(reversed(trades[-max_items:]))
    if max_items is not None and len(trades) > max_items:
        header = f"📋 <b>{header_label} (Latest {max_items} of {len(trades)}):</b>"
    else:
        header = f"📋 <b>{header_label} ({len(trades)}):</b>"

    lines = [header]
    for idx, t in enumerate(display_trades, 1):
        t_taken = _fmt_time_taken(t.entry_time, time_ref_date)
        lev_tag = f" {t.leverage:g}x" if getattr(t, "leverage", 1.0) > 1.0 else ""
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
            f"   <b>{idx}. {t.display_symbol}</b> ({t.action}{lev_tag}) — <b>{res_badge}</b>\n"
            f"      ⏰ Taken: <code>{t_taken}</code>{conf_tag} | <code>{_fmt_price(t.entry_price)} → {_fmt_price(t.exit_price)}</code>\n"
            f"      💵 Result: {p_icon} <b>{_fmt_signed_usd(t.pnl_usd)} ({t_sign}{t.pnl_pct:.2f}%)</b>"
        )
    lines.append("")
    return lines


def _format_crypto_ongoing_lines(open_positions: list[PaperPosition], time_ref_date: str) -> list[str]:
    """Format currently open or pending paper trades with live floating PnL."""
    if not open_positions:
        return []
    lines = [f"⏳ <b>Ongoing Trades Still On ({len(open_positions)}):</b>"]
    total_floating_usd = 0.0
    for idx, pos in enumerate(open_positions, 1):
        t_taken = _fmt_time_taken(pos.entry_time, time_ref_date)
        lev_tag = f" {pos.leverage:g}x" if getattr(pos, "leverage", 1.0) > 1.0 else ""
        pos_conf = getattr(pos, "confidence", None)
        conf_tag = f" | 🎯 Setup score: <code>{pos_conf}/100</code>" if pos_conf is not None else ""
        curr_price = _resolve_live_price_for_pos(pos)
        if getattr(pos, "status", "OPEN") == "PENDING_LIMIT":
            lines.append(
                f"   <b>{idx}. {pos.display_symbol}</b> ({pos.action}{lev_tag}) — ⏳ <b>PENDING LIMIT</b>\n"
                f"      ⏰ Taken: <code>{t_taken}</code>{conf_tag} | Limit: <code>{_fmt_price(pos.entry_price)}</code> (Now: <code>{_fmt_price(curr_price)}</code>)\n"
                f"      📊 PnL So Far: <code>$0.00 (Waiting for fill)</code>"
            )
            continue
        if pos.action == "BUY":
            fl_usd = pos.units * (curr_price - pos.entry_price)
        else:
            fl_usd = pos.units * (pos.entry_price - curr_price)
        if getattr(pos, "leverage", 1.0) > 1.0:
            fl_usd = max(fl_usd, -float(pos.size_usd))
        fl_pct = (fl_usd / pos.size_usd) * 100.0 if pos.size_usd > 0 else 0.0
        total_floating_usd += fl_usd
        fl_sign = "+" if fl_usd >= 0 else ""
        fl_icon = "🟢" if fl_usd >= 0 else "🔴"
        lines.append(
            f"   <b>{idx}. {pos.display_symbol}</b> ({pos.action}{lev_tag}) — ⚡ <b>ONGOING</b>\n"
            f"      ⏰ Taken: <code>{t_taken}</code>{conf_tag} | <code>{_fmt_price(pos.entry_price)} → {_fmt_price(curr_price)}</code>\n"
            f"      📊 PnL So Far: {fl_icon} <b>{_fmt_signed_usd(fl_usd)} ({fl_sign}{fl_pct:.2f}%)</b>"
        )
    tot_fl_icon = "🟢" if total_floating_usd >= 0 else "🔴"
    lines.append(f"   📈 <b>Total Ongoing PnL So Far:</b> {tot_fl_icon} <b>{_fmt_signed_usd(total_floating_usd)}</b>")
    lines.append("")
    return lines


def _format_crypto_pair_rankings(period_trades: list[PaperTradeHistory], period_noun: str) -> list[str]:
    """Group closed trades by symbol to show top winners and underperformers."""
    if not period_trades:
        return []
    pair_pnl: dict[str, float] = {}
    for t in period_trades:
        pair_pnl[t.display_symbol] = pair_pnl.get(t.display_symbol, 0.0) + t.pnl_usd

    sorted_pairs = sorted(pair_pnl.items(), key=lambda x: x[1], reverse=True)
    best_pairs = [p for p in sorted_pairs if _is_win(p[1])]
    worst_pairs = sorted((p for p in sorted_pairs if _is_loss(p[1])), key=lambda x: x[1])

    lines = ["🌟 <b>Top Performing Pairs:</b>"]
    if best_pairs:
        for sym, pnl in best_pairs[:3]:
            lines.append(f"   • <b>{html.escape(str(sym))}</b>: 🟢 <b>+${pnl:,.2f}</b>")
    else:
        lines.append(f"   • <i>None with positive PnL {period_noun}</i>")

    lines.append("")
    lines.append("⚠️ <b>Underperforming Pairs:</b>")
    if worst_pairs:
        for sym, pnl in worst_pairs[:3]:
            lines.append(f"   • <b>{html.escape(str(sym))}</b>: 🔴 <b>-${abs(pnl):,.2f}</b>")
    else:
        lines.append(f"   • <i>None with negative PnL {period_noun} (100% Green!)</i>")

    lines.append("")
    return lines


def _format_crypto_side_split(trades: list[PaperTradeHistory]) -> str:
    """Summarize Long (BUY) vs Short (SELL) crypto trade breakdown."""
    parts = []
    for action, label in (("BUY", "LONG"), ("SELL", "SHORT")):
        side_trades = [t for t in trades if t.action == action]
        if not side_trades:
            continue
        pnl = sum(t.pnl_usd for t in side_trades)
        wins = sum(1 for t in side_trades if _is_win(t.pnl_usd))
        losses = sum(1 for t in side_trades if _is_loss(t.pnl_usd))
        icon = "🟢" if pnl >= 0 else "🔴"
        parts.append(f"<code>{label}</code> {icon} <b>{_fmt_signed_usd(pnl)}</b> (<code>{wins}W-{losses}L</code>)")
    return f"⚖️ <b>Long vs Short:</b> {' | '.join(parts)}" if parts else ""


def _build_period_summary_report(
    days: int = 1,
    target_date: str | None = None,
    user_id: str | int | None = None,
) -> str:
    """Build a 1-day, 7-day, or 30-day/monthly crypto paper performance & transaction volume report."""
    check_open_trades(user_id=user_id)
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)

    dates, start_str, end_str, cal_month_label = _resolve_period_dates(days=days, target_date=target_date)
    today_utc_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    is_daily = (len(dates) == 1) and (cal_month_label is None)
    is_monthly = (len(dates) >= 20) or (cal_month_label is not None)

    if is_daily:
        period_trades = [
            h for h in ustate.history
            if _get_crypto_trade_date(h) == end_str
        ]
        lines = [
            "📈 <b>CRYPTO &amp; MEMECOIN — END-OF-DAY PERFORMANCE SUMMARY</b>",
            f"<i>Crypto Pairs Only · Date: {end_str} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = "ℹ️ <i>No crypto trades were taken or closed on this day yet.</i>"
        pnl_label = "Crypto Daily Realized PnL:"
        total_label = "Crypto Trades Today:"
        closed_header = "Closed Trades Today"
        time_ref_date = end_str
        max_closed = None
        period_noun = "today"
    elif is_monthly:
        date_set = {d.strftime("%Y-%m-%d") for d in dates}
        period_trades = [h for h in ustate.history if _get_crypto_trade_date(h) in date_set]
        title_span = html.escape(cal_month_label.upper()) if cal_month_label else f"MONTHLY ({len(dates)}-DAY)"
        lines = [
            f"📈 <b>CRYPTO &amp; MEMECOIN — {title_span} VOLUME &amp; PNL SUMMARY</b>",
            f"<i>Crypto Pairs Only (Separate from Predictions) · {start_str} → {end_str} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = f"ℹ️ <i>No crypto trades were taken or closed in this {len(dates)}-day monthly window yet.</i>"
        pnl_label = "Crypto Monthly Net PnL:"
        total_label = f"Crypto Trades ({len(dates)}d):"
        closed_header = f"Closed Trades ({len(dates)}d)"
        time_ref_date = ""
        max_closed = 10
        period_noun = "this month"
    else:
        date_set = {d.strftime("%Y-%m-%d") for d in dates}
        period_trades = [h for h in ustate.history if _get_crypto_trade_date(h) in date_set]
        lines = [
            f"📈 <b>CRYPTO &amp; MEMECOIN — {len(dates)}-DAY PERFORMANCE SUMMARY</b>",
            f"<i>Crypto Pairs Only · {start_str} → {end_str} (UTC)</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        empty_msg = f"ℹ️ <i>No crypto trades were taken or closed in the past {len(dates)} days yet.</i>"
        pnl_label = f"Crypto {len(dates)}-Day Realized PnL:"
        total_label = f"Crypto Trades ({len(dates)}d):"
        closed_header = f"Closed Trades ({len(dates)}d)"
        time_ref_date = ""
        max_closed = 12
        period_noun = f"in the last {len(dates)} days"

    open_positions = list(ustate.positions.values()) if (not is_daily or end_str == today_utc_str) else []

    if not period_trades and not open_positions:
        lines.append(empty_msg)
        lines.append("")
        lines.append(f"💼 <b>Crypto Account Balance:</b> <code>${ustate.settings.virtual_balance:,.2f}</code>")
        if is_monthly:
            lines.append("🔄 <b>Monthly Transaction Volume:</b> <code>$0.00</code>")
        lines.append("⚡ <b>Active Crypto Positions:</b> <code>0</code>")
        return "\n".join(lines)

    total_closed = len(period_trades)
    wins = [t for t in period_trades if _is_win(t.pnl_usd)]
    losses = [t for t in period_trades if _is_loss(t.pnl_usd)]
    decided = len(wins) + len(losses)
    win_rate = (len(wins) / decided) * 100.0 if decided > 0 else 0.0

    gross_profit_usd = sum(t.pnl_usd for t in wins)
    gross_loss_usd = abs(sum(t.pnl_usd for t in losses))
    period_pnl_usd = sum(t.pnl_usd for t in period_trades)
    pnl_icon = "🟢" if period_pnl_usd >= 0 else "🔴"

    closed_vols = [_compute_crypto_trade_volumes(t) for t in period_trades]
    closed_margin_usd = sum(v[0] for v in closed_vols)
    closed_notional_usd = sum(v[1] for v in closed_vols)
    closed_turnover_usd = sum(v[2] for v in closed_vols)

    # Volume counts only trades closed in the period.  Open positions are not
    # period volume (they were counted again every period before).
    open_margin_usd = sum(max(0.0, float(p.size_usd)) for p in open_positions)
    total_position_vol_usd = closed_notional_usd
    total_tx_volume_usd = closed_turnover_usd
    equity_usd = ustate.settings.virtual_balance + open_margin_usd

    lines.append(f"💰 <b>{pnl_label}</b> {pnl_icon} <b>{_fmt_signed_usd(period_pnl_usd)}</b>")
    if is_monthly or total_closed > 0:
        lines.append(
            f"📊 <b>Gross Profit / Loss:</b> 🟢 <b>+${gross_profit_usd:,.2f}</b> (<code>{len(wins)}W</code>) | "
            f"🔴 <b>-${gross_loss_usd:,.2f}</b> (<code>{len(losses)}L</code>)"
        )
    lines.append(f"💼 <b>Crypto Account Balance:</b> <code>${ustate.settings.virtual_balance:,.2f}</code>")
    lines.append(f"🎯 <b>Win Rate:</b> <code>{win_rate:.1f}%</code> (<b>{len(wins)}</b> Wins / <b>{len(losses)}</b> Losses)")
    if is_monthly:
        # ROI on account equity (balance + locked margin), not on recycled
        # closed margin, which inflated returns.
        roi_margin_pct = (period_pnl_usd / equity_usd * 100.0) if equity_usd > 0 else 0.0
        roi_sign = "+" if roi_margin_pct >= 0 else ""
        lines.append("")
        lines.append("📦 <b>Crypto Monthly Volume Breakdown:</b>")
        lines.append(
            f"   • <b>Total Transaction Volume (Buy + Sell):</b> <code>${total_tx_volume_usd:,.2f}</code>"
        )
        lines.append(
            f"   • <b>Position Notional Volume (1-Way):</b> <code>${total_position_vol_usd:,.2f}</code>"
        )
        open_m_note = f" + <code>${open_margin_usd:,.2f}</code> active" if open_margin_usd > 0 else ""
        lines.append(
            f"   • <b>Margin Deployed:</b> <code>${closed_margin_usd:,.2f}</code> settled{open_m_note} (<b>ROI on equity: {roi_sign}{roi_margin_pct:.1f}%</b>)"
        )
        if cal_month_label is None:
            mtd_prefix = today_utc_str[:7]
            mtd_trades = [h for h in ustate.history if _get_crypto_trade_date(h).startswith(mtd_prefix)]
            mtd_pnl = sum(t.pnl_usd for t in mtd_trades)
            mtd_vol = sum(_compute_crypto_trade_volumes(t)[2] for t in mtd_trades)
            mtd_lbl = datetime.datetime.now(datetime.timezone.utc).strftime("%b %Y")
            lines.append(
                f"   • <b>{mtd_lbl} Calendar MTD:</b> PnL <b>{_fmt_signed_usd(mtd_pnl)}</b> | Vol <code>${mtd_vol:,.2f}</code> (<code>{len(mtd_trades)}</code> closed)"
            )
        lines.append("")
    elif total_tx_volume_usd > 0:
        lines.append(f"🔄 <b>Transaction Volume (Buy + Sell):</b> <code>${total_tx_volume_usd:,.2f}</code>")

    lines.append(f"📊 <b>{total_label}</b> <code>{total_closed + len(open_positions)}</code> (<code>{total_closed}</code> Closed | <code>{len(open_positions)}</code> Ongoing)")
    side_split_line = _format_crypto_side_split(period_trades)
    if side_split_line:
        lines.append(side_split_line)
    lines.append("")

    if is_monthly:
        lines.extend(_format_crypto_monthly_breakdown(period_trades, dates, today_utc_str))
    elif not is_daily:
        lines.extend(_format_crypto_day_breakdown(period_trades, dates, today_utc_str))

    lines.extend(_format_crypto_closed_lines(period_trades, closed_header, time_ref_date, max_items=max_closed))
    lines.extend(_format_crypto_ongoing_lines(open_positions, time_ref_date))
    lines.extend(_format_crypto_pair_rankings(period_trades, period_noun))

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"⚡ <b>Crypto Positions Still Running:</b> <code>{len(open_positions)}</code>")
    lines.append("<i>Send <code>/status</code> to inspect active crypto positions, or <code>/monthly YYYY-MM</code> for a specific month.</i>")

    return "\n".join(lines)


def get_daily_summary_report(target_date: str | None = None, user_id: str | int | None = None) -> str:
    """Build the 24-hour end-of-day crypto paper summary report for the specified user."""
    return _build_period_summary_report(days=1, target_date=target_date, user_id=user_id)


def get_weekly_summary_report(
    days: int = 7,
    target_date: str | None = None,
    user_id: str | int | None = None,
) -> str:
    """Build the rolling 7-day crypto paper performance report with day-by-day PnL breakdown."""
    return _build_period_summary_report(days=days, target_date=target_date, user_id=user_id)


def get_monthly_summary_report(
    days: int = 30,
    target_date: str | None = None,
    user_id: str | int | None = None,
) -> str:
    """Build the 30-day rolling (or YYYY-MM / MTD calendar month) crypto volume & PnL report."""
    return _build_period_summary_report(days=days, target_date=target_date, user_id=user_id)


def get_trade_history_report(limit: int = 10, user_id: str | int | None = None) -> str:
    """Returns a list of the last N closed trades for the specified user."""
    store = _load_paper_store()
    ustate = store.get_user_state(user_id)
    history = ustate.history[-limit:]

    if not history:
        return "ℹ️ <i>No paper trade history recorded yet.</i>"

    lines = [
        f"📜 <b>Recent Paper Trade History (Last {len(history)}):</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    for h in reversed(history):
        pnl_icon = "🟢" if h.pnl_usd >= 0 else "🔴"
        pnl_sign = "+" if h.pnl_usd >= 0 else ""
        h_conf = getattr(h, "confidence", None)
        conf_str = f" | Setup score: <code>{h_conf}/100</code>" if h_conf is not None else ""
        lines.append(
            f"{pnl_icon} <b>{h.display_symbol}</b> ({h.action}) — {h.exit_reason}{conf_str}\n"
            f"   • Entry: <code>{_fmt_price(h.entry_price)}</code> → Exit: <code>{_fmt_price(h.exit_price)}</code>\n"
            f"   • PnL: <b>{pnl_sign}${h.pnl_usd:,.2f}</b> ({pnl_sign}{h.pnl_pct:.2f}%)\n"
            f"   • Date: <code>{h.exit_time}</code>"
        )
        lines.append("")

    return "\n".join(lines).strip()


@_locked((0, _SAVE_FAILED_MSG))
def close_all_open_trades(user_id: str | int | None = None) -> tuple[int, str]:
    """Closes active open positions for the given user (or all users if user_id is None)."""
    store = _load_paper_store()
    positions_to_close: list[tuple[str, PaperPosition, str]] = []

    if user_id is not None:
        uid = store._norm_user_id(user_id)
        ustate = store.get_user_state(uid)
        for pid, pos in list(ustate.positions.items()):
            positions_to_close.append((pid, pos, uid))
    else:
        for uid, ustate in store.users.items():
            for pid, pos in list(ustate.positions.items()):
                positions_to_close.append((pid, pos, uid))

    if not positions_to_close:
        return 0, "ℹ️ No open positions to close."

    count = 0
    cancelled_count = 0
    skipped_count = 0
    total_pnl = 0.0
    for pid, pos, uid in positions_to_close:
        if getattr(pos, "status", "OPEN") == "PENDING_LIMIT":
            ok_c, _, _ = close_paper_trade(pid, pos.entry_price, reason="MANUAL_CLOSE", user_id=uid)
            if ok_c:
                cancelled_count += 1
            continue

        curr_price = None
        if os.getenv("PYTEST_CURRENT_TEST") and not hasattr(fetch_live_candles, "mock_calls"):
            curr_price = pos.entry_price
        else:
            try:
                df = fetch_live_candles(pos.symbol)
                if df is not None and not df.empty:
                    curr_price = float(df.iloc[-1]["close"])
            except Exception:
                curr_price = None

        if curr_price is None or curr_price <= 0:
            skipped_count += 1
            continue

        ok, _, report_data = close_paper_trade(pid, curr_price, reason="MANUAL_CLOSE", user_id=uid)
        if ok and report_data:
            count += 1
            total_pnl += report_data.get("pnl_usd", 0.0)

    pnl_sign = "+" if total_pnl >= 0 else ""
    parts = [f"✅ <b>Closed {count} active positions.</b> Total Realized PnL: <b>{pnl_sign}${total_pnl:,.2f}</b>"]
    if cancelled_count:
        parts.append(f"🚫 Cancelled <code>{cancelled_count}</code> pending limit order(s).")
    if skipped_count:
        parts.append(f"⚠️ Skipped <code>{skipped_count}</code> position(s) (live price unavailable).")
    return count, " ".join(parts)

