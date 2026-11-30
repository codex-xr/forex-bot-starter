from dataclasses import asdict, dataclass
import html
import json
import os
import re
import time
import requests

GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"

_SECTION_TAG_MAP: dict[str, tuple[list[str], str, list[str]]] = {
    "crypto": (
        ["crypto"],
        "Crypto",
        [
            "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "crypto", "xrp",
            "doge", "bnb", "fdv", "token", "airdrop", "coinbase", "binance",
            "hyperliquid", "tether", "usdt", "cardano", "avalanche", "sui", "pepe",
        ],
    ),
    "sports": (
        ["sports"],
        "Sports",
        [
            "vs.", "vs ", "nba", "nfl", "premier league", "ufc", "champions league",
            "win on", "match", "arsenal", "real madrid", "barcelona", "liverpool",
            "lakers", "celtics", "cup", "f1", "grand prix", "tennis", "mlb", "nhl",
            "la liga", "serie a", "bundesliga", "both teams to score", "spread:", "o/u",
            "ligue 1", "world cup", "super bowl", "playoffs", "fc ", "sc ", "united",
        ],
    ),
    "trump": (
        ["trump"],
        "Trump & Politics",
        [
            "trump", "donald trump", "maga", "white house", "truth social",
            "melania", "barron", "eric trump", "donald trump jr",
        ],
    ),
    "politics": (
        ["politics", "trump"],
        "Politics & Geopolitics",
        [
            "trump", "election", "president", "senate", "congress", "governor",
            "prime minister", "tariffs", "ceasefire", "ukraine", "israel", "china",
            "iran", "russia", "zelensky", "putin", "netanyahu", "parliament",
        ],
    ),
    "macro": (
        ["finance", "economy"],
        "Macro & Finance",
        [
            "fed", "interest rate", "inflation", "cpi", "recession", "gdp",
            "s&p", "nasdaq", "gold", "oil", "tesla", "nvidia", "apple", "bps",
        ],
    ),
}

_BROAD_SECTION_ALIASES: set[str] = {
    "crypto", "cryptos", "coin", "coins", "defi", "web3",
    "sports", "sport",
    "trump", "donald trump", "maga",
    "politics", "political", "election", "elections", "geopolitics",
    "macro", "finance", "economy", "stocks",
}

_SOCCER_KEYWORDS: tuple[str, ...] = (
    "football", "soccer", "premier league", "champions league", "europa league",
    "la liga", "serie a", "bundesliga", "ligue 1", "world cup", "fifa", "mls",
    "arsenal", "chelsea", "liverpool", "manchester", "real madrid", "barcelona",
    "bayern", "psg", "juventus", "inter", "milan", "both teams to score", "epl",
)


def _resolve_section_key(query: str) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    if q in ("crypto", "cryptos", "coin", "coins", "defi", "web3"):
        return "crypto"
    if q in ("sports", "sport", "football", "soccer", "nba", "nfl", "ufc", "mma", "tennis", "f1", "mlb", "nhl"):
        return "sports"
    if q in ("trump", "donald trump", "maga"):
        return "trump"
    if q in ("politics", "political", "election", "elections", "geopolitics"):
        return "politics"
    if q in ("macro", "finance", "economy", "fed", "stocks"):
        return "macro"
    return None

# Cache recent signals by user_id and market_id for instant 1-tap paper trading
_RECENT_SIGNALS_BY_USER: dict[str, list["PolymarketSignal"]] = {}
_SIGNALS_BY_MARKET_ID: dict[str, "PolymarketSignal"] = {}
_MARKET_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CRYPTO_SPOT_CACHE: dict[str, tuple[float, tuple[str, float, float, float] | None]] = {}


def _save_recent_signals_to_cloud(uid_key: str, signals: list["PolymarketSignal"]) -> None:
    if os.getenv("PYTEST_CURRENT_TEST") or not signals:
        return
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return
    try:
        payload = [asdict(s) for s in signals]
        requests.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=["SET", f"poly_recent_signals:{uid_key}", json.dumps(payload), "EX", "86400"],
            timeout=1.5,
        )
    except Exception:
        pass


def _load_recent_signals_from_cloud(uid_key: str) -> list["PolymarketSignal"]:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return []
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return []
    try:
        res = requests.get(
            f"{url}/get/poly_recent_signals:{uid_key}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=1.5,
        )
        if res.status_code == 200:
            raw = res.json().get("result")
            if isinstance(raw, str):
                items = json.loads(raw)
                return [PolymarketSignal(**item) for item in items if isinstance(item, dict)]
    except Exception:
        pass
    return []


