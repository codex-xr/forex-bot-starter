import concurrent.futures
import html as _html_escape_mod
import inspect
import json
import math
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.access_control import get_crypto_signal_recipients
from bot.market_data import fetch_live_candles
from bot.session_bot import ALL_WATCHLIST
from bot.signal_engine import analyze_setup
from bot.symbols import DISPLAY_NAMES, normalize_symbol
from bot.telegram import send_telegram_message
from bot.web_security import (
    acquire_redis_lock_token,
    extend_redis_lock_token,
    release_redis_lock_token,
)

# Short claim held only while a signal is being sent; extended to the full
# cooldown only after confirmed delivery. If the process dies mid-send the
# symbol frees in minutes instead of being silenced for the whole cooldown.
CLAIM_LOCK_TTL_SECONDS = 180
# Hard budget for one scan sweep so a slow venue cannot blow the serverless
# time limit and die before the best candidate is sent.
SCAN_DEADLINE_SECONDS = 40.0
# Full scans run at most this often (matches the 5-minute cron poke).
DEFAULT_CRON_INTERVAL_SECONDS = 300

# Dual-timeframe signal types. Every scan evaluates 1H and 4H; a symbol
# qualifying same-direction on both is one CONFLUENCE signal, not two pings.
SIGNAL_1H = "1H"
SIGNAL_4H = "4H"
SIGNAL_CONFLUENCE = "CONFLUENCE"
SIGNAL_TYPES = (SIGNAL_1H, SIGNAL_4H, SIGNAL_CONFLUENCE)
# Lower wins when several candidates qualify in one scan.
_SIGNAL_PRIORITY = {SIGNAL_CONFLUENCE: 0, SIGNAL_4H: 1, SIGNAL_1H: 2}
_SIGNAL_LABELS = {
    SIGNAL_1H: "🕐 1H SIGNAL",
    SIGNAL_4H: "🕓 4H SIGNAL",
    SIGNAL_CONFLUENCE: "🔥 1H + 4H CONFLUENCE",
}
_SIGNAL_SIZING = {
    SIGNAL_1H: "Sizing hint: half size (1H only — faster, less proven).",
    SIGNAL_4H: "Sizing hint: normal size (4H setup).",
    SIGNAL_CONFLUENCE: "Sizing hint: full size (both timeframes agree — strongest type).",
}
# 1H cooldown is fixed at 1h; 4H/confluence use cooldown_seconds (4h default).
COOLDOWN_1H_SECONDS = 3600
# Direction-asymmetric bar (2020-2026 backtest): BUY signals lost money
# below 90 while SELL carried the edge, so AutoPilot BUYs need >=90;
# SELLs keep the base min_confidence (80). Manual scans are unaffected.
BUY_MIN_CONFIDENCE = 90


@dataclass(frozen=True)
class SignalCandidate:
    """One qualified AutoPilot signal of a given timeframe type.

    ``report`` carries the levels that go on the card: the 4H report for
    4H and CONFLUENCE signals, the 1H report for 1H-only signals.
    """
    symbol: str
    signal_type: str
    report: object
    report_1h: object | None = None
    report_4h: object | None = None

    @property
    def action(self) -> str:
        return self.report.action

    @property
    def score(self) -> int:
        # Confluence ranks by its weaker leg: both must be strong.
        if self.signal_type == SIGNAL_CONFLUENCE and self.report_1h and self.report_4h:
            return min(self.report_1h.confidence, self.report_4h.confidence)
        return self.report.confidence