@dataclass(frozen=True)
class PolymarketSignal:
    market_id: str
    question: str
    category: str
    action: str          # "BUY YES" or "BUY NO" (or "BUY UP (YES)" / "BUY DOWN (NO)")
    side: str            # "YES" or "NO"
    confidence: int      # 70 - 96 (%)
    entry_price: float   # 0.01 - 0.99 ($)
    fair_price: float    # 0.01 - 0.99 ($)
    edge_pct: float      # Fair probability minus implied probability (%)
    tp1: float           # Target 1 share price ($)
    tp2: float           # Target 2 share price ($)
    sl: float            # Stop loss share price ($)
    tp1_roi_pct: float   # % gain at TP1
    tp2_roi_pct: float   # % gain at TP2
    sl_roi_pct: float    # % loss at SL (negative)
    volume_24h: float
    liquidity: float
    reason: str
    slug: str = ""
    event_title: str = ""
    group_item: str = ""

    @property
    def url(self) -> str:
        if self.slug:
            return f"https://polymarket.com/event/{self.slug}"
        return "https://polymarket.com"

    def to_message(self, index: int | None = None, bet_size: float = 10.0) -> str:
        idx_prefix = f"#{index} " if index is not None else ""
        safe_q = html.escape(self.question)
        safe_cat = html.escape(self.category)
        safe_reason = html.escape(self.reason)
        safe_event = html.escape(self.event_title or self.question)
        safe_group = html.escape(self.group_item)

        entry_cents = self.entry_price * 100.0
        fair_cents = self.fair_price * 100.0
        tp1_cents = self.tp1 * 100.0
        tp2_cents = self.tp2 * 100.0
        sl_cents = self.sl * 100.0

        shares = bet_size / self.entry_price if self.entry_price > 0 else 0.0
        tp1_profit = shares * (self.tp1 - self.entry_price)
        tp2_profit = shares * (self.tp2 - self.entry_price)
        win_profit = shares * (1.0 - self.entry_price)
        win_roi_pct = ((1.0 - self.entry_price) / self.entry_price) * 100.0 if self.entry_price > 0 else 0.0
        sl_loss = shares * (self.entry_price - self.sl)

        side_emoji = "🟢" if self.side == "YES" else "🔴"

        # Show exact Polymarket search title + row name so user can find it in 2 seconds
        if self.group_item and self.event_title and self.event_title.lower() != self.question.lower():
            location_lines = (
                f"🔍 <b>Search on Polymarket:</b> <a href=\"{self.url}\">{safe_event} ↗</a>\n"
                f"📌 <b>Select Row:</b> <code>{safe_group}</code> ({safe_q})\n"
            )
            action_line = f"🎯 <b>Action:</b> {side_emoji} <b>{html.escape(self.action)}</b> on <code>{safe_group}</code>\n"
        else:
            location_lines = (
                f"🔍 <b>Search on Polymarket:</b> <a href=\"{self.url}\">{safe_event} ↗</a>\n"
            )
            action_line = f"🎯 <b>Action:</b> {side_emoji} <b>{html.escape(self.action)}</b>\n"

        return (
            f"🔮 <b>POLYMARKET SIGNAL {idx_prefix}— <code>{self.confidence}%</code> CONFIDENCE</b> <i>(Setup Score)</i>\n"
            f"{location_lines}"
            f"🏷️ Category: <b>{safe_cat}</b> | 💧 24h Vol: <code>${self.volume_24h:,.0f}</code>\n"
            f"{action_line}"
            f"💵 <b>Entry Price:</b> <code>{entry_cents:.1f}¢</code> (~<b>{entry_cents:.0f}% Market Odds</b> | <code>${self.entry_price:.3f}</code>)\n"
            f"🎯 <b>Target Value:</b> <code>{fair_cents:.1f}¢</code> (<b>+{self.edge_pct:.1f}% Setup Edge</b>)\n"
            f"📈 <b>TP 1 (Cash-Out):</b> <code>{tp1_cents:.1f}¢</code> (<b>+{self.tp1_roi_pct:.1f}%</b> | <code>+${tp1_profit:.2f}</code> on ${bet_size:g})\n"
            f"🚀 <b>TP 2 (Runner):</b> <code>{tp2_cents:.1f}¢</code> (<b>+{self.tp2_roi_pct:.1f}%</b> | <code>+${tp2_profit:.2f}</code> on ${bet_size:g})\n"
            f"🏆 <b>Hold to Finish ($1.00):</b> <b>+{win_roi_pct:.0f}%</b> (<code>+${win_profit:.2f}</code> profit)\n"
            f"🛑 <b>Stop Loss:</b> <code>{sl_cents:.1f}¢</code> (<b>{self.sl_roi_pct:.1f}%</b> | <code>-${sl_loss:.2f}</code> risk)\n"
            f"💡 <b>Reason:</b> {safe_reason}"
        )


def _parse_json_list(val: object) -> list:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
    return []


def _detect_category(question: str, raw_market: dict) -> str:
    cat_field = str(raw_market.get("category") or "").strip()
    if cat_field and cat_field.lower() not in ("other", "general", "none"):
        return cat_field

    ev_title = ""
    events = raw_market.get("events")
    if isinstance(events, list) and events and isinstance(events[0], dict):
        ev_title = str(events[0].get("title") or "")
    q = f"{question} {ev_title}".lower()

    if any(k in q for k in ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "crypto", "xrp", "doge", "fdv", "airdrop", "token", "hyperliquid", "bnb", "sui")):
        return "Crypto"
    if any(k in q for k in ("vs.", "vs ", "nba", "nfl", "premier league", "ufc", "champions league", "win on", "match", "arsenal", "real madrid", "lakers", "celtics", "cup", "f1", "grand prix", "both teams to score", "spread:", "o/u")):
        return "Sports"
    if any(k in q for k in ("trump", "election", "president", "senate", "congress", "governor", "prime minister", "tariffs", "ceasefire", "ukraine", "israel", "china", "iran")):
        return "Politics & Geopolitics"
    if any(k in q for k in ("fed", "interest rate", "inflation", "cpi", "recession", "gdp", "s&p", "nasdaq", "gold", "oil", "tesla", "nvidia", "apple")):
        return "Macro & Finance"
    return "Trending Events"


def _extract_all_target_prices(question: str) -> list[float]:
    """Extracts all numeric dollar price targets (e.g. '$60,000', '$100k') in appearance order."""
    found: list[tuple[int, float]] = []
    for m in re.finditer(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*(k)?\b", question.lower()):
        try:
            val = float(m.group(1).replace(",", ""))
            if m.group(2) == "k":
                val *= 1000.0
            if val > 0:
                found.append((m.start(), val))
        except ValueError:
            pass
    found.sort(key=lambda item: item[0])
    return [item[1] for item in found]


def _extract_target_price(question: str) -> float | None:
    """Extracts the primary numeric dollar price target (e.g. '$87,500' or '$100k') from a crypto question."""
    targets = _extract_all_target_prices(question)
    return targets[0] if targets else None


def _get_crypto_spot_bias(question: str) -> tuple[str | None, str]:
    """
    Cross-checks crypto-related Polymarket questions with live Binance spot price,
    target distance, and 4H/15m trend & momentum for an institutional cross-market edge.
    """
    q = question.lower()
    target_sym = None
    if "bitcoin" in q or "btc" in q:
        target_sym = "BTC_USD"
    elif "ethereum" in q or "eth" in q:
        target_sym = "ETH_USD"
    elif "solana" in q or "sol" in q:
        target_sym = "SOL_USD"
    elif "xrp" in q:
        target_sym = "XRP_USD"
    elif "doge" in q:
        target_sym = "DOGE_USD"

    if not target_sym:
        return None, ""

    try:
        now_ts = time.time()
        cached = _CRYPTO_SPOT_CACHE.get(target_sym)
        if cached and (now_ts - cached[0]) < 120.0:
            if cached[1] is None:
                return None, ""
            bias, curr_spot, rsi_v, rvol_v = cached[1]
        else:
            from bot.market_data import fetch_live_candles
            from bot.signal_engine import compute_indicators, htf_bias
            candles = fetch_live_candles(target_sym, outputsize=90)
            if candles is None or len(candles) < 30:
                _CRYPTO_SPOT_CACHE[target_sym] = (now_ts, None)
                return None, ""
            df = compute_indicators(candles)
            bias = htf_bias(df)
            last = df.iloc[-1]
            curr_spot = float(last["close"])
            rsi_v = float(last["rsi"]) if "rsi" in last and last["rsi"] == last["rsi"] else 50.0
            rvol_v = float(last["rvol"]) if "rvol" in last and last["rvol"] == last["rvol"] else 1.0
            _CRYPTO_SPOT_CACHE[target_sym] = (now_ts, (bias, curr_spot, rsi_v, rvol_v))
        coin_name = target_sym.split("_")[0]

        targets = _extract_all_target_prices(question)
        is_range_question = len(targets) >= 2 and ("between" in q or " to " in q or "-" in q)
        if is_range_question and curr_spot > 0:
            lo, hi = min(targets[0], targets[1]), max(targets[0], targets[1])
            if lo < curr_spot < hi:
                edge_margin_pct = (min(curr_spot - lo, hi - curr_spot) / curr_spot) * 100.0
                if edge_margin_pct >= 1.2:
                    return "YES", f"Binance {coin_name} (${curr_spot:,.0f}) sits comfortably inside ${lo:,.0f}–${hi:,.0f}"
                return None, ""
            gap_pct = (min(abs(curr_spot - lo), abs(curr_spot - hi)) / curr_spot) * 100.0
            if gap_pct >= 2.5:
                return "NO", f"Binance {coin_name} (${curr_spot:,.0f}) is {gap_pct:.1f}% outside ${lo:,.0f}–${hi:,.0f} bracket"
            return None, ""

        is_bearish_question = any(w in q for w in ("below", "under", "dip", "drop", "crash", "less than"))
        target_price = targets[0] if targets else None

        # Check actual percentage distance from live Binance spot price toward unreached target
        if target_price and target_price > 0 and curr_spot > 0:
            if not is_bearish_question and target_price > curr_spot:
                upside_dist = ((target_price - curr_spot) / curr_spot) * 100.0
                if upside_dist >= 16.0:
                    return "NO", f"Binance {coin_name} (${curr_spot:,.0f}) is {upside_dist:.1f}% below ${target_price:,.0f} target"
                if upside_dist <= 5.5 and bias == "bullish":
                    return "YES", f"Binance {coin_name} (${curr_spot:,.0f}) is within {upside_dist:.1f}% of ${target_price:,.0f} with bullish momentum"
            elif is_bearish_question and target_price < curr_spot:
                downside_dist = ((curr_spot - target_price) / curr_spot) * 100.0
                if downside_dist >= 16.0:
                    return "NO", f"Binance {coin_name} (${curr_spot:,.0f}) is {downside_dist:.1f}% above ${target_price:,.0f} target"
                if downside_dist <= 5.5 and bias == "bearish":
                    return "YES", f"Binance {coin_name} (${curr_spot:,.0f}) is within {downside_dist:.1f}% of ${target_price:,.0f} with bearish momentum"

        if bias == "bullish" and rsi_v >= 52:
            favored_side = "NO" if is_bearish_question else "YES"
            return favored_side, f"Binance {coin_name} (${curr_spot:,.0f}) trend is Bullish (RSI {rsi_v:.0f}, RVol {rvol_v:.1f}x)"
        if bias == "bearish" and rsi_v <= 48:
            favored_side = "YES" if is_bearish_question else "NO"
            return favored_side, f"Binance {coin_name} (${curr_spot:,.0f}) trend is Bearish (RSI {rsi_v:.0f}, RVol {rvol_v:.1f}x)"
    except Exception:
        _CRYPTO_SPOT_CACHE[target_sym] = (time.time(), None)
    return None, ""


def _collect_events_markets(
    seen_market_ids: set[str],
    tag_slug: str | None = None,
    sec_category: str = "",
    limit: int = 100,
) -> list[dict]:
    """Fetches active Gamma events (optionally filtered by tag_slug) and unpacks child markets."""
    out: list[dict] = []
    ev_params: dict[str, str | int] = {
        "active": "true",
        "closed": "false",
        "limit": limit,
        "order": "volume24hr",
        "ascending": "false",
    }
    if tag_slug:
        ev_params["tag_slug"] = tag_slug
    try:
        ev_resp = requests.get(
            GAMMA_EVENTS_URL,
            params=ev_params,
            headers={"Accept": "application/json", "User-Agent": "CryptoPredictionBot/2.0"},
            timeout=5.5,
        )
        if ev_resp.status_code == 200:
            ev_list = ev_resp.json()
            if isinstance(ev_list, list):
                for ev in ev_list:
                    if not isinstance(ev, dict):
                        continue
                    ev_title = str(ev.get("title") or "").strip()
                    ev_slug = str(ev.get("slug") or "").strip()
                    for m in ev.get("markets") or []:
                        if not isinstance(m, dict):
                            continue
                        mid = str(m.get("id") or "").strip()
                        if not mid or mid in seen_market_ids:
                            continue
                        seen_market_ids.add(mid)
                        m_copy = dict(m)
                        if not m_copy.get("events"):
                            m_copy["events"] = [{"title": ev_title, "slug": ev_slug}]
                        if sec_category and not m_copy.get("category"):
                            m_copy["category"] = sec_category
                        out.append(m_copy)
    except Exception as exc:
        print(f"[PolymarketEngine] Events fetch error ({tag_slug or 'all'}): {exc}")
    return out


def fetch_raw_polymarket_markets(limit: int = 100, query: str = "") -> list[dict]:
    """
    Fetches live, open, liquid markets from Polymarket's public Gamma API.
    When `query` targets a specific section (e.g. 'crypto', 'sports', 'trump', 'politics', 'macro')
    or topic keyword, queries Polymarket's `/events` endpoint by `tag_slug` so section scans
    have deep, dedicated market coverage.
    """
    clean_q = query.strip().lower()
    cache_key = f"{limit}:{clean_q}"
    now = time.time()
    if cache_key in _MARKET_CACHE:
        ts, cached_list = _MARKET_CACHE[cache_key]
        if now - ts < 20.0 and cached_list:
            return cached_list

    section_key = _resolve_section_key(clean_q)
    if not section_key and clean_q:
        # Check if clean_q is a sub-keyword of any section (e.g. 'bitcoin' -> 'crypto', 'nba' -> 'sports')
        for sec_k, (_, _, kw_list) in _SECTION_TAG_MAP.items():
            if any(clean_q in kw or kw in clean_q for kw in kw_list):
                section_key = sec_k
                break

    collected: list[dict] = []
    seen_market_ids: set[str] = set()

    # 1. Fetch events first (targeted by tag_slug if section given, or broad top active events for /poly)
    if section_key and section_key in _SECTION_TAG_MAP:
        tag_slugs, sec_category, _ = _SECTION_TAG_MAP[section_key]
        for tag in tag_slugs:
            collected.extend(_collect_events_markets(seen_market_ids, tag_slug=tag, sec_category=sec_category, limit=100))
        if collected:
            _MARKET_CACHE[cache_key] = (now, collected)
            return collected
    elif not clean_q:
        collected.extend(_collect_events_markets(seen_market_ids, tag_slug=None, sec_category="", limit=80))

    # 2. General top-volume markets feed (also enriches /poly broad scan)
    params = {
        "active": "true",
        "closed": "false",
        "limit": max(limit, 100),
        "order": "volume24hr",
        "ascending": "false",
    }

    last_err = None
    for attempt in range(2):
        try:
            resp = requests.get(
                GAMMA_MARKETS_URL,
                params=params,
                headers={"Accept": "application/json", "User-Agent": "CryptoPredictionBot/2.0"},
                timeout=5.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    for m in data:
                        if not isinstance(m, dict):
                            continue
                        mid = str(m.get("id") or "").strip()
                        if not mid or mid in seen_market_ids:
                            continue
                        seen_market_ids.add(mid)
                        collected.append(m)
                    _MARKET_CACHE[cache_key] = (now, collected)
                    return collected
        except Exception as exc:
            last_err = exc
            time.sleep(0.3)

    if collected:
        _MARKET_CACHE[cache_key] = (now, collected)
        return collected
    if last_err:
        print(f"[PolymarketEngine] Fetch error: {last_err}")
    return []


def evaluate_polymarket_market(
    raw: dict,
    check_crypto_live: bool = False,
    allow_relaxed: bool = False,
    preferred_side: str | None = None,
) -> PolymarketSignal | None:
    """
    Scores a single Polymarket market and produces a PolymarketSignal with Confidence %,
    Entry price, Fair value, TP1, TP2, and Stop Loss if it meets quality standards.
    """
    if raw.get("closed") is True or raw.get("active") is False:
        return None
    if raw.get("acceptingOrders") is False:
        return None

    days_to_end: float | None = None
    end_date_str = str(raw.get("endDate") or "").strip()
    if end_date_str:
        try:
            from datetime import datetime, timezone
            clean_iso = end_date_str.replace("Z", "+00:00")
            end_dt = datetime.fromisoformat(clean_iso)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            now_ts = time.time()
            if end_dt.timestamp() < (now_ts - 3600):
                return None
            days_to_end = (end_dt.timestamp() - now_ts) / 86400.0
        except Exception:
            pass

    question = str(raw.get("question") or "").strip()
    market_id = str(raw.get("id") or "").strip()
    if not question or not market_id:
        return None

    outcomes = _parse_json_list(raw.get("outcomes"))
    prices = _parse_json_list(raw.get("outcomePrices"))
    if len(outcomes) < 2 or len(prices) < 2:
        return None

    # Standard Yes/No binary markets
    out0 = str(outcomes[0]).strip().upper()
    out1 = str(outcomes[1]).strip().upper()
    if out0 not in ("YES", "UP", "TRUE") and out1 not in ("NO", "DOWN", "FALSE"):
        # Only trade clear YES/NO binary markets
        return None

    try:
        yes_price = float(prices[0])
        no_price = float(prices[1])
    except (ValueError, TypeError):
        return None

    # Normalize if sum is slightly off 1.0
    if yes_price <= 0.01 or yes_price >= 0.99 or no_price <= 0.01 or no_price >= 0.99:
        return None

    min_p = 0.22 if allow_relaxed else 0.38
    max_p = 0.82 if allow_relaxed else 0.74
    if not ((min_p <= yes_price <= max_p) or (min_p <= no_price <= max_p)):
        return None

    if "volume24hr" in raw:
        vol_24h = float(raw.get("volume24hr") or 0.0)
    else:
        vol_24h = float(raw.get("volumeNum") or raw.get("volume") or 0.0)
    liquidity = float(raw.get("liquidityNum") or raw.get("liquidity") or 0.0)

    # Reject thin, illiquid sub-markets (e.g. $1-$500 NBA player props or ghost lines)
    min_vol24 = 1000.0 if allow_relaxed else 2500.0
    min_liq = 1000.0 if allow_relaxed else 2000.0
    if vol_24h < min_vol24 or liquidity < min_liq:
        return None

    hour_change = float(raw.get("oneHourPriceChange") or 0.0)
    day_change = float(raw.get("oneDayPriceChange") or 0.0)
    week_change = float(raw.get("oneWeekPriceChange") or 0.0)
    best_bid = float(raw.get("bestBid") or yes_price)
    best_ask = float(raw.get("bestAsk") or yes_price)
    spread = abs(best_ask - best_bid)

    # Reject markets with wide predatory spreads (> 6.5 cents strict, > 8 cents relaxed)
    max_spread = 0.08 if allow_relaxed else 0.065
    if spread > max_spread:
        return None

    # Filter out far-future "dead money" contracts (> 45 days strict, > 120d relaxed) unless surging >= 5c today
    max_days = 120.0 if allow_relaxed else 45.0
    if not preferred_side and days_to_end is not None and days_to_end > max_days and abs(day_change) < 0.05:
        return None

    category = _detect_category(question, raw)
    group_item = str(raw.get("groupItemTitle") or "").strip()

    # 1. Volume-to-Liquidity Velocity (Whale Activity Factor) — de-inflated scale (Fix #3)
    vol_liq_ratio = vol_24h / max(liquidity, 1000.0)
    if vol_liq_ratio >= 1.5:
        vol_bonus = min(9.0, 4.0 + vol_liq_ratio * 1.4)
        vol_reason = f"Heavy whale turnover ({vol_liq_ratio:.1f}x Vol/Liq ratio)"
    elif vol_24h >= 50000:
        vol_bonus = 6.0
        vol_reason = f"Deep institutional volume (${vol_24h:,.0f} 24h)"
    elif vol_24h >= 10000:
        vol_bonus = 4.0
        vol_reason = f"Active order flow (${vol_24h:,.0f} 24h)"
    else:
        vol_bonus = 2.0
        vol_reason = f"Liquid market (${vol_24h:,.0f} 24h)"

    # 2. Fast Pre-Screening & Scoring BEFORE external Binance spot calls
    pref = preferred_side.strip().upper() if preferred_side else None
    passing_candidates: list[dict] = []
    for side_cand, p_cand, h_mom, d_mom, w_mom in (
        ("YES", yes_price, hour_change, day_change, week_change),
        ("NO", no_price, -hour_change, -day_change, -week_change),
    ):
        if pref and side_cand != pref:
            continue

        if p_cand < min_p or p_cand > max_p:
            continue

        if not allow_relaxed:
            # Fix #4: Block last-hour reversals (never buy a 24h pump that is dumping >= 2.5c in the last hour)
            if h_mom <= -0.025:
                continue

            # Never buy into a collapsing favorite (require aligned or stable momentum)
            if d_mom < -0.01 or w_mom < -0.02:
                continue

            # Fix #2b: On multi-choice group rows (e.g. "Lamine Yamal"), require active momentum so we never pick passive BUY NO rows
            if group_item and side_cand == "NO" and d_mom < 0.025:
                continue
        else:
            if h_mom <= -0.04 or d_mom < -0.025 or w_mom < -0.04:
                continue

        cand_reasons: list[str] = [vol_reason]
        score = 52.0 + vol_bonus

        if 0.52 <= p_cand <= max_p:
            score += 8.0
            cand_reasons.append(f"Consensus leader ({p_cand * 100:.0f}¢) with smart-money support")
            if d_mom == 0.0 and w_mom == 0.0 and vol_24h >= 1500:
                score += 4.5
        else:
            # 38c - 52c breakout contender requires strong daily + weekly surge (or active volume in relaxed mode)
            if d_mom >= 0.025 and w_mom >= 0.02:
                score += 7.0
                cand_reasons.append(f"Breakout contender surging +{d_mom * 100:.1f}¢ (24h)")
            elif d_mom >= 0.015 and vol_24h >= 5000:
                score += 6.5
                cand_reasons.append(f"Breakout contender gaining +{d_mom * 100:.1f}¢ on strong volume")
            elif allow_relaxed and vol_24h >= 5000:
                score += 4.0
                cand_reasons.append(f"Active contender ({p_cand * 100:.0f}¢) on ${vol_24h:,.0f} volume")
            else:
                continue

        # 24h & 1h Momentum Scoring (Fix #3 & #4)
        if d_mom >= 0.02:
            score += min(9.0, d_mom * 100.0)
            if f"+{d_mom * 100:.1f}¢" not in " ".join(cand_reasons):
                cand_reasons.append(f"{side_cand} odds surging +{d_mom * 100:.1f}¢ today")
        elif d_mom >= 0.005:
            score += 2.5

        if h_mom >= 0.015:
            score += 2.5

        # 7d Trend Scoring
        if w_mom >= 0.04:
            score += min(6.0, w_mom * 50.0)
            cand_reasons.append(f"7d trend +{w_mom * 100:.1f}¢")
        elif w_mom >= 0.005:
            score += 2.0

        # Fix #1b: Catalyst Horizon Bonus (prioritize markets resolving soon!)
        if days_to_end is not None:
            if 0.0 < days_to_end <= 7.0:
                score += 4.0
                cand_reasons.append(f"Fast resolution ({max(1, int(round(days_to_end)))}d left)")
            elif 7.0 < days_to_end <= 21.0:
                score += 2.0
            elif days_to_end > 45.0:
                score -= 3.0

        if spread <= 0.015 and liquidity >= 15000:
            score += 3.0
            cand_reasons.append(f"Tight institutional spread ({spread * 100:.1f}¢)")

        passing_candidates.append({
            "side": side_cand,
            "entry": round(p_cand, 3),
            "score": score,
            "reasons": cand_reasons,
        })

    if not passing_candidates:
        return None

    # Optional Live Binance Cross-Market Check ONLY after a candidate passes cheap filters
    crypto_side, crypto_reason = (None, "")
    if check_crypto_live and category == "Crypto":
        crypto_side, crypto_reason = _get_crypto_spot_bias(question)

    # Keep coin-flip (<52c) setup scores honest unless backed by deep liquidity + strong momentum
    for cand in passing_candidates:
        if cand["entry"] < 0.52:
            if not (vol_24h >= 10000 and cand["score"] >= 74.0):
                cand["score"] = min(cand["score"], 76.0)
            else:
                cand["score"] = min(cand["score"], 82.0)

    best_candidate: dict | None = None
    for cand in passing_candidates:
        score = cand["score"]
        reasons_list = list(cand["reasons"])
        if crypto_side == cand["side"]:
            score += 6.0
            if crypto_reason:
                reasons_list.insert(0, crypto_reason)
        elif crypto_side and crypto_side != cand["side"]:
            score -= 8.0

        cand_conf = max(65, min(94, int(round(score))))
        if best_candidate is None or cand_conf > best_candidate["confidence"]:
            best_candidate = {
                "side": cand["side"],
                "entry": cand["entry"],
                "confidence": cand_conf,
                "reasons": reasons_list,
            }

    if not best_candidate:
        return None

    side = best_candidate["side"]
    if out0 == "UP" and out1 == "DOWN":
        action = "BUY UP (YES)" if side == "YES" else "BUY DOWN (NO)"
    else:
        action = f"BUY {side}"
    entry = best_candidate["entry"]
    confidence = best_candidate["confidence"]
    reasons = best_candidate["reasons"]

    # Realistic Target Value & Setup Edge (capped at 4c-10.5c instead of inflated +24c)
    edge_cents = max(0.04, min(0.105, (confidence - 60) * 0.003))
    fair_price = min(0.95, round(entry + edge_cents, 3))
    edge_pct = round((fair_price - entry) * 100.0, 1)

    # Fix #6: Positive Reward-to-Risk Ratio (TP1 gain is ALWAYS >= Stop Loss risk)
    risk_dist = max(0.08, min(0.15, round(entry * 0.24, 3)))
    sl = max(0.05, round(entry - risk_dist, 3))
    actual_risk = max(0.04, entry - sl)

    tp1 = min(0.93, round(entry + max(actual_risk * 1.15, (1.0 - entry) * 0.42), 3))
    tp2 = min(0.97, round(entry + max(actual_risk * 1.85, (1.0 - entry) * 0.72), 3))

    # Reject if TP1 doesn't offer at least 1:1 reward-to-risk
    if (tp1 - entry) < (actual_risk * 0.98):
        return None

    tp1_roi = round(((tp1 - entry) / entry) * 100.0, 1)
    tp2_roi = round(((tp2 - entry) / entry) * 100.0, 1)
    sl_roi = round(((sl - entry) / entry) * 100.0, 1)

    if not reasons:
        reasons.append(f"Undervalued {side} odds at {entry * 100:.0f}¢ with strong liquidity depth")

    slug = str(raw.get("slug") or "")
    event_title = question
    events = raw.get("events")
    if isinstance(events, list) and events and isinstance(events[0], dict):
        event_slug = events[0].get("slug")
        if event_slug:
            slug = str(event_slug)
        ev_title = str(events[0].get("title") or "").strip()
        if ev_title:
            event_title = ev_title

    sig = PolymarketSignal(
        market_id=market_id,
        question=question,
        category=category,
        action=action,
        side=side,
        confidence=confidence,
        entry_price=entry,
        fair_price=fair_price,
        edge_pct=edge_pct,
        tp1=tp1,
        tp2=tp2,
        sl=sl,
        tp1_roi_pct=tp1_roi,
        tp2_roi_pct=tp2_roi,
        sl_roi_pct=sl_roi,
        volume_24h=vol_24h,
        liquidity=liquidity,
        reason=" | ".join(reasons[:3]),
        slug=slug,
        event_title=event_title,
        group_item=group_item,
    )
    _SIGNALS_BY_MARKET_ID[market_id] = sig
    return sig


def scan_polymarket_signals(
    query: str = "",
    limit: int = 5,
    min_confidence: int = 70,
    user_id: int | str | None = None,
    bet_size: float = 10.0,
) -> tuple[str, list[PolymarketSignal]]:
    """
    Scans Polymarket for the Top `limit` highest-confidence prediction setups.
    Returns (formatted_html_message, list_of_signals).
    """
    clean_query = query.strip().lower()
    raw_markets = fetch_raw_polymarket_markets(limit=250 if not clean_query else 120, query=query)
    if not raw_markets:
        return (
            "⚠️ <b>Polymarket feed is momentarily busy.</b> Please try <code>/poly</code> again in a few seconds.",
            [],
        )
    section_key = _resolve_section_key(clean_query)
    filtered_markets: list[dict] = []

    for m in raw_markets:
        q_text = str(m.get("question") or "")
        cat_text = str(m.get("category") or "")
        grp_text = str(m.get("groupItemTitle") or "")
        slug_text = str(m.get("slug") or "")
        ev_title = ""
        ev_slug = ""
        events = m.get("events")
        if isinstance(events, list) and events and isinstance(events[0], dict):
            ev_title = str(events[0].get("title") or "")
            ev_slug = str(events[0].get("slug") or "")

        det_cat = _detect_category(q_text, m)
        combined_text = f"{q_text} {cat_text} {det_cat} {ev_title} {grp_text} {slug_text} {ev_slug}".lower()

        if clean_query:
            if section_key == "trump":
                trump_kws = _SECTION_TAG_MAP["trump"][2]
                if not any(k in f"{q_text} {ev_title} {grp_text} {slug_text} {ev_slug}".lower() for k in trump_kws):
                    continue
            elif clean_query in ("football", "soccer"):
                if not any(k in combined_text for k in _SOCCER_KEYWORDS):
                    continue
            elif section_key and section_key in _SECTION_TAG_MAP:
                _, sec_cat, sec_kws = _SECTION_TAG_MAP[section_key]
                if det_cat.lower() != sec_cat.lower() and not any(k in combined_text for k in sec_kws):
                    continue
                if clean_query not in _BROAD_SECTION_ALIASES and clean_query not in combined_text:
                    continue
            else:
                if clean_query not in combined_text:
                    continue

        filtered_markets.append(m)

    def _score_markets(markets_list: list[dict], allow_relaxed: bool, min_conf: int) -> list[PolymarketSignal]:
        out: list[PolymarketSignal] = []
        for m in markets_list:
            q_text = str(m.get("question") or "")
            is_crypto_q = any(k in q_text.lower() for k in ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "doge"))
            sig = evaluate_polymarket_market(m, check_crypto_live=is_crypto_q, allow_relaxed=allow_relaxed)
            if sig and sig.confidence >= min_conf:
                out.append(sig)
        return out

    candidates = _score_markets(filtered_markets, allow_relaxed=False, min_conf=min_confidence)
    used_relaxed = False
    if not candidates and clean_query and filtered_markets:
        candidates = _score_markets(filtered_markets, allow_relaxed=True, min_conf=max(64, min_confidence - 6))
        used_relaxed = bool(candidates)

    # Sort by Confidence % descending, then by 24h Volume descending
    candidates.sort(key=lambda s: (s.confidence, s.volume_24h), reverse=True)

    # Deduplicate by topic family & event slug so all 5 picks are genuinely distinct, non-contradictory bets
    top_picks: list[PolymarketSignal] = []
    seen_events: set[str] = set()
    for sig in candidates:
        ev_key = sig.slug or re.sub(r"[^a-z0-9]", "", sig.question.lower())[:45]
        q_low = sig.question.lower()
        family_key = ev_key
        if "ornn " in q_low:
            family_key = "family:ornn_gpu"
        elif any(c in q_low for c in ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "doge")):
            coin = (
                "btc" if ("bitcoin" in q_low or "btc" in q_low)
                else "eth" if ("ethereum" in q_low or "eth" in q_low)
                else "sol" if ("solana" in q_low or "sol" in q_low)
                else "xrp" if "xrp" in q_low
                else "doge"
            )
            m_date = re.search(
                r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}\b",
                q_low,
            )
            if m_date and any(k in q_low for k in ("price of", "above", "below", "between", "up or down", "dip to")):
                family_key = f"crypto_day:{coin}:{m_date.group(0)}"

        if ev_key in seen_events or family_key in seen_events:
            continue
        seen_events.add(ev_key)
        seen_events.add(family_key)
        top_picks.append(sig)
        if len(top_picks) >= limit:
            break

    if user_id is not None:
        uid_str = str(user_id)
        _RECENT_SIGNALS_BY_USER[uid_str] = top_picks
        _save_recent_signals_to_cloud(uid_str, top_picks)
    _RECENT_SIGNALS_BY_USER["global"] = top_picks

    if not top_picks:
        topic_str = f" matching '<b>{html.escape(query)}</b>'" if clean_query else ""
        return (
            f"🔮 <b>Polymarket Prediction Scanner</b>\n\n"
            f"No high-edge setups found{topic_str} right now in the 38¢–74¢ sweet spot.\n"
            f"Try <code>/poly</code> for all categories or <code>/poly crypto</code>, <code>/poly trump</code>, <code>/poly sports</code>.",
            [],
        )

    title_topic = f" — Filter: {html.escape(query.upper())}" if clean_query else " — TOP 5 HIGH-EDGE PICKS"
    mode_note = " | <i>Extended Section Odds</i>" if used_relaxed else ""
    lines = [
        f"🔮 <b>POLYMARKET PREDICTION ENGINE{title_topic}</b>",
        f"<i>Bet Size: <code>${bet_size:,.2f}</code> per pick (Change with <code>/polybet &lt;amt&gt;</code>){mode_note}</i>",
        "",
    ]

    for idx, sig in enumerate(top_picks, start=1):
        lines.append(sig.to_message(index=idx, bet_size=bet_size))
        lines.append("")

    lines.append("👇 <b>Tap a button below to enter a Paper Prediction (Watched 24/7 for TP1 & SL):</b>")
    return "\n".join(lines).strip(), top_picks