def _cron_interval_seconds() -> int:
    try:
        # Cap at 300s: a stale env value (old 1200s default) must not
        # reintroduce the 20-minute blind spot between 5-minute pokes.
        return min(300, max(60, int(os.getenv("AUTOPILOT_CRON_INTERVAL_SEC", "") or DEFAULT_CRON_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        return DEFAULT_CRON_INTERVAL_SECONDS

REDIS_AUTOPILOT_KEY = "autopilot_store_data"
_SIGNAL_SNAPSHOTS: dict[str, dict] = {}


def _normalize_schedule_mode(mode: str | None) -> str:
    m = (mode or "").strip().lower()
    if m in ("golden", "golden_wat", "wat", "hours", "best"):
        return "golden_wat"
    return "24/7"


def record_signal_snapshot(
    symbol: str,
    action: str,
    entry: float | None,
    tp1: float | None = None,
    sl: float | None = None,
    confidence: int | None = None,
    timeframe: str | None = None,
) -> None:
    """Stores the original signal price and timestamp so late 1-tap Enter clicks can warn against chasing."""
    if entry is None or entry <= 0 or action not in ("BUY", "SELL"):
        return
    norm_sym = normalize_symbol(symbol)
    key = f"{norm_sym}_{action}"
    snap = {
        "entry": float(entry),
        "tp1": float(tp1) if tp1 else None,
        "sl": float(sl) if sl else None,
        "confidence": confidence,
        "timeframe": timeframe,
        "ts": time.time(),
    }
    _SIGNAL_SNAPSHOTS[key] = snap
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if url and token:
        try:
            requests.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json=["SET", f"signal_snap:{key}", json.dumps(snap), "EX", "3600"],
                timeout=1.5,
            )
        except Exception:
            pass


def get_signal_snapshot(symbol: str, action: str) -> dict | None:
    """Fetches a recent signal snapshot (< 60m old) from memory or Upstash Redis."""
    norm_sym = normalize_symbol(symbol)
    key = f"{norm_sym}_{action}"
    now = time.time()
    snap = _SIGNAL_SNAPSHOTS.get(key)
    if snap and (now - float(snap.get("ts") or 0.0)) <= 3600.0:
        return snap
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return None
    try:
        res = requests.get(
            f"{url}/get/signal_snap:{key}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=1.5,
        )
        if res.status_code == 200:
            raw = res.json().get("result")
            if isinstance(raw, str) and raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and (now - float(parsed.get("ts") or 0.0)) <= 3600.0:
                    _SIGNAL_SNAPSHOTS[key] = parsed
                    return parsed
    except Exception:
        pass
    return None


def _html_escape(text) -> str:
    return _html_escape_mod.escape(str(text))


def _last_close(prices) -> float | None:
    """Forming-bar close = current-ish live price, for freshness checks."""
    try:
        val = float(prices.iloc[-1]["close"])
        return val if math.isfinite(val) and val > 0 else None
    except Exception:
        return None


def _analyze_fresh(symbol, prices, min_confidence, interval="4h", live_price=None):
    """Call analyze_setup with live_price/require_fresh/interval when supported.

    Signature is inspected so older builds (and test doubles with a plain
    signature) keep working; unknown signatures (mocks) get the new kwargs.
    ``live_price`` lets the caller reuse one fresh price for both timeframe
    evaluations of a symbol; otherwise the frame's last close is used.
    """
    kwargs = {"min_confidence": min_confidence}
    try:
        params = inspect.signature(analyze_setup).parameters
        supports = "live_price" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        supports_interval = "interval" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        supports = True
        supports_interval = True
    if supports:
        kwargs["live_price"] = live_price if live_price is not None else _last_close(prices)
        kwargs["require_fresh"] = True
    if supports_interval:
        kwargs["interval"] = interval
    return analyze_setup(symbol, prices, **kwargs)


class AutoPilot:
    """
    Background 24/7 Auto-Pilot Scanner.
    Silently scans all crypto & memecoin watchlist symbols on BOTH 1H and 4H
    and triggers a live call ONLY when a setup scoring >= min_confidence
    (setup score /100, not a win probability) is detected. Same-direction
    qualification on both timeframes is one CONFLUENCE signal.
    State & cooldowns sync with Upstash Redis so Railway worker and Vercel commands share state.
    """

    def __init__(
        self,
        min_confidence: int = 80,
        cooldown_seconds: int = 14400,
        scan_delay_seconds: float = 45.0,
        broadcast_to_vips: bool = False,
        schedule_mode: str = "24/7",
        max_alerts_per_cycle: int = 1,
        scan_deadline_seconds: float = SCAN_DEADLINE_SECONDS,
    ) -> None:
        self.min_confidence = min_confidence
        self.cooldown_seconds = cooldown_seconds
        self.scan_delay_seconds = scan_delay_seconds
        self.broadcast_to_vips = broadcast_to_vips
        self.schedule_mode = _normalize_schedule_mode(schedule_mode)
        # Crypto pairs are highly correlated.  A scan that finds several BUYs (or
        # SELLs) is usually one market thesis, not several independent bets.
        # Keep the broadcast basket deliberately small to avoid stacking risk.
        self.max_alerts_per_cycle = max(1, int(max_alerts_per_cycle))
        self.scan_deadline_seconds = max(1.0, float(scan_deadline_seconds))
        self.is_active = True
        self.last_alerts: dict[str, float] = {}
        self.alert_history: list[dict] = []
        self.last_cycle_errors: list[str] = []
        self.max_same_direction_per_4h = 3
        self._last_sync_ts: float = 0.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def is_within_scan_window(self, now_utc: datetime | None = None) -> bool:
        """Returns True if Auto-Pilot is allowed to hunt new signals at this hour."""
        if self.schedule_mode != "golden_wat":
            return True
        dt = now_utc or datetime.now(timezone.utc)
        wat_hour = (dt.hour + 1) % 24
        return (8 <= wat_hour <= 12) or (16 <= wat_hour <= 17)

    def set_schedule_mode(self, mode: str) -> str:
        self._sync_from_cloud(force=True)
        self.schedule_mode = _normalize_schedule_mode(mode)
        self._save_to_cloud()
        return self.schedule_mode

    def _sync_from_cloud(self, force: bool = False) -> None:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return
        now = time.time()
        if not force and (now - self._last_sync_ts) < 5.0:
            return
        url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        if not url or not token:
            return
        try:
            res = requests.get(
                f"{url}/get/{REDIS_AUTOPILOT_KEY}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=2.0,
            )
            if res.status_code == 200:
                val = res.json().get("result")
                data = json.loads(val) if isinstance(val, str) and val else None
                with self._lock:
                    self._last_sync_ts = now
                    if isinstance(data, dict):
                        if "is_active" in data:
                            self.is_active = bool(data["is_active"])
                        if "schedule_mode" in data:
                            self.schedule_mode = _normalize_schedule_mode(data["schedule_mode"])
                        if isinstance(data.get("last_alerts"), dict):
                            cutoff = now - (self.cooldown_seconds * 2)
                            parsed_alerts: dict[str, float] = {}
                            for k, v in data["last_alerts"].items():
                                try:
                                    fv = float(v)
                                    if fv >= cutoff:
                                        parsed_alerts[str(k)] = fv
                                except (TypeError, ValueError):
                                    continue
                            self.last_alerts = parsed_alerts
                        if isinstance(data.get("alert_history"), list):
                            self.alert_history = [x for x in data["alert_history"][-100:] if isinstance(x, dict)]
            else:
                with self._lock:
                    self._last_sync_ts = now
        except Exception as exc:
            print(f"[AutoPilot] Cloud sync error: {exc}")

    def _save_to_cloud(self) -> None:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return
        url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        if not url or not token:
            return
        try:
            with self._lock:
                cutoff = time.time() - (self.cooldown_seconds * 2)
                pruned_alerts = {k: v for k, v in self.last_alerts.items() if v >= cutoff}
                payload = {
                    "is_active": self.is_active,
                    "schedule_mode": self.schedule_mode,
                    "last_alerts": pruned_alerts,
                    "alert_history": self.alert_history[-100:],
                }
            requests.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json=["SET", REDIS_AUTOPILOT_KEY, json.dumps(payload)],
                timeout=2.0,
            )
            self._last_sync_ts = time.time()
        except Exception as exc:
            print(f"[AutoPilot] Cloud save error: {exc}")

    def cooldown_seconds_for(self, signal_type: str) -> int:
        if signal_type == SIGNAL_1H:
            return COOLDOWN_1H_SECONDS
        return self.cooldown_seconds

    @staticmethod
    def _lock_key(symbol: str, signal_type: str = SIGNAL_4H) -> str:
        # 4H keeps the legacy key so in-flight cooldowns survive the upgrade.
        if signal_type == SIGNAL_4H:
            return f"autopilot_lock:{symbol}"
        return f"autopilot_lock:{symbol}:{signal_type}"

    def _claim_cloud_alert_lock(self, symbol: str, action: str,
                                signal_type: str = SIGNAL_4H) -> str | None:
        """Claim a short-TTL owner-token lock before sending.

        Returns the owner token, or None if another instance already claimed
        this symbol+type. The claim only becomes the full cooldown lock
        after confirmed delivery (see _extend_cloud_alert_lock); a crash
        mid-send therefore frees the symbol within CLAIM_LOCK_TTL_SECONDS.
        Separate keys per type let a confluence upgrade claim even while a
        single-timeframe cooldown lock for the symbol is held.
        """
        if os.getenv("PYTEST_CURRENT_TEST") and not (
            os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
            and os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        ):
            return f"pytest:{uuid.uuid4().hex}"
        return acquire_redis_lock_token(
            self._lock_key(symbol, signal_type),
            ttl_seconds=CLAIM_LOCK_TTL_SECONDS,
            fail_closed_on_error=True,
        )

    def _extend_cloud_alert_lock(self, symbol: str, token: str | None,
                                 signal_type: str = SIGNAL_4H) -> None:
        """Turn the short claim into the full cooldown lock after delivery.

        A confluence send also sets the 1H and 4H cooldown locks so no
        duplicate single-timeframe ping follows it.
        """
        ttl = self.cooldown_seconds_for(signal_type)
        extended = bool(token) and extend_redis_lock_token(
            self._lock_key(symbol, signal_type), token, ttl
        )
        if not extended and not os.getenv("PYTEST_CURRENT_TEST"):
            # Claim expired during a slow send: best-effort fresh cooldown
            # lock; local last_alerts still applies.
            acquire_redis_lock_token(
                self._lock_key(symbol, signal_type),
                ttl_seconds=ttl,
                fail_closed_on_error=False,
            )
        if signal_type == SIGNAL_CONFLUENCE and not os.getenv("PYTEST_CURRENT_TEST"):
            for single in (SIGNAL_1H, SIGNAL_4H):
                acquire_redis_lock_token(
                    self._lock_key(symbol, single),
                    ttl_seconds=self.cooldown_seconds_for(single),
                    fail_closed_on_error=False,
                )

    def _release_cloud_alert_lock(self, symbol: str, token: str | None = None,
                                  signal_type: str = SIGNAL_4H) -> None:
        """Release only our own claim (compare-and-delete) after a failed send."""
        if token:
            release_redis_lock_token(self._lock_key(symbol, signal_type), token)

    def is_on_cooldown(self, symbol: str, action: str,
                       signal_type: str | None = None) -> bool:
        """Per symbol+type cooldown, regardless of direction within the type.

        A single-timeframe send does not block a later same-direction
        CONFLUENCE upgrade (separate key), but an opposite-direction alert
        of any type blocks confluence (no instant flip-flop). A confluence
        send records all three types, so it blocks every later type.
        ``signal_type=None`` is the legacy any-type check. Legacy
        ``SYMBOL_ACTION`` keys from older stored state are honoured too.
        """
        self._sync_from_cloud()
        now = time.time()
        with self._lock:
            alerts = dict(self.last_alerts)

        def recent(key: str, ttl: int) -> bool:
            ts = alerts.get(key)
            return ts is not None and (now - ts) < ttl

        if signal_type is None:
            if recent(symbol, self.cooldown_seconds):
                return True
            if recent(f"{symbol}_BUY", self.cooldown_seconds) or \
                    recent(f"{symbol}_SELL", self.cooldown_seconds):
                return True
            return any(
                recent(f"{symbol}:{t}:{d}", self.cooldown_seconds_for(t))
                for t in SIGNAL_TYPES for d in ("BUY", "SELL")
            )

        ttl = self.cooldown_seconds_for(signal_type)
        if any(recent(f"{symbol}:{signal_type}:{d}", ttl) for d in ("BUY", "SELL")):
            return True
        if signal_type == SIGNAL_CONFLUENCE:
            opposite = "SELL" if action == "BUY" else "BUY"
            if any(
                recent(f"{symbol}:{t}:{opposite}", self.cooldown_seconds_for(t))
                for t in SIGNAL_TYPES
            ):
                return True
            return recent(f"{symbol}_{opposite}", self.cooldown_seconds)
        # Single-timeframe: legacy pre-upgrade alerts block either direction.
        return recent(f"{symbol}_BUY", self.cooldown_seconds) or \
            recent(f"{symbol}_SELL", self.cooldown_seconds)

    @staticmethod
    def _history_ts(entry: dict) -> float | None:
        ts = entry.get("ts")
        if ts is not None:
            try:
                return float(ts)
            except (TypeError, ValueError):
                pass
        raw = str(entry.get("time") or "")
        try:
            return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S UTC").replace(
                tzinfo=timezone.utc
            ).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _entry_bucket(entry: float | None) -> int | None:
        """~0.25%-wide relative price bucket, for duplicate-setup detection."""
        try:
            val = float(entry)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        if not math.isfinite(val) or val <= 0:
            return None
        return int(round(math.log(val) / 0.0025))

    def _is_duplicate_setup(self, symbol: str, action: str, entry: float | None,
                            signal_type: str = SIGNAL_4H) -> bool:
        bucket = self._entry_bucket(entry)
        if bucket is None:
            return False
        cutoff = time.time() - self.cooldown_seconds_for(signal_type)
        # A confluence upgrade of an already-sent single is not a duplicate;
        # only a prior confluence at the same entry bucket is. A single is
        # duplicated by a prior same-type or confluence alert.
        relevant = (SIGNAL_CONFLUENCE,) if signal_type == SIGNAL_CONFLUENCE \
            else (signal_type, SIGNAL_CONFLUENCE)
        with self._lock:
            history = list(self.alert_history)
        for h in history:
            if h.get("symbol") != symbol or h.get("action") != action:
                continue
            if str(h.get("timeframe") or SIGNAL_4H) not in relevant:
                continue
            ts = self._history_ts(h)
            if ts is None or ts < cutoff:
                continue
            if self._entry_bucket(h.get("entry")) == bucket:
                return True
        return False

    def _same_direction_cap_reached(self, action: str) -> bool:
        """Correlation guard: at most N alerts in one direction per rolling 4h."""
        cutoff = time.time() - 4 * 3600
        with self._lock:
            history = list(self.alert_history)
        count = 0
        for h in history:
            if h.get("action") != action:
                continue
            ts = self._history_ts(h)
            if ts is not None and ts >= cutoff:
                count += 1
        return count >= self.max_same_direction_per_4h

    def record_alert(
        self,
        symbol: str,
        action: str,
        confidence: int,
        reason: str,
        entry: float | None = None,
        sl: float | None = None,
        tp: float | None = None,
        signal_type: str = SIGNAL_4H,
        score_1h: int | None = None,
        score_4h: int | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            # Legacy plain key kept for older readers/status; typed keys are
            # what is_on_cooldown(signal_type=...) actually checks.
            self.last_alerts[symbol] = now
            # Confluence sets every type's cooldown; a single sets only its own.
            types = SIGNAL_TYPES if signal_type == SIGNAL_CONFLUENCE else (signal_type,)
            for t in types:
                self.last_alerts[f"{symbol}:{t}:{action}"] = now
            self.alert_history.append({
                "symbol": symbol,
                "action": action,
                # Internal field name kept; user-facing wording is "setup score".
                "confidence": confidence,
                "timeframe": signal_type,
                "score_1h": score_1h,
                "score_4h": score_4h,
                "reason": reason,
                "entry": float(entry) if entry else None,
                "sl": float(sl) if sl else None,
                "tp": float(tp) if tp else None,
                "ts": now,
                "time": datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            })
            if len(self.alert_history) > 100:
                self.alert_history = self.alert_history[-100:]
        self._save_to_cloud()

    def _note_cycle_error(self, message: str) -> None:
        print(f"[AutoPilot] {message}")
        with self._lock:
            self.last_cycle_errors.append(message)
            self.last_cycle_errors = self.last_cycle_errors[-25:]

    def _buy_threshold(self) -> int:
        return max(self.min_confidence, BUY_MIN_CONFIDENCE)

    def _qualifies_single(self, report) -> bool:
        """Direction bar for a single-timeframe candidate."""
        if report.action == "SELL":
            return report.confidence >= self.min_confidence
        if report.action == "BUY":
            return report.confidence >= self._buy_threshold()
        return False

    def _evaluate_symbol(self, symbol: str) -> list[SignalCandidate]:
        """Evaluate 1H and 4H for one symbol; return qualified candidates.

        Both timeframes qualifying same-direction collapse into a single
        CONFLUENCE candidate (4H levels on the card). Opposite directions
        return both singles (priority sorting sends 4H first). Fetch/
        analysis failures are recorded in ``last_cycle_errors`` (one entry
        per symbol) instead of silently looking like "no signal"; one
        timeframe failing never blocks the other.
        """
        self._sync_from_cloud()
        if not self.is_active or not self.is_within_scan_window():
            return []

        frames: dict[str, object] = {}
        errors: list[str] = []
        for interval in ("1h", "4h"):
            try:
                frames[interval] = fetch_live_candles(symbol, interval=interval, outputsize=300)
            except Exception as exc:
                errors.append(f"{interval} data fetch failed: {exc}")
        if errors:
            self._note_cycle_error(f"{symbol}: " + "; ".join(errors))
        if not frames:
            return []

        # One fresh price for both evaluations: the 1H frame's forming-bar
        # close is the most current; fall back to the 4H frame's.
        live_price = None
        for interval in ("1h", "4h"):
            if interval in frames:
                live_price = _last_close(frames[interval])
                if live_price is not None:
                    break

        reports: dict[str, object] = {}
        for interval, signal_type in (("1h", SIGNAL_1H), ("4h", SIGNAL_4H)):
            if interval not in frames:
                continue
            try:
                report = _analyze_fresh(
                    symbol, frames[interval], self.min_confidence,
                    interval=interval, live_price=live_price,
                )
            except Exception as exc:
                self._note_cycle_error(f"Analysis failed for {symbol} ({signal_type}): {exc}")
                continue
            if report.action in ("BUY", "SELL") and report.confidence >= self.min_confidence:
                reports[signal_type] = report

        report_1h = reports.get(SIGNAL_1H)
        report_4h = reports.get(SIGNAL_4H)
        if report_1h is not None and report_4h is not None:
            if report_1h.action == report_4h.action:
                # Confluence BUY rule: both legs >= base bar (80) and the
                # 4H leg >= BUY bar (90); the 1H leg may be 80-89 since
                # 4H agreement is the confirmation. If the 4H leg is
                # under 90 there is NO candidate -- falling back to a
                # 1H-only BUY would bypass the BUY>=90 rule.
                if report_4h.action == "BUY" and report_4h.confidence < self._buy_threshold():
                    return []
                return [SignalCandidate(
                    symbol=symbol, signal_type=SIGNAL_CONFLUENCE,
                    report=report_4h, report_1h=report_1h, report_4h=report_4h,
                )]
            # Timeframes disagree: qualified singles only (BUY>=90,
            # SELL>=80), 4H outranks 1H in sorting.
            out = []
            if self._qualifies_single(report_4h):
                out.append(SignalCandidate(symbol, SIGNAL_4H, report_4h, report_4h=report_4h))
            if self._qualifies_single(report_1h):
                out.append(SignalCandidate(symbol, SIGNAL_1H, report_1h, report_1h=report_1h))
            return out
        if report_4h is not None and self._qualifies_single(report_4h):
            return [SignalCandidate(symbol, SIGNAL_4H, report_4h, report_4h=report_4h)]
        if report_1h is not None and self._qualifies_single(report_1h):
            return [SignalCandidate(symbol, SIGNAL_1H, report_1h, report_1h=report_1h)]
        return []

    @staticmethod
    def _candidate_sort_key(item, watchlist_order: dict) -> tuple:
        symbol, candidate = item
        return (
            _SIGNAL_PRIORITY[candidate.signal_type],
            -candidate.score,
            watchlist_order.get(symbol, len(watchlist_order)),
        )

    def _send_signal_alert(self, symbol: str, candidate) -> bool:
        """Send one already-qualified candidate after duplicate/cooldown checks.

        Accepts a SignalCandidate (dual-timeframe path) or a bare report
        (treated as a 4H single, legacy callers). Cooldown/history/snapshot
        are recorded only after at least one confirmed successful send, so
        a Telegram outage does not burn the cooldown or create a phantom
        alert.
        """
        if not isinstance(candidate, SignalCandidate):
            candidate = SignalCandidate(symbol, SIGNAL_4H, candidate, report_4h=candidate)
        report = candidate.report
        signal_type = candidate.signal_type
        if report.action not in ("BUY", "SELL"):
            return False
        # Direction bar, enforced again at send time so no caller can
        # smuggle a sub-90 BUY through (confluence: 4H leg is `report`).
        if report.action == "BUY" and report.confidence < self._buy_threshold():
            return False
        if report.action == "SELL" and report.confidence < self.min_confidence:
            return False

        if self.is_on_cooldown(symbol, report.action, signal_type):
            return False
        if self._is_duplicate_setup(symbol, report.action, getattr(report, "entry", None),
                                    signal_type):
            return False
        if self._same_direction_cap_reached(report.action):
            print(
                f"[AutoPilot] Same-direction cap reached "
                f"({self.max_same_direction_per_4h} {report.action} alerts/4h); skipping {symbol}"
            )
            return False
        claim_token = self._claim_cloud_alert_lock(symbol, report.action, signal_type)
        if not claim_token:
            return False

        disp = DISPLAY_NAMES.get(symbol, symbol.replace("_", "/"))
        label = _SIGNAL_LABELS[signal_type]
        if signal_type == SIGNAL_CONFLUENCE:
            score_line = (
                f"Setup scores: 1H <code>{candidate.report_1h.confidence}/100</code> • "
                f"4H <code>{candidate.report_4h.confidence}/100</code> "
                f"(levels below are the 4H setup)\n"
            )
        else:
            score_line = ""
        alert_msg = (
            f"🚨 <b>AUTO-PILOT SIGNAL DETECTED</b> 🚨\n"
            f"<b>{label}</b>\n\n"
            f"{score_line}"
            f"{report.to_message()}\n\n"
            f"<i>{_SIGNAL_SIZING[signal_type]}</i>\n"
            f"<i>Live Auto-Pilot Call (BUY ≥{self._buy_threshold()}/100 • "
            f"SELL ≥{self.min_confidence}/100 • ADX ≥20 trend gate — "
            f"setup score is a ranking score, not a win probability) • Tap below to enter.</i>"
        )
        reply_markup = {
            "inline_keyboard": [
                [{"text": f"🚀 Enter {disp} ({report.action})", "callback_data": f"paper_enter:{symbol}:{report.action}:{report.confidence}"}],
                [{"text": "📊 Live Positions (/status)", "callback_data": "/status"}],
            ]
        }

        recipients: list = []
        if self.broadcast_to_vips:
            try:
                recipients = get_crypto_signal_recipients() or []
            except Exception as exc:
                print(f"[AutoPilot] Failed loading recipients for {symbol}: {exc}")
                recipients = []

        # Primary recipient (admin / first listed) is sent first and retried
        # once; remaining VIPs are sent in parallel with a short timeout.
        # Only a literal True from send_telegram_message counts as delivered.
        targets: list = list(recipients) if recipients else [None]
        delivered = 0
        failures = 0

        def _send_one(cid) -> bool:
            kwargs = {"reply_markup": reply_markup, "timeout": 5}
            if cid is not None:
                kwargs["chat_id"] = cid
            try:
                return send_telegram_message(alert_msg, **kwargs) is True
            except Exception as exc:
                print(f"[AutoPilot] Failed sending alert for {symbol} to {cid}: {exc}")
                return False

        if _send_one(targets[0]) or _send_one(targets[0]):
            delivered += 1
        else:
            failures += 1
            print(f"[AutoPilot] Primary delivery failed for {symbol} after retry")

        rest = targets[1:]
        if rest:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(rest))) as pool:
                for ok in pool.map(_send_one, rest):
                    if ok:
                        delivered += 1
                    else:
                        failures += 1

        if delivered == 0:
            self._release_cloud_alert_lock(symbol, claim_token, signal_type)
            self._note_cycle_error(
                f"Alert send failed for {symbol} ({report.action}); cooldown not recorded"
            )
            return False

        # Confirmed delivery: only now does the claim become the cooldown.
        self._extend_cloud_alert_lock(symbol, claim_token if isinstance(claim_token, str) else None, signal_type)

        record_signal_snapshot(
            symbol,
            report.action,
            report.entry,
            report.tp1 or report.take_profit,
            report.stop_loss,
            report.confidence,
            timeframe=signal_type,
        )
        self.record_alert(
            symbol,
            report.action,
            report.confidence,
            report.reason,
            entry=getattr(report, "entry", None),
            sl=getattr(report, "stop_loss", None),
            tp=getattr(report, "tp1", None) or getattr(report, "take_profit", None),
            signal_type=signal_type,
            score_1h=candidate.report_1h.confidence if candidate.report_1h else None,
            score_4h=candidate.report_4h.confidence if candidate.report_4h else None,
        )
        print(
            f"[AutoPilot] Live call sent for {symbol} "
            f"({signal_type} {report.action}, setup score {report.confidence}/100, "
            f"delivered={delivered}, failures={failures})"
        )
        return True

    def scan_single_symbol(self, symbol: str) -> bool:
        """Scan one symbol on 1H+4H; send the best qualified signal. True if sent."""
        candidates = self._evaluate_symbol(symbol)
        candidates.sort(key=lambda c: (_SIGNAL_PRIORITY[c.signal_type], -c.score))
        for candidate in candidates:
            if self._send_signal_alert(symbol, candidate):
                return True
        return False

    def run_cycle(self) -> list[str]:
        """Runs one fast concurrent sweep across all monitored crypto & memecoin symbols.

        The sweep has a hard deadline: stragglers are abandoned (their
        threads finish in the background) and the best candidate found so
        far is sent, instead of the whole cycle dying on the slowest venue.
        """
        self._sync_from_cloud(force=True)
        if not self.is_active or not self.is_within_scan_window():
            return []

        with self._lock:
            self.last_cycle_errors = []

        # Refresh the news cache in the background so RSS latency can never
        # delay scanning; this cycle's news pause uses the previous cache.
        def _refresh_news() -> None:
            try:
                from bot.news_engine import fetch_latest_news
                fetch_latest_news(limit=25)
            except Exception as exc:
                self._note_cycle_error(f"News fetch failed: {exc}")

        threading.Thread(target=_refresh_news, daemon=True, name="NewsRefresh").start()

        deadline = time.monotonic() + self.scan_deadline_seconds
        candidates: list[tuple[str, SignalCandidate]] = []
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=20)
        try:
            future_to_sym = {
                executor.submit(self._evaluate_symbol, symbol): symbol
                for symbol in ALL_WATCHLIST
            }
            done, pending = concurrent.futures.wait(
                future_to_sym, timeout=max(0.0, deadline - time.monotonic())
            )
            if pending:
                self._note_cycle_error(
                    f"Scan deadline ({self.scan_deadline_seconds:.0f}s) hit; "
                    f"{len(pending)} symbol(s) abandoned this cycle"
                )
                for future in pending:
                    future.cancel()
            for future in done:
                symbol = future_to_sym[future]
                try:
                    for candidate in future.result() or []:
                        candidates.append((symbol, candidate))
                except Exception as exc:
                    self._note_cycle_error(f"Error scanning {symbol}: {exc}")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        # Rank the entire market before broadcasting: confluence first,
        # then 4H, then 1H, then score. This prevents a single broad move
        # from producing a basket of correlated calls. Ties follow the
        # stable watchlist order, so alert selection is deterministic.
        watchlist_order = {symbol: index for index, symbol in enumerate(ALL_WATCHLIST)}
        candidates.sort(key=lambda item: self._candidate_sort_key(item, watchlist_order))
        triggered: list[str] = []
        for symbol, candidate in candidates:
            if len(triggered) >= self.max_alerts_per_cycle:
                break
            if self.is_on_cooldown(symbol, candidate.action, candidate.signal_type):
                continue
            if self._send_signal_alert(symbol, candidate):
                triggered.append(symbol)
        return triggered

    def run_loop(self) -> None:
        print(f"[AutoPilot] Engine started (BUY >={self._buy_threshold()}/100, SELL >={self.min_confidence}/100, ADX>=20, {len(ALL_WATCHLIST)} pairs x 1H+4H). Scanning 24/7...")
        self._sync_from_cloud(force=True)
        while not self._stop_event.is_set():
            cycle_start = time.time()
            try:
                from bot.paper_engine import check_open_trades
                from bot.poly_paper_engine import check_open_poly_trades
                from bot.access_control import process_due_broadcasts
                check_open_trades()
                check_open_poly_trades()
                process_due_broadcasts()
            except Exception as exc:
                print(f"[AutoPilot] Error checking open trades/broadcasts: {exc}")

            self._sync_from_cloud(force=True)
            if self.is_active:
                try:
                    self.run_cycle()
                except Exception as exc:
                    print(f"[AutoPilot] Cycle error: {exc}")

            elapsed = time.time() - cycle_start
            wait_secs = max(5.0, self.scan_delay_seconds - elapsed)
            self._stop_event.wait(timeout=wait_secs)

    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.run_loop, daemon=True, name="AutoPilotThread")
        self._thread.start()

    def stop(self) -> None:
        self._sync_from_cloud(force=True)
        self.is_active = False
        self._save_to_cloud()

    def resume(self) -> None:
        self._sync_from_cloud(force=True)
        self.is_active = True
        self._save_to_cloud()

    def get_status_text(self) -> str:
        self._sync_from_cloud(force=True)
        if not self.is_active:
            state = "🔴 PAUSED"
        elif self.schedule_mode == "golden_wat":
            in_win = self.is_within_scan_window()
            win_tag = "Inside Window" if in_win else "Waiting for Window"
            state = f"🌟 GOLDEN HOURS ONLY ({win_tag})"
        else:
            state = "🟢 ACTIVE (Running 24/7)"
        mode_label = (
            "Golden Hours Only (8AM–1PM & 4PM–6PM WAT)"
            if self.schedule_mode == "golden_wat"
            else "24/7 All Hours"
        )
        lines = [
            "🤖 <b>Auto-Pilot Live Calls Status</b>",
            "",
            f"• <b>Status:</b> {state}",
            f"• <b>Scan Hours:</b> <code>{mode_label}</code>",
            f"• <b>Markets:</b> <code>Crypto & Memecoins ({len(ALL_WATCHLIST)} pairs, 1H + 4H + confluence)</code>",
            f"• <b>Min Setup Score:</b> <code>BUY ≥{self._buy_threshold()}/100 • SELL ≥{self.min_confidence}/100 • ADX ≥20</code> (ranking score, not a win probability)",
            f"• <b>Risk Basket:</b> <code>Top {self.max_alerts_per_cycle} signal per scan</code>",
            "• <b>Recipients:</b> <code>Admin + Active Crypto/Bundle VIPs</code>",
            f"• <b>Signal Cooldown:</b> <code>1H {COOLDOWN_1H_SECONDS // 60}m / 4H+confluence {self.cooldown_seconds // 60}m per symbol (either direction)</code>",
            f"• <b>Direction Cap:</b> <code>max {self.max_same_direction_per_4h} same-direction alerts per 4h</code>",
        ]
        if self.last_cycle_errors:
            lines.append(
                f"• <b>Last Scan Errors:</b> <code>{len(self.last_cycle_errors)}</code> "
                f"(latest: {_html_escape(self.last_cycle_errors[-1])})"
            )
        lines.append("")

        if self.alert_history:
            lines.append("<b>Recent Live Calls Triggered:</b>")
            import html as _html
            for h in reversed(self.alert_history[-5:]):
                sym_h = _html.escape(str(h.get("symbol", "")))
                act_h = _html.escape(str(h.get("action", "")))
                conf_h = _html.escape(str(h.get("confidence", "")))
                time_h = _html.escape(str(h.get("time", "")))
                tf_h = _html.escape(str(h.get("timeframe") or "4H"))
                lines.append(f"• <b>{sym_h}</b>: {tf_h} {act_h} (setup score <code>{conf_h}/100</code>) at {time_h}")
        else:
            lines.append(f"<i>No recent auto-pilot calls yet. Hunting 24/7 for BUY ≥{self._buy_threshold()}/100 / SELL ≥{self.min_confidence}/100 setups with ADX ≥20...</i>")

        return "\n".join(lines)