def get_cached_signal(user_id: int | str | None, index_or_market_id: str) -> PolymarketSignal | None:
    """
    Retrieves a signal from the user's last /poly scan by 1-based index (e.g. '1'..'5')
    or by Polymarket market_id (optionally 'market_id:side').
    """
    raw_ref = str(index_or_market_id).strip().lstrip("#")
    pref_side: str | None = None
    if ":" in raw_ref:
        target, side_part = raw_ref.split(":", 1)
        target = target.strip()
        pref_side = side_part.strip().upper() or None
    else:
        target = raw_ref

    cached = _SIGNALS_BY_MARKET_ID.get(target)
    if cached and (pref_side is None or cached.side == pref_side):
        return cached

    if target.isdigit():
        idx = int(target) - 1
        uid_key = str(user_id) if user_id is not None else "global"
        user_list = _RECENT_SIGNALS_BY_USER.get(uid_key) or _RECENT_SIGNALS_BY_USER.get("global")
        if not user_list and user_id is not None:
            user_list = _load_recent_signals_from_cloud(uid_key)
            if user_list:
                _RECENT_SIGNALS_BY_USER[uid_key] = user_list
        if user_list and 0 <= idx < len(user_list):
            return user_list[idx]

    # If not in memory cache (e.g. serverless cold start), fetch market directly by ID
    if target.isdigit() and int(target) > 20:
        m = fetch_market_by_id(target)
        if m:
            sig = evaluate_polymarket_market(m, check_crypto_live=False, preferred_side=pref_side)
            if not sig:
                sig = evaluate_polymarket_market(m, check_crypto_live=False, allow_relaxed=True, preferred_side=pref_side)
            if sig:
                return sig
    return None


def fetch_market_by_id(market_id: str) -> dict | None:
    """Fetches a specific Polymarket market by its ID from Gamma API."""
    clean_id = str(market_id).strip()
    if not clean_id:
        return None
    for attempt in range(2):
        try:
            resp = requests.get(
                f"{GAMMA_MARKETS_URL}/{clean_id}",
                headers={"Accept": "application/json", "User-Agent": "CryptoPredictionBot/2.0"},
                timeout=4.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("id"):
                    return data
        except Exception:
            time.sleep(0.2)
    return None


def get_live_share_price(market_id: str, side: str) -> tuple[float | None, bool, str | None]:
    """
    Fetches the current live share price for `side` ('YES' or 'NO') of `market_id`.
    Returns (current_share_price, is_resolved, winning_side).
    """
    m = fetch_market_by_id(market_id)
    if not m:
        return None, False, None

    outcomes = _parse_json_list(m.get("outcomes"))
    prices = _parse_json_list(m.get("outcomePrices"))
    if len(outcomes) < 2 or len(prices) < 2:
        return None, False, None

    try:
        yes_p = float(prices[0])
        no_p = float(prices[1])
    except (ValueError, TypeError):
        return None, False, None

    clean_side = side.strip().upper()
    curr_price = yes_p if clean_side == "YES" else no_p

    is_closed = bool(m.get("closed"))
    winning_side = None
    if is_closed:
        if yes_p >= 0.98:
            winning_side = "YES"
        elif no_p >= 0.98:
            winning_side = "NO"

    return curr_price, is_closed, winning_side