# Global singleton instance (BUY 90+/SELL 80+, ADX>=20 crypto & memecoin live calls -> Admin + Crypto VIPs)
autopilot = AutoPilot(min_confidence=80, broadcast_to_vips=True)


def run_cron_cycle(run_autopilot: bool = True) -> dict:
    """Runs the AutoPilot scan first (signal send must beat the serverless time budget), then checks open paper trades and due broadcasts.

    Cadence: a full scan runs at most once per AUTOPILOT_CRON_INTERVAL_SEC
    (default 300s, matching the 5-minute poke), enforced by an owner-token
    lock held for the interval after a successful scan. A crashed scan
    releases the lock so the next poke retries instead of burning the
    window. scan_errors/symbols_scanned only describe a scan that ran.
    """
    paper_trade_alerts = []
    poly_trade_alerts = []
    executed_broadcasts = []
    alerts = []

    scan_ran = False
    scan_completed = False
    scan_errors: list[str] = []
    if run_autopilot and autopilot:
        cadence_token = acquire_redis_lock_token(
            "autopilot:cron_scan_cadence",
            ttl_seconds=_cron_interval_seconds(),
            fail_closed_on_error=True,
        )
        if cadence_token:
            scan_ran = True
            try:
                alerts = autopilot.run_cycle()
                scan_completed = True
                scan_errors = list(getattr(autopilot, "last_cycle_errors", []) or [])
            except Exception as exc:
                # Do not burn the cadence window on a crashed scan.
                release_redis_lock_token("autopilot:cron_scan_cadence", cadence_token)
                scan_errors = [f"AutoPilot cycle error: {exc}"]
                print(f"[Cron Scan] AutoPilot cycle error: {exc}")
        else:
            try:
                autopilot._sync_from_cloud()
            except Exception:
                pass
    elif autopilot:
        try:
            autopilot._sync_from_cloud()
        except Exception as exc:
            print(f"[Cron Sync] AutoPilot sync error: {exc}")

    try:
        from bot.paper_engine import check_open_trades
        paper_trade_alerts = check_open_trades()
    except Exception as exc:
        print(f"[Cron PaperTrade] Error: {exc}")

    try:
        from bot.poly_paper_engine import check_open_poly_trades
        poly_trade_alerts = check_open_poly_trades()
    except Exception as exc:
        print(f"[Cron PolyTrade] Error: {exc}")

    try:
        from bot.access_control import process_due_broadcasts
        executed_broadcasts = process_due_broadcasts()
    except Exception as exc:
        print(f"[Cron Broadcast] Error: {exc}")

    will_scan = bool(
        scan_completed and autopilot and autopilot.is_active
        and autopilot.is_within_scan_window()
    )
    mode_val = getattr(autopilot, "schedule_mode", "24/7") if autopilot else "24/7"
    if mode_val not in ("24/7", "golden_wat"):
        mode_val = "24/7"

    return {
        "ok": True,
        "status": "success",
        "scan_ran": scan_ran,
        "symbols_scanned": len(ALL_WATCHLIST) if will_scan else 0,
        "schedule_mode": mode_val,
        "within_scan_window": bool(autopilot.is_within_scan_window()) if autopilot else True,
        "alerts_triggered": alerts,
        "scan_errors": scan_errors if scan_ran else [],
        "paper_trade_alerts": len(paper_trade_alerts),
        "poly_trade_alerts": len(poly_trade_alerts),
        "broadcasts_executed": executed_broadcasts,
    }


def main() -> None:
    print(f"[AutoPilot] Starting dedicated 24/7 live-call worker (BUY >={autopilot._buy_threshold()}/100, SELL >={autopilot.min_confidence}/100, ADX>=20)...")
    autopilot.run_loop()


if __name__ == "__main__":
    main()

