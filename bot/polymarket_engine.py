from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
import html
import json
import os
import re
import threading
import time
import requests

KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_MARKETS_URL = f"{KALSHI_BASE_URL}/markets"
KALSHI_EVENTS_URL = f"{KALSHI_BASE_URL}/events"

# Legacy fallback URL used strictly for resolving older numeric Polymarket open positions
GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"

_REQ_HEADERS = {"Accept": "application/json", "User-Agent": "KalshiPropSignalBot/3.0"}
_KALSHI_TLS_LOCAL = threading.local()
_KALSHI_PACE_LOCK = threading.Lock()
_KALSHI_NEXT_REQ_TS = 0.0
_KALSHI_MIN_INTERVAL_SEC = 0.085  # ~11.7 req/s smooth pacing prevents Kalshi 429 burst drops


def _kalshi_http_get(url: str, **kwargs):
    """Use thread-local pooled Session with smooth 11.7 req/s pacing & 429 retry while honoring unittest patches."""
    global _KALSHI_NEXT_REQ_TS
    if hasattr(requests.get, "mock_calls"):
        return requests.get(url, **kwargs)
    sess = getattr(_KALSHI_TLS_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(_REQ_HEADERS)
        _KALSHI_TLS_LOCAL.session = sess

    resp = None
    for attempt in range(3):
        with _KALSHI_PACE_LOCK:
            now = time.time()
            wait_s = _KALSHI_NEXT_REQ_TS - now
            if wait_s > 0:
                _KALSHI_NEXT_REQ_TS += _KALSHI_MIN_INTERVAL_SEC
            else:
                wait_s = 0.0
                _KALSHI_NEXT_REQ_TS = now + _KALSHI_MIN_INTERVAL_SEC
        if wait_s > 0:
            time.sleep(wait_s)
        resp = sess.get(url, **kwargs)
        if resp.status_code != 429:
            return resp
        retry_after = _safe_float(resp.headers.get("Retry-After"), 0.45 * (attempt + 1))
        with _KALSHI_PACE_LOCK:
            _KALSHI_NEXT_REQ_TS = max(_KALSHI_NEXT_REQ_TS, time.time() + min(1.5, max(0.35, retry_after)))
    return resp


# Complete 108-series whitelist verified directly against Goat Funded Predictions' live catalog
# (https://app.goatfundedtrader.com/predictions -> matchtrader-prediction-markets).
_GOAT_FUNDED_VERIFIED_SERIES: frozenset[str] = frozenset({
    # Sports (44 verified series)
    "KXNFLWINS", "KXNBAWINS", "KXKLSGAME", "KXNFL1SEED", "KXNFLAFCCHAMP",
    "KXNFLAFCNORTH", "KXNFLAFCWEST", "KXNFLCOTY", "KXNFLCPOTY", "KXNFLDPOTY",
    "KXNFLDRAFTPICK", "KXNFLDROTY", "KXNFLMATCHUP", "KXNFLMVP", "KXNFLNEXTCOACHOUT",
    "KXNFLNFCCHAMP", "KXNFLNFCEAST", "KXNFLNFCNORTH", "KXNFLOPOTY", "KXNFLOROTY",
    "KXNFLPLAYOFF", "KXNEXTTEAMNFL", "KXRECORDNFLBEST", "KXRECORDNFLWORST",
    "KXRELOCATIONCHI", "KXSB", "KXNCAAF", "KXNCAAFFINALIST", "KXNCAAFSF",
    "KXNBA", "KXNBAATLANTIC", "KXNBACENTRAL", "KXNBADPOY", "KXNBAEAST",
    "KXNBAEAST1SEED", "KXNBAMATCHUP", "KXNBAMVP", "KXNBAPACIFIC", "KXNBAPLAYOFF",
    "KXNBARECORD", "KXNBASIXTH", "KXNBASOUTHEAST", "KXNBASTATLEADER", "KXMARMAD",
    "KXEPLRELEGATION", "KXEPLTEAMPOINTS", "KXLALIGA", "KXPREMIERLEAGUE", "KXSERIEA",
    "KXSWISSLEAGUEGAME", "KXUCL", "KXNHL", "KXNHLCENTRAL", "KXNHLPRES",
    "KXUFCFLYWEIGHTTITLE", "KXUFCLIGHTWEIGHTTITLE", "KXMLBSEASONGAMES", "KXLMPGAME",
    "KXPGATOUR", "KXT20MATCH", "KXROMLNBMGAME", "KXSOLAXQUAL",
    # Crypto (14 verified series — zero daily/hourly KXBTCD/KXETHD ladders)
    "KXBTC2026200", "KXBTC2026250", "KXBTCMAX100", "KXBTCMAX150", "KXBTCMAXMON",
    "KXBTCMAXY", "KXBTCMINMON", "KXBTCMINY", "KXBTCY", "KXDOGEMAX1",
    "KXETHMAXMON", "KXETHMAXY", "KXETHMINMON", "KXETHY",
    # Politics & Elections (19 verified series)
    "KXCRYPTOSTRUCTURE", "KXGREENLAND", "KXGREENTERRITORY", "KXHORMUZNORM",
    "KXHOUSEPOPVOTEMARGIN", "KXIMPEACH", "KXLEADERSOUT", "KXMJSCHEDULE",
    "KXSAVEACT", "KXTARIFFCHECKS", "KXTRUMPADMINLEAVE", "KXTRUMPOUT27",
    "KXUSAIRANAGREEMENT", "KXZELENSKYPUTIN", "KXPRESNOMD", "KXPRESNOMR",
    "KXPRESPERSON", "KXVENEZUELALEADER", "RSENATESEATS",
    # Economics, Financials & Commodities (17 verified series)
    "KXFEDDECISION", "KXAAAGASMAX", "KXCPICOREYOY", "KXCPIYOY", "KXFED",
    "KXMUSKNW", "KXMUSKWEALTH", "KXRATECUT", "KXRATECUTCOUNT", "KXRECSSNBER",
    "KXTXERCOTPEAK", "KXBTCVSGOLD", "KXCOMPANYACTIONMERGER", "KXINXY",
    "KXNASDAQ100Y", "KXWTIMAX", "KXGOLDDIRY",
    # Entertainment, Science & Tech, Companies, Mentions (14 verified series)
    "KXHEADLINE", "KXMEDIARELEASEST", "KXOSCARACTO", "KXOSCARPIC", "KXRT",
    "KXAISPIKE", "KXALIENS", "KXLLM1", "KXOAIPERSONALAGENT", "KXTOPAI",
    "KXBAA", "KXIPO", "KXIPHONERELEASE", "KXEARNINGSMENTIONDAL",
})

# Single-game matchup series verified directly in Goat Funded Predictions' afternoon catalog.
# Allowed on live Kalshi scans strictly when pre-game & maturing within 1 day (`3.25h <= exp_hrs <= 36.0h`),
# because Kalshi sets `expected_expiration_time = kickoff + ~3h` and Goat Funded removes games once started.
_GOAT_FUNDED_1DAY_GAME_SERIES: frozenset[str] = frozenset({
    "KXNBAGAME", "KXNFLGAME", "KXNHLGAME", "KXNCAAMBGAME", "KXNCAAWBGAME",
    "KXNCAAFGAME", "KXEUROLEAGUEGAME", "KXEUROCUPGAME", "KXLMPGAME", "KXT20MATCH",
})

# Verified single-game/match series (1-day set plus other verified game series).
# Sports futures are NOT in here: they may not fill the 1-day sports quota.
_GOAT_FUNDED_VERIFIED_GAME_SERIES: frozenset[str] = _GOAT_FUNDED_1DAY_GAME_SERIES | frozenset({
    "KXKLSGAME", "KXSWISSLEAGUEGAME", "KXROMLNBMGAME",
})

# High-liquidity Goat Funded series scanned on default `/poly` & `/kalshi`
# (23 focused series: 1-day Goat Funded Sports matchups FIRST + shortest-maturity verified Non-Sports)
_DEFAULT_GOAT_FUNDED_SCAN_SERIES: tuple[str, ...] = (
    # 1-Day Pre-Game Sports Matchups verified on Goat Funded (maturing within 3.25h..36h)
    "KXNBAGAME", "KXNFLGAME", "KXNHLGAME", "KXNCAAMBGAME", "KXNCAAFGAME",
    "KXNCAAWBGAME", "KXEUROLEAGUEGAME", "KXLMPGAME", "KXT20MATCH",
    # Backup Verified Sports Futures (only used if < 5 one-day games are active)
    "KXNFLNFCNORTH", "KXNBA",
    # Crypto (shortest-maturity monthly / year-end verified Goat Funded series)
    "KXBTCY", "KXBTCMINMON", "KXBTCMAXMON", "KXETHY",
    # Economics & Financials (shortest-maturity verified Goat Funded series)
    "KXINXY", "KXNASDAQ100Y", "KXGOLDDIRY", "KXCPIYOY",
    # Politics & Elections (shortest-maturity verified Goat Funded series)
    "KXVENEZUELALEADER", "KXTRUMPADMINLEAVE", "KXHORMUZNORM",
    # Science & Tech + Entertainment (shortest-maturity verified Goat Funded series)
    "KXLLM1", "KXTOPAI", "KXOSCARPIC",
)

_SECTION_TAG_MAP: dict[str, tuple[list[str], str, list[str]]] = {
    "crypto": (
        [
            "KXBTCMINMON", "KXBTCMAXMON", "KXBTCY", "KXBTCMINY", "KXBTCMAXY",
            "KXETHMINMON", "KXETHMAXMON", "KXETHMAXY", "KXETHY", "KXDOGEMAX1",
            "KXBTC2026200", "KXBTC2026250", "KXBTCMAX100", "KXBTCMAX150", "KXBTCVSGOLD",
        ],
        "Crypto",
        [
            "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "crypto", "xrp",
            "doge", "dogecoin", "bnb", "fdv", "token", "airdrop", "coinbase", "binance",
            "hyperliquid", "cardano", "avalanche", "sui", "pepe", "satoshi",
        ],
    ),
    "sports": (
        [
            "KXNBAGAME", "KXNFLGAME", "KXNHLGAME", "KXNCAAMBGAME", "KXNCAAFGAME",
            "KXNCAAWBGAME", "KXEUROLEAGUEGAME", "KXEUROCUPGAME", "KXLMPGAME", "KXT20MATCH",
            "KXKLSGAME", "KXSWISSLEAGUEGAME", "KXROMLNBMGAME",
            "KXNFLNFCNORTH", "KXNFLAFCWEST", "KXNFLAFCNORTH", "KXNFLNFCEAST",
            "KXNFLAFCCHAMP", "KXNFLNFCCHAMP", "KXNFLPLAYOFF", "KXNFLWINS",
            "KXNBA", "KXNBAEAST", "KXNBAWINS", "KXSB", "KXPREMIERLEAGUE", "KXUCL", "KXNHL",
        ],
        "Sports",
        [
            "vs", "vs.", "nba", "nfl", "ncaa", "premier league", "ufc", "champions league",
            "wins", "win on", "match", "arsenal", "real madrid", "barcelona", "liverpool",
            "lakers", "celtics", "cup", "f1", "grand prix", "tennis", "mlb", "nhl",
            "la liga", "serie a", "bundesliga", "points scored", "touchdown", "rebounds",
            "passing", "rushing", "heisman", "playoffs", "boxing", "pro football", "pro basketball",
        ],
    ),
    "trump": (
        ["KXTRUMPADMINLEAVE", "KXTRUMPOUT27", "KXIMPEACH", "KXTARIFFCHECKS", "KXPRESNOMR"],
        "Politics",
        [
            "trump", "donald trump", "white house", "executive order", "tariff",
            "tariffs", "cabinet", "doge ", "pardon", "truth social", "impeach",
        ],
    ),
    "politics": (
        [
            "KXPRESNOMR", "KXPRESNOMD", "KXPRESPERSON", "KXTRUMPADMINLEAVE", "KXTRUMPOUT27",
            "KXIMPEACH", "KXTARIFFCHECKS", "KXSAVEACT", "KXHOUSEPOPVOTEMARGIN", "RSENATESEATS",
            "KXZELENSKYPUTIN", "KXUSAIRANAGREEMENT", "KXGREENLAND", "KXCRYPTOSTRUCTURE",
            "KXVENEZUELALEADER", "KXLEADERSOUT", "KXHORMUZNORM",
        ],
        "Politics",
        [
            "trump", "election", "president", "senate", "congress", "governor",
            "prime minister", "tariffs", "ceasefire", "ukraine", "israel", "china",
            "iran", "russia", "zelensky", "putin", "netanyahu", "parliament", "vote",
        ],
    ),
    "macro": (
        [
            "KXINXY", "KXNASDAQ100Y", "KXCPICOREYOY", "KXCPIYOY", "KXFEDDECISION",
            "KXFED", "KXRATECUT", "KXRATECUTCOUNT", "KXRECSSNBER", "KXGOLDDIRY",
            "KXWTIMAX", "KXAAAGASMAX", "KXBTCVSGOLD",
        ],
        "Economics",
        [
            "fed", "federal reserve", "interest rate", "rate cut", "inflation", "cpi",
            "recession", "gdp", "s&p", "nasdaq", "payroll", "unemployment", "treasury",
            "oil", "gold",
        ],
    ),
    "weather": (
        ["KXHIGHNY", "KXHIGHCHI", "KXHIGHLAX", "KXHIGHMIA", "KXRAINNYC"],
        "Weather & Climate",
        [
            "temperature", "weather", "rain", "snow", "hurricane", "high temp", "degrees",
        ],
    ),
    "mma": (
        ["KXUFCFIGHT", "KXUFCLIGHTWEIGHTTITLE", "KXUFCFLYWEIGHTTITLE"],
        "Sports",
        [
            "ufc", "mma", "fighter", "bout", "knockout", "title holder",
        ],
    ),
    "entertainment": (
        ["KXOSCARPIC", "KXOSCARACTO", "KXMEDIARELEASEST", "KXHEADLINE", "KXLLM1", "KXAISPIKE", "KXTOPAI"],
        "Entertainment",
        [
            "entertainment", "culture", "movie", "film", "oscar", "grammy",
            "emmy", "box office", "netflix", "album", "song", "taylor swift", "award",
        ],
    ),
}

_BROAD_SECTION_ALIASES: set[str] = {
    "crypto", "cryptos", "coin", "coins", "defi", "web3",
    "sports", "sport", "mma", "ufc",
    "trump", "donald trump", "maga",
    "politics", "political", "election", "elections", "geopolitics",
    "macro", "finance", "economy", "economics", "stocks", "weather",
    "entertainment", "culture", "movies", "awards",
}

_NON_GOAT_FUNDED_PREFIXES: tuple[str, ...] = (
    "KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M",
    "KXMENTION", "KXTRUMPSAY", "KXSPEECH", "KXRT",
    "KXHIGH", "KXLOW", "KXRAIN", "KXSNOW",
)


def _strip_market_md(text: str) -> str:
    """Remove inline markdown emphasis (**bold**, __underline__) from API titles."""
    if not text:
        return ""
    cleaned = re.sub(r"(\*\*|__)", "", str(text))
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _extract_series_prefix(raw: dict) -> str:
    """Resolve canonical uppercase Kalshi series prefix (e.g. 'KXBTCY', 'KXNFLNFCNORTH')."""
    ser = str(raw.get("_series_ticker") or raw.get("series_ticker") or "").strip().upper()
    if ser:
        return ser
    ev = str(raw.get("event_ticker") or "").strip().upper()
    if ev:
        return ev.split("-", 1)[0]
    tick = str(raw.get("ticker") or raw.get("id") or "").strip().upper()
    return tick.split("-", 1)[0] if tick else ""


_GF_NBAWINS_TEAMS: frozenset[str] = frozenset({
    "BKN", "BOS", "DAL", "DET", "GSW", "HOU", "IND", "LAC", "LAL",
    "MEM", "MIA", "MIL", "MIN", "ORL", "PHI", "SAS", "UTA", "WAS",
})
_GF_NFLWINS_TEAMS: frozenset[str] = frozenset({
    "ARI", "ATL", "BAL", "BUF", "CAR", "CHI", "CIN", "CLE", "DAL", "DEN",
    "GB", "HOU", "IND", "LAC", "LAR", "LV", "MIA", "MIN", "NE", "NYG",
    "NYJ", "PHI", "SF", "TEN", "WAS",
})
_GF_FEDDECISION_EVENTS: frozenset[str] = frozenset({"KXFEDDECISION-27JUL", "KXFEDDECISION-27OCT"})


def _parse_iso_ts(val: object) -> float | None:
    """Parse an ISO-8601 timestamp string into Unix epoch seconds."""
    s = str(val or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return None


def _extract_true_maturity_ts(raw: dict) -> float | None:
    """
    Return the true expected resolution timestamp of a Kalshi market.
    - Single games & sports futures pad `close_time` by +45h to +2yr, while
      `expected_expiration_time` reflects actual game/event completion.
    - Early-resolvable 'Before <date>' contracts (e.g. `Opt='Before Jan 1, 2028'`, `-B280101`)
      carry rolling check timestamps on Kalshi, so honor explicit `-B<YYMMDD>` deadline suffixes.
    """
    exp_ts = _parse_iso_ts(raw.get("expected_expiration_time") or raw.get("expiration_time"))
    cls_ts = _parse_iso_ts(raw.get("close_time") or raw.get("endDate"))
    base_ts = exp_ts if exp_ts is not None else cls_ts

    # Honor explicit `-B<YYMMDD>` ("Before 20YY-MM-DD") deadline encoded on multi-year time-ladder tickers
    tick_u = str(raw.get("ticker") or raw.get("id") or "").strip().upper()
    m_bdate = re.search(r"-B(\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$", tick_u)
    if m_bdate:
        try:
            yy, mm, dd = int(m_bdate.group(1)), int(m_bdate.group(2)), int(m_bdate.group(3))
            b_dt = datetime(2000 + yy, mm, dd, 15, 0, tzinfo=timezone.utc)
            b_ts = float(b_dt.timestamp())
            if base_ts is None or b_ts > base_ts:
                base_ts = b_ts
        except ValueError:
            pass

    return base_ts


def _days_to_maturity_tier(days_left: float | None) -> int:
    """
    Rank maturity buckets so 1-day-to-mature markets ALWAYS take priority:
      Tier 0: <= 1.5 days (<= 36h — 1-day fast-maturing picks, today & tomorrow)
      Tier 1: <= 14.0 days (short-term weekly / month-end contracts)
      Tier 2: <= 45.0 days (medium-term upcoming releases)
      Tier 3: > 45.0 days or unspecified (long-dated futures)
    """
    if days_left is None or days_left <= 0.0:
        return 3
    if days_left <= 1.5:
        return 0
    if days_left <= 14.0:
        return 1
    if days_left <= 45.0:
        return 2
    return 3


def _signal_maturity_tier(sig: "PolymarketSignal", now_ts: float | None = None) -> int:
    close_val = float(getattr(sig, "close_ts", 0.0) or 0.0)
    if close_val <= 0.0:
        return 3
    ref_now = time.time() if now_ts is None else now_ts
    days_left = (close_val - ref_now) / 86400.0
    if days_left <= 0.0:
        return 3
    return _days_to_maturity_tier(days_left)


def _is_goat_funded_series_allowed(
    raw: dict,
    query: str = "",
    allow_unverified: bool = False,
    enforce_whitelist: bool = False,
) -> bool:
    """
    Strictly enforce Goat Funded Predictions catalog compatibility:
    - Live 1-day matchup series (`_GOAT_FUNDED_1DAY_GAME_SERIES`) are allowed strictly when
      maturing within 3.25h..36.0h (~1 day), blocking multi-day unsynced games and stale games.
    - All other live Kalshi API rows (`_live_kalshi_feed=True`) must belong to
      `_GOAT_FUNDED_VERIFIED_SERIES` (and verified sub-events for partial series).
    - A custom query NEVER bypasses the whitelist. Non-whitelisted markets are only
      allowed when the caller explicitly passes `allow_unverified=True`, and such
      signals must be labelled not Goat-verified.
    - `enforce_whitelist=True` applies the verified-series check even to rows without
      the live-feed flag (used for custom-query scans).
    - Always exclude parlays; exclude non-Goat micro-series unless allow_unverified.
    """
    tick_u = str(raw.get("ticker") or raw.get("id") or "").upper()
    ev_u = str(raw.get("event_ticker") or "").upper()
    ser_u = _extract_series_prefix(raw)
    if tick_u.startswith("KXMVECROSS") or raw.get("mve_collection_ticker"):
        return False
    if allow_unverified:
        return True
    if (
        tick_u.startswith(_NON_GOAT_FUNDED_PREFIXES)
        or ev_u.startswith(_NON_GOAT_FUNDED_PREFIXES)
        or ser_u.startswith(_NON_GOAT_FUNDED_PREFIXES)
    ):
        return False
    if raw.get("_live_kalshi_feed") or enforce_whitelist:
        if ser_u in _GOAT_FUNDED_1DAY_GAME_SERIES:
            mat_ts = _extract_true_maturity_ts(raw)
            if mat_ts is None:
                return False
            hrs_left = (mat_ts - time.time()) / 3600.0
            # Kalshi expected_expiration_time = kickoff + ~3h; Goat Funded removes games once kickoff occurs
            return 3.25 <= hrs_left <= 36.0
        if ser_u not in _GOAT_FUNDED_VERIFIED_SERIES:
            return False
        if ser_u.endswith(("GAME", "MATCH")):
            mat_ts = _extract_true_maturity_ts(raw)
            if mat_ts is not None and ((mat_ts - time.time()) / 3600.0) < 3.25:
                return False
        if ser_u == "KXNBAWINS" and ev_u:
            team_code = re.sub(r"^[0-9]+", "", ev_u.rsplit("-", 1)[-1])
            if team_code and team_code not in _GF_NBAWINS_TEAMS:
                return False
        elif ser_u == "KXNFLWINS" and ev_u:
            team_code = re.sub(r"^[0-9]+", "", ev_u.rsplit("-", 1)[-1])
            if team_code and team_code not in _GF_NFLWINS_TEAMS:
                return False
        elif ser_u == "KXFEDDECISION" and ev_u and ev_u not in _GF_FEDDECISION_EVENTS:
            return False
        elif ser_u in ("KXCPIYOY", "KXCPICOREYOY") and ev_u:
            if not ev_u.endswith(("-26DEC", "-27JAN")):
                return False
    return True

_SOCCER_KEYWORDS: tuple[str, ...] = (
    "football", "soccer", "premier league", "champions league", "europa league",
    "la liga", "serie a", "bundesliga", "ligue 1", "world cup", "fifa", "mls",
    "arsenal", "chelsea", "liverpool", "manchester", "real madrid", "barcelona",
    "bayern", "psg", "juventus", "inter", "milan", "epl", "liga mx",
)


def _resolve_section_key(query: str) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    if q in ("crypto", "cryptos", "coin", "coins", "defi", "web3"):
        return "crypto"
    if q in ("ufc", "mma"):
        return "mma"
    if q in ("sports", "sport", "football", "soccer", "nba", "nfl", "tennis", "f1", "mlb", "nhl", "ncaa"):
        return "sports"
    if q in ("trump", "donald trump", "maga"):
        return "trump"
    if q in ("politics", "political", "election", "elections", "geopolitics"):
        return "politics"
    if q in ("weather", "climate"):
        return "weather"
    if q in ("macro", "finance", "economy", "economics", "fed", "stocks"):
        return "macro"
    if q in ("entertainment", "culture", "movies", "awards"):
        return "entertainment"
    return None


# Cache recent signals and short-lived Kalshi feeds
_RECENT_SIGNALS_BY_USER: dict[str, list["PolymarketSignal"]] = {}
_RECENT_SIGNALS_TS_BY_USER: dict[str, float] = {}
_CACHED_SIGNAL_MAX_AGE_SEC = 900.0  # 15 minutes
_SIGNALS_BY_MARKET_ID: dict[str, "PolymarketSignal"] = {}
_SIGNALS_TS_BY_MARKET_ID: dict[str, float] = {}
_MARKET_CACHE: dict[str, tuple] = {}  # key -> (ts, markets, fetch_report)
_CANDLE_MOM_CACHE: dict[str, tuple[float, tuple[float, float, float]]] = {}
_CRYPTO_SPOT_CACHE: dict[str, tuple[float, tuple[str, float, float, float] | None]] = {}


def _detect_crypto_coin(text: str) -> str | None:
    low = str(text or "").lower()
    if re.search(r"\b(?:bitcoin|btc)\b", low):
        return "BTC"
    if re.search(r"\b(?:ethereum|eth)\b", low):
        return "ETH"
    if re.search(r"\b(?:solana|sol)\b", low):
        return "SOL"
    if re.search(r"\b(?:xrp|ripple)\b", low):
        return "XRP"
    if re.search(r"\b(?:doge|dogecoin)\b", low):
        return "DOGE"
    return None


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
                valid_fields = {f.name for f in fields(PolymarketSignal)}
                return [
                    PolymarketSignal(**{k: v for k, v in item.items() if k in valid_fields})
                    for item in items
                    if isinstance(item, dict)
                ]
    except Exception:
        pass
    return []


def _safe_float(val: object, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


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


_SERIES_TITLE_CACHE: dict[str, tuple[float, str]] = {}
_SERIES_TITLE_TTL_SECONDS = 21600.0


def _kalshi_slugify(text: str, fallback: str = "") -> str:
    """Convert a Kalshi series or event title into a lowercase URL path slug."""
    raw = str(text or "").strip().lower()
    if raw:
        raw = re.sub(r"['’&]", "", raw)
        slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
        if slug:
            return slug
    fb = str(fallback or "").strip().lower()
    return re.sub(r"[^a-z0-9-]+", "-", fb).strip("-")


def _infer_kalshi_event_and_series(
    market_id: str,
    event_ticker: str = "",
    series_ticker: str = "",
) -> tuple[str, str]:
    """Resolve (event_ticker, series_ticker) from explicit metadata or a Kalshi ticker."""
    clean_id = str(market_id or "").strip()
    ev_t = str(event_ticker or "").strip()
    if not ev_t and clean_id:
        parts = clean_id.split("-")
        # Kalshi contract tickers normally append a strike/team suffix to the event_ticker
        ev_t = "-".join(parts[:-1]) if len(parts) >= 3 else clean_id
    ser_t = str(series_ticker or "").strip() or (ev_t.split("-")[0] if ev_t else clean_id.split("-")[0])
    return ev_t, ser_t


def _fetch_kalshi_series_title(series_ticker: str) -> str:
    """Fetch and cache the Kalshi series title used for canonical /markets/<series>/<slug>/<event> URLs."""
    clean_s = str(series_ticker or "").strip().upper()
    if not clean_s:
        return ""
    now = time.time()
    cached = _SERIES_TITLE_CACHE.get(clean_s)
    if cached and (now - cached[0]) < _SERIES_TITLE_TTL_SECONDS:
        return cached[1]
    if os.getenv("PYTEST_CURRENT_TEST"):
        return ""
    title = ""
    try:
        resp = _kalshi_http_get(f"{KALSHI_BASE_URL}/series/{clean_s}", headers=_REQ_HEADERS, timeout=2.5)
        if resp.status_code == 200:
            title = str((resp.json().get("series") or {}).get("title") or "").strip()
    except Exception:
        pass
    if title:
        _SERIES_TITLE_CACHE[clean_s] = (now, title)
    return title


_SPORTS_LEAGUE_LABELS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("KXNBAGAME", "KXNBA"), "🏀 NBA"),
    (("KXNHLGAME", "KXNHL"), "🏒 NHL"),
    (("KXNFLGAME", "KXNFL", "KXSB", "KXRECORDNFL", "KXNEXTTEAMNFL"), "🏈 NFL"),
    (("KXNCAAMB", "KXMARMAD"), "🏀 NCAAMB (College Basketball)"),
    (("KXNCAAWB",), "🏀 NCAAWB (Women's College Basketball)"),
    (("KXNCAAF",), "🏈 NCAAF (College Football)"),
    (("KXEUROLEAGUE", "KXEUROCUP"), "🏀 EuroLeague"),
    (("KXEPL", "KXPREMIERLEAGUE"), "⚽ EPL"),
    (("KXLALIGA",), "⚽ La Liga"),
    (("KXSERIEA",), "⚽ Serie A"),
    (("KXUCL",), "⚽ Champions League"),
    (("KXSWISSLEAGUE",), "⚽ Swiss Super League"),
    (("KXMLB", "KXLMP", "KXLIDOM"), "⚾ Baseball"),
    (("KXUFC",), "🥊 UFC"),
    (("KXT20", "KXWODI", "KXWTGL"), "🏏 Cricket"),
    (("KXPGATOUR",), "⛳ PGA Golf"),
)


def _format_sports_league_and_date(series_ticker: str, event_ticker: str, market_id: str) -> str:
    """Extract League badge and game date (e.g. '🏀 NBA · Tue, Dec 22') matching Goat Funded cards."""
    ser_u = str(series_ticker or "").strip().upper()
    ev_u = str(event_ticker or market_id or "").strip().upper()
    if not ser_u and ev_u:
        ser_u = ev_u.split("-", 1)[0]

    league = ""
    for prefixes, label in _SPORTS_LEAGUE_LABELS:
        if ser_u.startswith(prefixes):
            league = label
            break

    date_label = ""
    m_dt = re.search(r"-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})", ev_u)
    if m_dt:
        try:
            dt_obj = datetime.strptime(f"20{m_dt.group(1)}{m_dt.group(2)}{m_dt.group(3)}", "%Y%b%d")
            date_label = dt_obj.strftime("%a, %b ") + str(dt_obj.day)
        except ValueError:
            pass

    if league and date_label:
        return f"{league} · {date_label}"
    return league or date_label


@dataclass(frozen=True)
class PolymarketSignal:
    """Prediction signal contract (powered by live Kalshi markets, compatible with Goat Funded)."""

    market_id: str
    question: str
    category: str
    action: str          # "BUY YES" or "BUY NO"
    side: str            # "YES" or "NO"
    confidence: int      # Setup score 65-94 (field name kept for compatibility; NOT a win probability)
    entry_price: float   # Ask price for the chosen side, 0.01 - 0.99 ($)
    fair_price: float    # Kept for compatibility; always == entry_price (no modelled fair value)
    edge_pct: float      # Kept for compatibility; always 0.0 (no invented edge)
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
    close_ts: float = 0.0
    event_ticker: str = ""
    series_ticker: str = ""
    series_title: str = ""
    option_label: str = ""
    bid_price: float = 0.0    # Bid for the chosen side at signal time
    ask_price: float = 0.0    # Ask for the chosen side at signal time (== entry_price)
    spread: float = 0.0       # YES book spread at signal time
    goat_verified: bool = True
    signal_ts: float = 0.0    # Unix time the signal was generated (0 = unknown/legacy = stale)

    @property
    def url(self) -> str:
        # Preserve legacy numeric Polymarket URLs only for old open bets
        if self.market_id.isdigit() and self.slug:
            return f"https://polymarket.com/event/{self.slug}"
        clean_ticker = self.market_id.strip()
        if not clean_ticker:
            return "https://kalshi.com/markets"
        ev_t, ser_t = _infer_kalshi_event_and_series(
            clean_ticker,
            event_ticker=self.event_ticker,
            series_ticker=self.series_ticker,
        )
        ser_lower = re.sub(r"[^a-z0-9-]+", "-", ser_t.lower()).strip("-")
        ev_lower = re.sub(r"[^a-z0-9.\-]+", "-", ev_t.lower()).strip("-")
        cached_st = ""
        if not self.series_title and ser_t:
            cached = _SERIES_TITLE_CACHE.get(ser_t.upper())
            if cached and (time.time() - cached[0]) < _SERIES_TITLE_TTL_SECONDS:
                cached_st = cached[1]
        legacy_slug = "" if self.slug == clean_ticker else self.slug
        slug_part = _kalshi_slugify(
            self.series_title or cached_st or self.event_title or legacy_slug,
            fallback=ser_lower or ev_lower,
        )
        if ser_lower and slug_part and ev_lower:
            return f"https://kalshi.com/markets/{ser_lower}/{slug_part}/{ev_lower}"
        return "https://kalshi.com/markets"

    def to_message(self, index: int | None = None, bet_size: float = 10.0) -> str:
        idx_prefix = f"#{index} " if index is not None else ""
        safe_cat = html.escape(self.category)
        safe_reason = html.escape(self.reason)
        raw_event = _strip_market_md(self.event_title or self.question)
        raw_opt = _strip_market_md(self.option_label or self.group_item)
        if raw_opt and raw_event.lower().endswith(f"({raw_opt.lower()})"):
            display_event = raw_event[: -(len(raw_opt) + 2)].strip() or raw_event
        else:
            display_event = raw_event
        safe_event = html.escape(display_event)
        safe_opt = html.escape(raw_opt)
        safe_ticker = html.escape(self.market_id)

        entry_cents = self.entry_price * 100.0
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

        safe_url = html.escape(self.url, quote=True)
        search_label = (
            "Search on Goat Funded:" if self.goat_verified
            else "Search on Kalshi (NOT Goat-verified):"
        )
        if safe_opt and raw_opt.lower() != display_event.lower():
            location_lines = (
                f"🔍 <b>{search_label}</b> <a href=\"{safe_url}\">{safe_event} ↗</a>\n"
                f"📌 <b>Option:</b> <code>{safe_opt}</code>\n"
            )
            action_line = f"🎯 <b>Action:</b> {side_emoji} <b>{html.escape(self.action)}</b> on <code>{safe_opt}</code>\n"
        else:
            location_lines = (
                f"🔍 <b>{search_label}</b> <a href=\"{safe_url}\">{safe_event} ↗</a>\n"
            )
            action_line = f"🎯 <b>Action:</b> {side_emoji} <b>{html.escape(self.action)}</b>\n"

        league_line = ""
        if self.category == "Sports":
            league_badge = _format_sports_league_and_date(self.series_ticker, self.event_ticker, self.market_id)
            if league_badge:
                league_line = f"🏟️ <b>League &amp; Date:</b> <code>{html.escape(league_badge)}</code>\n"

        maturity_line = ""
        now_msg_ts = time.time()
        if self.close_ts and self.close_ts > now_msg_ts:
            hrs_left = (self.close_ts - now_msg_ts) / 3600.0
            if hrs_left <= 36.0:
                maturity_line = f"⏳ <b>Matures In:</b> <code>~{max(1, int(round(hrs_left)))}h</code> ⚡ <i>(1-Day Fast Pick)</i>\n"
            elif hrs_left <= 14.0 * 24.0:
                maturity_line = f"⏳ <b>Matures In:</b> <code>~{max(2, int(round(hrs_left / 24.0)))}d</code> <i>(Short-Term)</i>\n"
            else:
                maturity_line = f"⏳ <b>Matures In:</b> <code>~{int(round(hrs_left / 24.0))}d</code> <i>(Swing / Cash Out at TP1)</i>\n"

        return (
            f"🔮 <b>KALSHI SIGNAL {idx_prefix}— Setup score <code>{self.confidence}/100</code></b> <i>— not a win probability</i>\n"
            f"{location_lines}"
            f"{league_line}"
            f"🏷️ Category: <b>{safe_cat}</b> | 🎫 Ticker: <code>{safe_ticker}</code>\n"
            f"💧 24h Contracts: <code>{self.volume_24h:,.0f}</code> | 📊 Open Interest: <code>{self.liquidity:,.0f}</code>\n"
            f"{maturity_line}"
            f"{action_line}"
            f"💵 <b>Entry Price (ask):</b> <code>{entry_cents:.1f}¢</code> (~<b>{entry_cents:.0f}% implied odds</b> | <code>${self.entry_price:.3f}</code>)\n"
            f"📈 <b>TP 1 (Cash-Out):</b> <code>{tp1_cents:.1f}¢</code> (<b>+{self.tp1_roi_pct:.1f}%</b> | <code>+${tp1_profit:.2f}</code> on ${bet_size:g})\n"
            f"🚀 <b>TP 2 (Runner):</b> <code>{tp2_cents:.1f}¢</code> (<b>+{self.tp2_roi_pct:.1f}%</b> | <code>+${tp2_profit:.2f}</code> on ${bet_size:g})\n"
            f"🏆 <b>Hold to Finish ($1.00):</b> <b>+{win_roi_pct:.0f}%</b> (<code>+${win_profit:.2f}</code> profit)\n"
            f"🛑 <b>Stop Loss:</b> <code>{sl_cents:.1f}¢</code> (<b>{self.sl_roi_pct:.1f}%</b> | <code>-${sl_loss:.2f}</code> risk)\n"
            f"💡 <b>Reason:</b> {safe_reason}"
        )


KalshiSignal = PolymarketSignal


def _contains_keyword(text: str, keywords) -> bool:
    """Word-boundary keyword match: 'eth' must not match 'whether', 'sol' not 'solution'."""
    low = str(text or "").lower()
    for kw in keywords:
        k = str(kw).strip().lower()
        if not k:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low):
            return True
    return False


def _detect_category(question: str, raw_market: dict) -> str:
    ev_title = str(raw_market.get("_event_title") or "").strip()
    ticker = str(raw_market.get("ticker") or raw_market.get("id") or "").upper()
    # Word keywords match on prose only (word boundaries); ticker signals use prefixes.
    q_text = f"{question} {ev_title}".lower()

    if ticker.startswith(("KXRT", "KXOSCAR", "KXEMMY", "KXGRAMMY", "KXBOX", "KXMENTION")) or _contains_keyword(
        q_text, ("rotten tomatoes", "box office", "best picture", "grammy", "emmy", "oscar winner")
    ):
        return "Entertainment"

    cat_field = str(raw_market.get("_event_category") or raw_market.get("category") or "").strip()
    if cat_field and cat_field.lower() not in ("other", "general", "none"):
        if cat_field.lower() in ("elections", "politics"):
            return "Politics"
        if cat_field.lower() in ("economics", "financials", "business", "commodities"):
            return "Economics & Macro"
        if cat_field.lower() == "climate and weather":
            return "Weather & Climate"
        if cat_field.lower() in ("entertainment", "culture", "mentions"):
            return "Entertainment"
        if cat_field.lower() in ("science and technology", "tech & science", "science & tech"):
            return "Science & Tech"
        return cat_field

    if ticker.startswith(("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE")) or _contains_keyword(
        q_text, ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "crypto", "xrp", "doge", "satoshi")
    ):
        return "Crypto"
    if ticker.startswith(("KXNFL", "KXNBA", "KXNCAA", "KXEPL", "KXNHL", "KXMLB", "KXUFC", "KXT20", "KXLMP", "KXEUROLEAGUE", "KXPREMIERLEAGUE", "KXLALIGA", "KXSERIEA", "KXUCL", "KXSB")) or _contains_keyword(
        q_text, ("vs", "nba", "nfl", "ncaa", "premier league", "ufc", "champions league", "touchdown", "rebounds", "heisman")
    ):
        return "Sports"
    if ticker.startswith(("KXEO", "KXPRES", "KXTRUMP", "KXSENATE", "RSENATE")) or _contains_keyword(
        q_text, ("trump", "election", "president", "senate", "congress", "governor", "prime minister", "tariff", "tariffs", "executive order")
    ):
        return "Politics"
    if ticker.startswith(("KXCPI", "KXFED", "KXINX", "KXGDP", "KXRATECUT", "KXNASDAQ", "KXGOLD", "KXWTI")) or _contains_keyword(
        q_text, ("fed", "federal reserve", "interest rate", "rate cut", "inflation", "cpi", "recession", "gdp", "s&p", "nasdaq", "gold", "oil")
    ):
        return "Economics & Macro"
    if ticker.startswith(("KXHIGH", "KXLOW", "KXRAIN", "KXSNOW")) or _contains_keyword(
        q_text, ("temperature", "rain", "snow", "weather")
    ):
        return "Weather & Climate"
    if ticker.startswith(("KXANTHSHARE", "KXOPENSHARE", "KXLLM", "KXTOPAI", "KXAI")) or _contains_keyword(
        q_text, ("anthropic", "openai", "openrouter", "chatgpt", "claude", "spacex")
    ):
        return "Science & Tech"
    return "Trending Events"


def _extract_all_target_prices(question: str) -> list[float]:
    """Extracts all numeric dollar price targets (e.g. '$60,000', '$53,700 to 53,799.99', '$100k') in appearance order."""
    low = question.lower()
    range_m = re.search(
        r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*(k)?\s*(?:to|-|–)\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*(k)?",
        low,
    )
    if range_m:
        try:
            v1 = float(range_m.group(1).replace(",", "")) * (1000.0 if range_m.group(2) == "k" else 1.0)
            v2 = float(range_m.group(3).replace(",", "")) * (1000.0 if range_m.group(4) == "k" else 1.0)
            if v1 > 0 and v2 > 0:
                return [v1, v2]
        except ValueError:
            pass

    found: list[tuple[int, float]] = []
    for m in re.finditer(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*(k)?\b", low):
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
    targets = _extract_all_target_prices(question)
    return targets[0] if targets else None


def _fetch_and_cache_crypto_spot(target_sym: str) -> tuple[str, float, float, float] | None:
    """Fetch live spot candles for `target_sym` and cache computed trend metrics."""
    now_ts = time.time()
    cached = _CRYPTO_SPOT_CACHE.get(target_sym)
    if cached and (now_ts - cached[0]) < 120.0:
        return cached[1]
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        from bot.market_data import fetch_gate_candles, fetch_live_candles
        from bot.signal_engine import compute_indicators, htf_bias
        from bot.symbols import GATE_SYMBOLS

        candles = None
        if target_sym in GATE_SYMBOLS:
            try:
                g_df = fetch_gate_candles(GATE_SYMBOLS[target_sym], interval="15min", limit=90, timeout=2.5)
                if g_df is not None and len(g_df) >= 30:
                    candles = g_df
            except Exception:
                candles = None
        if candles is None or len(candles) < 30:
            candles = fetch_live_candles(target_sym, outputsize=90)
        if candles is None or len(candles) < 30:
            _CRYPTO_SPOT_CACHE[target_sym] = (now_ts, None)
            return None
        df = compute_indicators(candles)
        bias = htf_bias(df)
        last = df.iloc[-1]
        curr_spot = float(last["close"])
        rsi_v = float(last["rsi"]) if "rsi" in last and last["rsi"] == last["rsi"] else 50.0
        rvol_v = float(last["rvol"]) if "rvol" in last and last["rvol"] == last["rvol"] else 1.0
        metrics = (bias, curr_spot, rsi_v, rvol_v)
        _CRYPTO_SPOT_CACHE[target_sym] = (now_ts, metrics)
        return metrics
    except Exception:
        _CRYPTO_SPOT_CACHE[target_sym] = (now_ts, None)
        return None


def _prewarm_crypto_spot_cache(markets_list: list[dict]) -> None:
    """Concurrently populate _CRYPTO_SPOT_CACHE for distinct coins present in candidate markets."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    now_ts = time.time()
    missing_syms: list[str] = []
    for m in markets_list:
        q_txt = f"{m.get('title') or m.get('question') or ''} {m.get('_event_title') or ''}"
        coin = _detect_crypto_coin(q_txt)
        if not coin:
            continue
        sym = f"{coin}_USD"
        cached = _CRYPTO_SPOT_CACHE.get(sym)
        if cached and (now_ts - cached[0]) < 120.0:
            continue
        if sym not in missing_syms:
            missing_syms.append(sym)
        if len(missing_syms) >= 6:
            break
    if not missing_syms:
        return
    with ThreadPoolExecutor(max_workers=min(6, len(missing_syms))) as pool:
        futs = [pool.submit(_fetch_and_cache_crypto_spot, sym) for sym in missing_syms]
        for fut in as_completed(futs):
            try:
                fut.result()
            except Exception:
                pass


def _get_crypto_spot_bias(
    question: str,
    strike_type: str = "",
    floor_strike: float | None = None,
    cap_strike: float | None = None,
) -> tuple[str | None, str]:
    """
    Cross-checks crypto Kalshi contracts with live Binance spot price,
    target distance, and 4H/15m trend momentum.
    """
    q = question.lower()
    coin = _detect_crypto_coin(q)
    target_sym = f"{coin}_USD" if coin else None

    if not target_sym:
        return None, ""

    try:
        metrics = _fetch_and_cache_crypto_spot(target_sym)
        if metrics is None:
            return None, ""
        bias, curr_spot, rsi_v, rvol_v = metrics
        coin_name = target_sym.split("_")[0]

        targets = _extract_all_target_prices(question)
        if floor_strike is not None and cap_strike is not None and floor_strike > 0 and cap_strike > floor_strike:
            targets = [float(floor_strike), float(cap_strike)]
        is_range_question = (
            strike_type == "between"
            or (len(targets) >= 2 and ("between" in q or " to " in q or "-" in q))
        )
        if is_range_question and len(targets) >= 2 and curr_spot > 0:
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

        is_bearish_question = (
            strike_type == "less"
            or any(w in q for w in ("below", "under", "dip", "drop", "crash", "less than", "or below"))
        )
        if not targets:
            if strike_type == "greater" and floor_strike is not None and floor_strike > 0:
                targets = [float(floor_strike)]
            elif strike_type == "less" and cap_strike is not None and cap_strike > 0:
                targets = [float(cap_strike)]
        target_price = targets[0] if targets else None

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


def _record_fetch_failure(report: dict | None, label: str) -> None:
    """Record a failed series/category fetch into a scan report (never silent)."""
    if report is None:
        return
    key = "failed_series" if label and label != "all" else "failed_categories"
    bucket = report.setdefault(key, [])
    if label not in bucket:
        bucket.append(label)
    report["complete"] = False


def _fetch_kalshi_markets_window(
    min_ts: int, max_ts: int, limit: int = 1000, report: dict | None = None
) -> list[dict]:
    """Fetch single-event Kalshi markets within a close window (excludes multi-leg parlays).

    Follows the API cursor for up to 4 pages when one is provided.
    """
    out: list[dict] = []
    cursor = ""
    for _page in range(4):
        params: dict[str, object] = {
            "status": "open",
            "mve_filter": "exclude",
            "min_close_ts": min_ts,
            "max_close_ts": max_ts,
            "limit": limit,
        }
        if cursor:
            params["cursor"] = cursor
        try:
            resp = _kalshi_http_get(KALSHI_MARKETS_URL, params=params, headers=_REQ_HEADERS, timeout=6.0)
            if resp.status_code != 200:
                _record_fetch_failure(report, "markets_window")
                break
            payload = resp.json()
            out.extend(payload.get("markets", []) or [])
            cursor = str(payload.get("cursor") or "")
            if not cursor:
                break
        except Exception as exc:
            print(f"[KalshiEngine] Window fetch error: {exc}")
            _record_fetch_failure(report, "markets_window")
            break
    return out


def _fetch_kalshi_series_markets(
    series_ticker: str, limit: int = 200, report: dict | None = None
) -> list[dict]:
    """Fetch open markets for a specific Kalshi series ticker (cursor-paginated, max 4 pages)."""
    out: list[dict] = []
    cursor = ""
    for _page in range(4):
        params: dict[str, object] = {"status": "open", "series_ticker": series_ticker, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        try:
            resp = _kalshi_http_get(KALSHI_MARKETS_URL, params=params, headers=_REQ_HEADERS, timeout=5.0)
            if resp.status_code != 200:
                _record_fetch_failure(report, series_ticker)
                break
            payload = resp.json()
            rows = payload.get("markets", []) or []
            for row in rows:
                if isinstance(row, dict):
                    row.setdefault("_series_ticker", series_ticker)
                    out.append(row)
            cursor = str(payload.get("cursor") or "")
            if not cursor:
                break
        except Exception as exc:
            print(f"[KalshiEngine] Series fetch error ({series_ticker}): {exc}")
            _record_fetch_failure(report, series_ticker)
            break
    return out


def _fetch_kalshi_events_with_markets(
    limit: int = 200, series_ticker: str = "", report: dict | None = None
) -> list[dict]:
    """Fetch open Kalshi events carrying category/title metadata plus nested markets.

    Follows the API cursor for up to 4 pages when one is provided. Non-200
    responses and exceptions are recorded into `report` instead of silently
    looking like an empty series.
    """
    out: list[dict] = []
    cursor = ""
    for _page in range(4):
        params: dict[str, object] = {"status": "open", "with_nested_markets": "true", "limit": limit}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if cursor:
            params["cursor"] = cursor
        try:
            resp = _kalshi_http_get(
                KALSHI_EVENTS_URL,
                params=params,
                headers=_REQ_HEADERS,
                timeout=4.0,
            )
            if resp.status_code != 200:
                _record_fetch_failure(report, series_ticker or "all")
                break
            payload = resp.json()
            for ev in payload.get("events", []) or []:
                if not isinstance(ev, dict):
                    continue
                ev_title = _strip_market_md(str(ev.get("title") or "").strip())
                ev_cat = str(ev.get("category") or "").strip()
                ev_series = str(ev.get("series_ticker") or series_ticker or "").strip()
                for m in ev.get("markets") or []:
                    if not isinstance(m, dict):
                        continue
                    m_copy = dict(m)
                    m_copy["_event_title"] = ev_title
                    m_copy["_event_category"] = ev_cat
                    m_copy["_live_kalshi_feed"] = True
                    if ev_series:
                        m_copy["_series_ticker"] = ev_series
                    out.append(m_copy)
            cursor = str(payload.get("cursor") or "")
            if not cursor:
                break
        except Exception as exc:
            label = series_ticker or "all"
            print(f"[KalshiEngine] Events fetch error ({label}): {exc}")
            _record_fetch_failure(report, label)
            break
    return out


def _fetch_kalshi_series_events(
    series_ticker: str, limit: int = 50, report: dict | None = None
) -> list[dict]:
    """Fetch open events + nested markets for a series so event titles match Goat Funded."""
    return _fetch_kalshi_events_with_markets(limit=limit, series_ticker=series_ticker, report=report)


def fetch_raw_kalshi_markets(
    limit: int = 100,
    query: str = "",
    allow_unverified: bool = False,
    report: dict | None = None,
) -> list[dict]:
    """
    Concurrently fetches live, open Kalshi markets from Goat Funded's verified
    series catalog (using pooled TLS connections). Fetch failures per
    series/category are recorded into `report` (complete=False) rather than
    silently producing a partial universe. `allow_unverified` only widens the
    fetch sweep; whitelist enforcement happens in the scan layer.
    """
    clean_q = query.strip().lower()
    cache_key = f"kalshi:{limit}:{clean_q}:{int(bool(allow_unverified))}"
    now = time.time()
    if cache_key in _MARKET_CACHE:
        cached_entry = _MARKET_CACHE[cache_key]
        ts, cached_list = cached_entry[0], cached_entry[1]
        if now - ts < 20.0 and cached_list:
            if report is not None and len(cached_entry) > 2 and isinstance(cached_entry[2], dict):
                for k in ("complete", "failed_series", "failed_categories"):
                    if k in cached_entry[2]:
                        report[k] = list(cached_entry[2][k]) if isinstance(cached_entry[2][k], list) else cached_entry[2][k]
            return cached_list

    section_key = _resolve_section_key(clean_q)
    if not section_key and clean_q:
        for sec_k, (_, _, kw_list) in _SECTION_TAG_MAP.items():
            if _contains_keyword(clean_q, kw_list) or clean_q in kw_list:
                section_key = sec_k
                break

    tasks: list[tuple] = []
    if section_key and section_key in _SECTION_TAG_MAP:
        for series_ticker in _SECTION_TAG_MAP[section_key][0]:
            tasks.append((_fetch_kalshi_series_events, series_ticker, 50, report))
        if section_key == "weather":
            tasks.append((_fetch_kalshi_events_with_markets, 200, "", report))
    elif clean_q:
        # Custom keyword search (e.g. '/poly buffalo'): sweep curated verified
        # series plus open events for coverage; the scan layer enforces the
        # Goat whitelist on everything returned unless allow_unverified.
        for flagship_series in _DEFAULT_GOAT_FUNDED_SCAN_SERIES:
            tasks.append((_fetch_kalshi_series_events, flagship_series, 50, report))
        tasks.append((_fetch_kalshi_events_with_markets, 200, "", report))
    else:
        for flagship_series in _DEFAULT_GOAT_FUNDED_SCAN_SERIES:
            tasks.append((_fetch_kalshi_series_events, flagship_series, 50, report))

    raw_batches: list[list[dict]] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(tasks)))) as pool:
        futs = [pool.submit(fn, *args) for fn, *args in tasks]
        for fut in as_completed(futs):
            try:
                batch = fut.result()
                if batch:
                    raw_batches.append(batch)
            except Exception:
                pass

    # Merge batches while preserving event metadata if a market appears in both /events and /markets
    by_ticker: dict[str, dict] = {}
    event_meta_by_ev_ticker: dict[str, tuple[str, str, str]] = {}
    for batch in raw_batches:
        for m in batch:
            ev_t = str(m.get("event_ticker") or "").strip()
            if ev_t and m.get("_event_title"):
                event_meta_by_ev_ticker[ev_t] = (
                    str(m.get("_event_title") or ""),
                    str(m.get("_event_category") or ""),
                    str(m.get("_series_ticker") or ""),
                )

    for batch in raw_batches:
        for m in batch:
            ticker = str(m.get("ticker") or m.get("id") or "").strip()
            if not ticker or ticker.startswith("KXMVECROSS") or m.get("mve_collection_ticker"):
                continue
            existing = by_ticker.get(ticker)
            if existing is None:
                m_copy = dict(m)
                ev_t = str(m_copy.get("event_ticker") or "").strip()
                if ev_t in event_meta_by_ev_ticker and not m_copy.get("_event_title"):
                    et, ec, es = event_meta_by_ev_ticker[ev_t]
                    m_copy["_event_title"] = et
                    if ec:
                        m_copy["_event_category"] = ec
                    if es:
                        m_copy["_series_ticker"] = es
                by_ticker[ticker] = m_copy
            else:
                # Merge richer event metadata if present
                for k in ("_event_title", "_event_category", "_series_ticker"):
                    if m.get(k) and not existing.get(k):
                        existing[k] = m[k]

    collected = list(by_ticker.values())
    if collected:
        _MARKET_CACHE[cache_key] = (
            now,
            collected,
            {
                "complete": bool(report.get("complete", True)) if report else True,
                "failed_series": list(report.get("failed_series", [])) if report else [],
                "failed_categories": list(report.get("failed_categories", [])) if report else [],
            },
        )
    return collected


fetch_raw_polymarket_markets = fetch_raw_kalshi_markets


def _extract_candle_price(candle: dict) -> float | None:
    """Extract midpoint/close price in dollars from one Kalshi candlestick."""
    if not isinstance(candle, dict):
        return None
    price_obj = candle.get("price") or {}
    c_close = _safe_float(price_obj.get("close_dollars"), -1.0)
    if 0.0 < c_close < 1.0:
        return c_close
    yb = _safe_float((candle.get("yes_bid") or {}).get("close_dollars"), -1.0)
    ya = _safe_float((candle.get("yes_ask") or {}).get("close_dollars"), -1.0)
    if 0.0 < yb <= ya < 1.0 and (ya - yb) <= 0.15:
        return round((yb + ya) / 2.0, 4)
    prev_p = _safe_float(price_obj.get("previous_dollars"), -1.0)
    if 0.0 < prev_p < 1.0:
        return prev_p
    return None


def _fetch_kalshi_candlestick_momentum(raw: dict) -> tuple[float, float, float]:
    """
    Fetch 7d hourly Kalshi candlesticks for a liquid candidate to recover
    (hour_change, day_change, week_change) in dollars. Cached for 15 minutes.
    """
    ticker = str(raw.get("ticker") or raw.get("id") or "").strip()
    if not ticker:
        return 0.0, 0.0, 0.0

    now = time.time()
    cached = _CANDLE_MOM_CACHE.get(ticker)
    if cached and (now - cached[0]) < 900.0:
        return cached[1]

    yb = _safe_float(raw.get("yes_bid_dollars"), -1.0)
    ya = _safe_float(raw.get("yes_ask_dollars"), -1.0)
    curr_yes = (yb + ya) / 2.0 if (0.0 < yb <= ya < 1.0) else _safe_float(raw.get("last_price_dollars"), 0.5)
    prev_day = _safe_float(raw.get("previous_price_dollars"), -1.0)
    fallback_day = round(curr_yes - prev_day, 4) if 0.0 < prev_day < 1.0 else 0.0

    series_ticker = str(
        raw.get("_series_ticker")
        or raw.get("series_ticker")
        or str(raw.get("event_ticker") or ticker).split("-")[0]
    ).strip()
    if not series_ticker:
        return 0.0, fallback_day, 0.0

    end_ts = int(now)
    start_ts = end_ts - 7 * 86400
    hour_chg = 0.0
    day_chg = fallback_day
    week_chg = 0.0

    fetched_ok = False
    try:
        resp = _kalshi_http_get(
            f"{KALSHI_BASE_URL}/series/{series_ticker}/markets/{ticker}/candlesticks",
            params={"start_ts": start_ts, "end_ts": end_ts, "period_interval": 60},
            headers=_REQ_HEADERS,
            timeout=2.4,
        )
        if resp.status_code == 200:
            fetched_ok = True
            candles = resp.json().get("candlesticks", []) or []
            pts: list[tuple[int, float]] = []
            for c in candles:
                p = _extract_candle_price(c)
                ts = int(c.get("end_period_ts") or 0)
                if p is not None and ts > 0:
                    pts.append((ts, p))
            if pts:
                latest_ts, latest_p = pts[-1]
                # Find price ~1h ago (at least 45m prior to latest bar if available)
                p_1h = None
                for ts_i, p_i in reversed(pts[:-1]):
                    if latest_ts - ts_i >= 2700:
                        p_1h = p_i
                        break
                if p_1h is not None:
                    hour_chg = round(curr_yes - p_1h, 4)

                # Find price ~24h ago
                p_24h = None
                target_24h = end_ts - 86400
                best_diff = 10**9
                for ts_i, p_i in pts:
                    d = abs(ts_i - target_24h)
                    if d < best_diff and ts_i <= end_ts - 18 * 3600:
                        best_diff = d
                        p_24h = p_i
                if p_24h is not None:
                    day_chg = round(curr_yes - p_24h, 4)

                # Earliest point in the 7d window
                if end_ts - pts[0][0] >= 36 * 3600:
                    week_chg = round(curr_yes - pts[0][1], 4)
    except Exception:
        pass

    result = (hour_chg, day_chg, week_chg)
    if fetched_ok:
        _CANDLE_MOM_CACHE[ticker] = (now, result)
    return result


def _enrich_candidates_with_candles(markets_list: list[dict], max_enrich: int = 26) -> None:
    """Enrich top Sports and every non-Sports category concurrently with 1h/24h/7d candle momentum."""
    now = time.time()
    for m in markets_list:
        if "_kalshi_mom" in m:
            continue
        ticker = str(m.get("ticker") or m.get("id") or "").strip()
        if ticker and ticker in _CANDLE_MOM_CACHE:
            ts_c, mom_c = _CANDLE_MOM_CACHE[ticker]
            if (now - ts_c) < 900.0:
                m["_kalshi_mom"] = mom_c

    sports_fetch: list[dict] = []
    sports_ser_counts: dict[str, int] = {}
    other_fetch: list[dict] = []
    other_cat_counts: dict[str, int] = {}
    per_event_counts: dict[str, int] = {}
    sports_cap = min(9, max(1, max_enrich // 2)) if max_enrich >= 8 else max_enrich
    other_cap = max(1, max_enrich - sports_cap)

    for m in markets_list:
        if any(k in m for k in ("_kalshi_mom", "oneHourPriceChange", "oneWeekPriceChange")):
            continue
        ticker = str(m.get("ticker") or m.get("id") or "")
        if not ticker or ticker.startswith("KXMVECROSS"):
            continue
        ev_key = str(m.get("event_ticker") or ticker.split("-")[0])
        if per_event_counts.get(ev_key, 0) >= 2:
            continue
        det_cat = _detect_category(f"{m.get('title') or m.get('question') or ''} {m.get('yes_sub_title') or ''}", m)
        if det_cat == "Sports":
            ser_k = _extract_series_prefix(m)
            if len(sports_fetch) < sports_cap and sports_ser_counts.get(ser_k, 0) < 4:
                per_event_counts[ev_key] = per_event_counts.get(ev_key, 0) + 1
                sports_ser_counts[ser_k] = sports_ser_counts.get(ser_k, 0) + 1
                sports_fetch.append(m)
        else:
            if len(other_fetch) < other_cap and other_cat_counts.get(det_cat, 0) < 4:
                per_event_counts[ev_key] = per_event_counts.get(ev_key, 0) + 1
                other_cat_counts[det_cat] = other_cat_counts.get(det_cat, 0) + 1
                other_fetch.append(m)

    to_fetch: list[dict] = (sports_fetch[:sports_cap] + other_fetch[:other_cap])[:max_enrich]
    if len(to_fetch) < max_enrich:
        chosen_ids = {id(x) for x in to_fetch}
        for m in markets_list:
            if id(m) in chosen_ids or any(k in m for k in ("_kalshi_mom", "oneHourPriceChange", "oneWeekPriceChange")):
                continue
            ticker = str(m.get("ticker") or m.get("id") or "")
            if not ticker or ticker.startswith("KXMVECROSS"):
                continue
            to_fetch.append(m)
            if len(to_fetch) >= max_enrich:
                break

    if not to_fetch:
        return

    with ThreadPoolExecutor(max_workers=8) as pool:
        fut_map = {pool.submit(_fetch_kalshi_candlestick_momentum, m): m for m in to_fetch}
        for fut in as_completed(fut_map):
            m = fut_map[fut]
            try:
                res_mom = fut.result()
                m["_kalshi_mom"] = res_mom
            except Exception:
                pass


def _build_clean_kalshi_question(raw: dict) -> tuple[str, str, str, str]:
    """Build clean question, Goat Funded event_title, group_item, and option_label."""
    base_title = _strip_market_md(str(raw.get("title") or raw.get("question") or "").strip())
    yes_sub = _strip_market_md(str(raw.get("yes_sub_title") or raw.get("subtitle") or "").strip())
    ev_title = _strip_market_md(str(raw.get("_event_title") or raw.get("event_title") or "").strip())
    strike_type = str(raw.get("strike_type") or "").strip().lower()

    if yes_sub and yes_sub.lower() not in ("yes", "no") and yes_sub.lower() not in base_title.lower():
        question = f"{base_title} ({yes_sub})"
    else:
        question = base_title

    if ev_title and "vs" in ev_title.lower() and ev_title.lower() not in question.lower() and len(question) < 42:
        question = f"{question} — {ev_title}"

    if not ev_title:
        ev_title = question

    option_label = ""
    if yes_sub and yes_sub.lower() not in ("yes", "no"):
        if yes_sub.lower() != ev_title.lower():
            option_label = yes_sub

    # Mark multi-choice group row only on candidate/team races, NOT on directional numeric strikes
    group_item = ""
    if yes_sub and yes_sub.lower() not in ("yes", "no") and strike_type not in ("greater", "less", "greater_or_equal", "less_or_equal", "between"):
        if ev_title and ev_title.lower() != base_title.lower() and "vs" not in ev_title.lower():
            group_item = yes_sub
        elif "who will win" in base_title.lower() or "next " in base_title.lower():
            group_item = yes_sub

    return question, ev_title, group_item, option_label


def _extract_prices_vol_and_horizon(
    raw: dict,
    allow_relaxed: bool,
    preferred_side: str | None,
) -> dict | None:
    """Normalize and validate Kalshi price, spread, volume, OI, and close horizon.

    Strict thresholds always apply. `allow_relaxed` is accepted for backward
    compatibility but ignored: standards are never silently lowered to fill a
    quota. `preferred_side` does not bypass expiry/price/spread checks.
    Entry prices are ASK prices (YES ask = ya, NO ask = 1 - yb), never midpoints.
    """
    allow_relaxed = False  # strict-only; parameter kept for caller compatibility
    status = str(raw.get("status") or "").strip().lower()
    if status in {"closed", "settled", "finalized", "determined", "inactive"}:
        return None
    if raw.get("closed") is True or raw.get("active") is False or raw.get("acceptingOrders") is False:
        return None

    market_id = str(raw.get("ticker") or raw.get("id") or "").strip()
    if not market_id or market_id.startswith("KXMVECROSS") or raw.get("mve_collection_ticker"):
        return None

    # Validate true maturity / expiration horizon (prefer expected_expiration_time over +45h padded close_time)
    days_to_end: float | None = None
    close_ts = 0.0
    now_ts = time.time()
    min_secs_left = 1800
    exp_ts = _parse_iso_ts(raw.get("expected_expiration_time") or raw.get("expiration_time"))
    cls_ts = _parse_iso_ts(raw.get("close_time") or raw.get("endDate"))
    # Expiry checks apply even when a side is explicitly preferred.
    if exp_ts is not None and exp_ts < (now_ts + min_secs_left):
        return None
    if cls_ts is not None and cls_ts < (now_ts + min_secs_left):
        return None

    # Quote-age check: if the payload carries a quote/update timestamp and it
    # is stale (>10 min) or implausibly future-dated, do not signal on it.
    for _qkey in ("quote_time", "quote_timestamp", "last_quote_time", "quote_ts"):
        _qval = raw.get(_qkey)
        if _qval is None or _qval == "":
            continue
        _qts = _parse_iso_ts(_qval)
        if _qts is None:
            _qnum = _safe_float(_qval, -1.0)
            if _qnum > 1e12:  # epoch milliseconds
                _qnum /= 1000.0
            _qts = _qnum if _qnum > 0 else None
        if _qts is not None and ((now_ts - _qts) > 600.0 or (_qts - now_ts) > 600.0):
            return None
        break
    chosen_ts = _extract_true_maturity_ts(raw)
    if chosen_ts is not None:
        close_ts = float(chosen_ts)
        days_to_end = (close_ts - now_ts) / 86400.0

    # Extract YES/NO bid/ask from Kalshi dollars (or legacy outcomePrices fallback).
    # Entry price for a side is its ASK: YES ask = ya, NO ask = 1 - yb.
    # Bids (exit side): YES bid = yb, NO bid = 1 - ya.
    yb = _safe_float(raw.get("yes_bid_dollars"), -1.0)
    ya = _safe_float(raw.get("yes_ask_dollars"), -1.0)
    yes_ask_sz = -1.0
    no_ask_sz = -1.0
    if yb >= 0 and ya >= 0:
        if yb <= 0.02 or ya >= 0.98 or ya < yb:
            return None
        yes_bid, yes_ask = round(yb, 4), round(ya, 4)
        no_bid, no_ask = round(1.0 - ya, 4), round(1.0 - yb, 4)
        spread = round(ya - yb, 4)
        # Depth on the ASK side of each tradeable side. Buying NO consumes YES
        # bids, so NO ask size falls back to yes_bid_size when not reported.
        yes_ask_sz = _safe_float(raw.get("yes_ask_size_fp"), -1.0)
        no_ask_sz = _safe_float(raw.get("no_ask_size_fp"), -1.0)
        if no_ask_sz < 0:
            no_ask_sz = _safe_float(raw.get("yes_bid_size_fp"), -1.0)
        # If both sides' ask depth is known and neither can fill >=10 contracts, reject.
        if yes_ask_sz >= 0 and no_ask_sz >= 0 and yes_ask_sz < 10.0 and no_ask_sz < 10.0:
            return None
    else:
        prices = _parse_json_list(raw.get("outcomePrices"))
        if len(prices) < 2:
            return None
        yes_mid = _safe_float(prices[0], -1.0)
        no_mid = _safe_float(prices[1], -1.0)
        if not (0.01 < yes_mid < 0.99 and 0.01 < no_mid < 0.99):
            return None
        best_bid = _safe_float(raw.get("bestBid"), yes_mid)
        best_ask = _safe_float(raw.get("bestAsk"), yes_mid)
        if best_ask < best_bid:
            return None
        yes_bid, yes_ask = round(best_bid, 4), round(best_ask, 4)
        no_bid, no_ask = round(1.0 - best_ask, 4), round(1.0 - best_bid, 4)
        spread = round(best_ask - best_bid, 4)

    yes_price = yes_ask   # entry (ask) price for YES
    no_price = no_ask     # entry (ask) price for NO
    yes_mid = round((yes_bid + yes_ask) / 2.0, 4)  # momentum comparisons only

    # Keep all signals in the 38c-74c ask-price band (blocks <38c cheap longshot traps)
    min_p = 0.38
    max_p = 0.74
    if not ((min_p <= yes_price <= max_p) or (min_p <= no_price <= max_p)):
        return None

    if spread > 0.04:
        return None

    # 24h volume must be 24h volume: a reported 0 must not fall through to
    # lifetime volume (volume_fp), and lifetime volume alone does not qualify.
    vol_24h = 0.0
    for _vkey in ("volume_24h_fp", "volume_24h", "volume24hr"):
        if raw.get(_vkey) is not None and raw.get(_vkey) != "":
            vol_24h = _safe_float(raw.get(_vkey), 0.0)
            break
    liquidity = _safe_float(raw.get("open_interest_fp") or raw.get("liquidity_dollars") or raw.get("liquidityNum") or raw.get("liquidity") or 0.0)
    if vol_24h < 1500.0 or liquidity < 1000.0:
        return None

    # Momentum is YES-side price change. Track whether any real momentum data
    # exists: the sports fade gate must not guess when it does not.
    momentum_available = False
    if "_kalshi_mom" in raw and isinstance(raw["_kalshi_mom"], tuple):
        hour_change, day_change, week_change = raw["_kalshi_mom"]
        momentum_available = True
    elif market_id in _CANDLE_MOM_CACHE and (time.time() - _CANDLE_MOM_CACHE[market_id][0]) < 900.0:
        hour_change, day_change, week_change = _CANDLE_MOM_CACHE[market_id][1]
        momentum_available = True
    else:
        prev_p = _safe_float(raw.get("previous_price_dollars"), -1.0)
        default_day = round(yes_mid - prev_p, 4) if 0.0 < prev_p < 1.0 else 0.0
        hour_change = _safe_float(raw.get("oneHourPriceChange"), 0.0)
        day_change = _safe_float(raw.get("oneDayPriceChange"), default_day)
        week_change = _safe_float(raw.get("oneWeekPriceChange"), 0.0)
        momentum_available = (
            any(raw.get(k) is not None for k in
                ("oneHourPriceChange", "oneDayPriceChange", "oneWeekPriceChange"))
            or 0.0 < prev_p < 1.0
        )

    # Prop-firm horizon limit: never trap funds in 2045/2099 contracts, while allowing
    # Kalshi's 1-3yr administrative contingency close_time on verified Goat Funded futures/awards.
    ser_pref = _extract_series_prefix(raw)
    if ser_pref in _GOAT_FUNDED_VERIFIED_SERIES or ser_pref in _GOAT_FUNDED_1DAY_GAME_SERIES:
        max_days = 1150.0
    else:
        max_days = 45.0
    if days_to_end is not None and days_to_end > max_days:
        return None

    return {
        "market_id": market_id,
        "yes_price": yes_price,
        "no_price": no_price,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "yes_ask_size": yes_ask_sz,
        "no_ask_size": no_ask_sz,
        "momentum_available": momentum_available,
        "spread": spread,
        "vol_24h": vol_24h,
        "liquidity": liquidity,
        "hour_change": hour_change,
        "day_change": day_change,
        "week_change": week_change,
        "days_to_end": days_to_end,
        "close_ts": close_ts,
        "min_p": min_p,
        "max_p": max_p,
    }


def evaluate_kalshi_market(
    raw: dict,
    check_crypto_live: bool = False,
    allow_relaxed: bool = False,
    preferred_side: str | None = None,
    allow_novelty: bool = False,
) -> PolymarketSignal | None:
    """
    Scores a Kalshi market contract and returns a signal with a setup score
    (stored in `confidence` for compatibility; not a win probability), ask
    entry price, TP1, TP2, and Stop Loss. No fair value/edge is modelled:
    fair_price == entry_price and edge_pct == 0. `allow_relaxed` is accepted
    for compatibility but ignored (strict-only). Sports picks are true fades:
    BUY NO only into rising YES hype, with known near-term maturity.
    """
    allow_relaxed = False
    question, ev_title, group_item, option_label = _build_clean_kalshi_question(raw)
    if not question:
        return None

    norm = _extract_prices_vol_and_horizon(raw, allow_relaxed=allow_relaxed, preferred_side=preferred_side)
    if not norm:
        return None

    market_id = norm["market_id"]
    yes_price = norm["yes_price"]
    no_price = norm["no_price"]
    spread = norm["spread"]
    vol_24h = norm["vol_24h"]
    liquidity = norm["liquidity"]
    hour_change = norm["hour_change"]
    day_change = norm["day_change"]
    week_change = norm["week_change"]
    days_to_end = norm["days_to_end"]
    min_p = norm["min_p"]
    max_p = norm["max_p"]

    category = _detect_category(question, raw)
    if not allow_novelty and category == "Entertainment":
        return None
    strike_type = str(raw.get("strike_type") or "").strip().lower()

    # Sports maturity gate: unknown maturity never passes, and long-dated
    # sports futures cannot masquerade as 1-day picks. Verified single-game
    # series get up to 7 days; everything else sports must mature within 2.
    if category == "Sports":
        if days_to_end is None or days_to_end <= 0:
            return None
        ser_pref = _extract_series_prefix(raw)
        max_sports_days = 7.0 if ser_pref in _GOAT_FUNDED_VERIFIED_GAME_SERIES else 2.0
        if days_to_end > max_sports_days:
            return None

    vol_liq_ratio = vol_24h / max(liquidity, 1000.0)
    if vol_liq_ratio >= 1.5:
        vol_bonus = min(9.0, 4.0 + vol_liq_ratio * 1.4)
        vol_reason = f"Heavy contract turnover ({vol_liq_ratio:.1f}x Vol/OI)"
    elif vol_24h >= 50000:
        vol_bonus = 6.0
        vol_reason = f"Deep Kalshi volume ({vol_24h:,.0f} contracts/24h)"
    elif vol_24h >= 10000:
        vol_bonus = 4.0
        vol_reason = f"Active order flow ({vol_24h:,.0f} contracts/24h)"
    else:
        vol_bonus = 2.0
        vol_reason = f"Liquid Kalshi market ({vol_24h:,.0f} contracts/24h)"

    pref = preferred_side.strip().upper() if preferred_side else None
    crypto_side: str | None = None
    crypto_reason: str = ""
    crypto_checked = False

    floor_s = _safe_float(raw.get("floor_strike"), 0.0)
    cap_s = _safe_float(raw.get("cap_strike"), 0.0)

    def _ensure_crypto_bias() -> tuple[str | None, str]:
        nonlocal crypto_side, crypto_reason, crypto_checked
        if not crypto_checked:
            crypto_checked = True
            if check_crypto_live and category == "Crypto":
                crypto_side, crypto_reason = _get_crypto_spot_bias(
                    question,
                    strike_type=strike_type,
                    floor_strike=floor_s if floor_s > 0 else None,
                    cap_strike=cap_s if cap_s > 0 else None,
                )
        return crypto_side, crypto_reason

    passing_candidates: list[dict] = []
    for side_cand, p_cand, bid_cand, ask_sz_cand, h_mom, d_mom, w_mom in (
        ("YES", yes_price, norm["yes_bid"], norm["yes_ask_size"], hour_change, day_change, week_change),
        ("NO", no_price, norm["no_bid"], norm["no_ask_size"], -hour_change, -day_change, -week_change),
    ):
        if pref and side_cand != pref:
            continue
        if p_cand < min_p or p_cand > max_p:
            continue
        # Ask-side depth: if reported and under 10 contracts, this side cannot fill.
        if ask_sz_cand is not None and ask_sz_cand >= 0 and ask_sz_cand < 10.0:
            continue
        # Automated sports signals are BUY NO fades only (explicit YES override allowed).
        if category == "Sports" and side_cand == "YES" and pref != "YES":
            continue

        cand_reasons: list[str] = [vol_reason]
        score = 52.0 + vol_bonus
        is_sports_fade = category == "Sports" and side_cand == "NO"

        if is_sports_fade:
            # TRUE FADE: buy NO while YES has recently risen (hype), while the
            # NO ask is still in the 38-74c band (checked above) — i.e. before
            # a YES collapse makes NO expensive. This deliberately does NOT
            # require NO momentum to already be up. No momentum data = no fade.
            if not norm["momentum_available"]:
                continue
            yes_risen = day_change >= 0.015 or hour_change >= 0.01 or week_change >= 0.025
            if not yes_risen:
                continue
            if day_change <= -0.01 or hour_change <= -0.025:
                continue  # YES already collapsing; the fade entry is gone
            fade_strength = max(day_change, week_change / 2.0, hour_change)
            score += 8.0 + min(9.0, fade_strength * 100.0)
            if hour_change >= 0.01:
                score += 2.5
            cand_reasons.insert(
                0,
                f"Fade: buying NO into rising YES hype "
                f"(YES {day_change * 100:+.1f}¢ 24h / {week_change * 100:+.1f}¢ 7d)",
            )
        else:
            # Momentum path (non-sports, or explicit sports YES override).
            if h_mom <= -0.025:
                continue
            if d_mom < -0.01 or w_mom < -0.02:
                continue
            if group_item and side_cand == "NO" and d_mom < 0.025:
                continue

            if 0.52 <= p_cand <= max_p:
                c_side, _ = _ensure_crypto_bias()
                has_leader_mom = (d_mom >= 0.015 or w_mom >= 0.025)
                has_crypto_edge = (c_side == side_cand)
                if not (has_leader_mom or has_crypto_edge):
                    continue
                score += 8.0
                cand_reasons.append(f"Momentum leader ({p_cand * 100:.0f}¢ ask)")
            else:
                if d_mom >= 0.025 and w_mom >= 0.02:
                    score += 7.0
                    cand_reasons.append(f"Momentum breakout contender surging +{d_mom * 100:.1f}¢ (24h)")
                elif d_mom >= 0.015 and vol_24h >= 5000:
                    score += 6.5
                    cand_reasons.append(f"Momentum breakout contender gaining +{d_mom * 100:.1f}¢ on strong volume")
                else:
                    continue

            if d_mom >= 0.02:
                score += min(9.0, d_mom * 100.0)
                if f"+{d_mom * 100:.1f}¢" not in " ".join(cand_reasons):
                    cand_reasons.append(f"{side_cand} odds surging +{d_mom * 100:.1f}¢ (24h)")
            elif d_mom >= 0.005:
                score += 2.5

            if h_mom >= 0.015:
                score += 2.5

            if w_mom >= 0.04:
                score += min(6.0, w_mom * 50.0)
                cand_reasons.append(f"7d trend +{w_mom * 100:.1f}¢")
            elif w_mom >= 0.005:
                score += 2.0

        # Maturity is reported for context but adds NO score points: ranking
        # uses it only as a tiebreak, so it is never double-counted.
        if days_to_end is not None and 0.0 < days_to_end <= 1.5:
            hrs_left = max(1, int(round(days_to_end * 24.0)))
            cand_reasons.append(f"1-day fast maturity (~{hrs_left}h left)")
        elif days_to_end is not None and 1.5 < days_to_end <= 14.0:
            cand_reasons.append(f"Short-term maturity ({max(1, int(round(days_to_end)))}d left)")

        if spread <= 0.015 and liquidity >= 10000:
            score += 3.0
            cand_reasons.append(f"Tight Kalshi spread ({spread * 100:.1f}¢)")

        passing_candidates.append({
            "side": side_cand,
            "entry": round(p_cand, 4),
            "bid": round(bid_cand, 4),
            "ask": round(p_cand, 4),
            "score": score,
            "reasons": cand_reasons,
        })

    if not passing_candidates:
        return None

    crypto_side, crypto_reason = _ensure_crypto_bias()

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
                "bid": cand["bid"],
                "ask": cand["ask"],
                "confidence": cand_conf,
                "reasons": reasons_list,
            }

    if not best_candidate:
        return None

    side = best_candidate["side"]
    action = f"BUY {side}"
    entry = best_candidate["entry"]
    confidence = best_candidate["confidence"]
    reasons = best_candidate["reasons"]

    # No probability model exists, so no fair value or edge is claimed.
    fair_price = entry
    edge_pct = 0.0

    risk_dist = max(0.08, min(0.15, round(entry * 0.24, 3)))
    sl = max(0.05, round(entry - risk_dist, 3))
    actual_risk = max(0.04, entry - sl)

    tp1 = min(0.93, round(entry + max(actual_risk * 1.15, (1.0 - entry) * 0.42), 3))
    tp2 = min(0.97, round(entry + max(actual_risk * 1.85, (1.0 - entry) * 0.72), 3))

    if (tp1 - entry) < (actual_risk * 0.98):
        return None

    tp1_roi = round(((tp1 - entry) / entry) * 100.0, 1)
    tp2_roi = round(((tp2 - entry) / entry) * 100.0, 1)
    sl_roi = round(((sl - entry) / entry) * 100.0, 1)

    if not reasons:
        reasons.append(f"Liquid Kalshi book, {side} ask {entry * 100:.0f}¢")

    ev_ticker, ser_ticker = _infer_kalshi_event_and_series(
        market_id,
        event_ticker=str(raw.get("event_ticker") or ""),
        series_ticker=str(raw.get("_series_ticker") or raw.get("series_ticker") or ""),
    )
    series_title = str(raw.get("_series_title") or "").strip()
    if not series_title and ser_ticker:
        cached_st = _SERIES_TITLE_CACHE.get(ser_ticker.upper())
        if cached_st and (time.time() - cached_st[0]) < _SERIES_TITLE_TTL_SECONDS:
            series_title = cached_st[1]
    url_slug = _kalshi_slugify(series_title or ev_title, fallback=ser_ticker or ev_ticker)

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
        slug=url_slug,
        event_title=ev_title,
        group_item=group_item,
        close_ts=float(norm.get("close_ts") or 0.0),
        event_ticker=ev_ticker,
        series_ticker=ser_ticker,
        series_title=series_title,
        option_label=option_label,
        bid_price=float(best_candidate["bid"]),
        ask_price=float(best_candidate["ask"]),
        spread=float(spread),
        signal_ts=time.time(),
    )
    _SIGNALS_BY_MARKET_ID[market_id] = sig
    _SIGNALS_TS_BY_MARKET_ID[market_id] = time.time()
    return sig


evaluate_polymarket_market = evaluate_kalshi_market


def _factor_key(sig: PolymarketSignal) -> str:
    """Correlation factor for a pick: max 2 picks per factor in final selection.

    Derived from the underlying (BTC/ETH/SOL, Fed, CPI, equity index, gold/oil,
    politics series, sports league/series), not from the individual contract,
    so e.g. three BTC strikes or three Fed contracts cannot stack as if
    independent bets.
    """
    series = (sig.series_ticker or sig.market_id.split("-", 1)[0]).upper()
    text = f"{sig.question} {sig.event_title}".lower()
    if sig.category == "Sports":
        return f"SPORT:{series}"
    coin = _detect_crypto_coin(text)
    if coin is None:
        for prefix, sym in (("KXBTC", "BTC"), ("KXETH", "ETH"), ("KXSOL", "SOL"),
                            ("KXXRP", "XRP"), ("KXDOGE", "DOGE")):
            if series.startswith(prefix):
                coin = sym
                break
    if coin is not None:
        return f"CRYPTO:{coin}"
    if series.startswith(("KXFED", "KXRATECUT")) or _contains_keyword(
        text, ("fed", "federal reserve", "rate cut", "interest rate")
    ):
        return "MACRO:FED"
    if series.startswith("KXCPI") or _contains_keyword(text, ("cpi", "inflation")):
        return "MACRO:CPI"
    if series.startswith("KXINX") or _contains_keyword(text, ("s&p", "spx")):
        return "EQUITY:SPX"
    if series.startswith("KXNASDAQ") or _contains_keyword(text, ("nasdaq",)):
        return "EQUITY:NASDAQ"
    if series.startswith("KXGOLD") or _contains_keyword(text, ("gold",)):
        return "COMMODITY:GOLD"
    if series.startswith(("KXWTI", "KXAAAGAS")) or _contains_keyword(text, ("oil", "gas prices")):
        return "COMMODITY:OIL"
    if sig.category == "Politics":
        return f"POLITICS:{series}"
    return f"{sig.category.upper()}:{series}"


def _build_family_key(sig: PolymarketSignal, event_ticker_by_id: dict[str, str]) -> tuple[str, str]:
    """Return `(event_key, correlation_family_key)` to prevent correlated props/strikes duplicating slots."""
    ev_t = sig.event_ticker or event_ticker_by_id.get(sig.market_id, "")
    ev_key = ev_t or re.sub(r"[^a-z0-9]", "", sig.question.lower())[:45]
    q_low = sig.question.lower()
    family_key = ev_key
    coin_sym = _detect_crypto_coin(q_low)
    if ev_t and "-" in ev_t and sig.category == "Sports":
        match_token = ev_t.split("-", 1)[1]
        if len(match_token) >= 6:
            family_key = f"game:{match_token}"
    elif coin_sym is not None:
        m_date = re.search(
            r"\b(jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|aug|august|sep|september|oct|october|nov|november|dec|december)\s+\d{1,2}\b",
            q_low,
        )
        if m_date:
            family_key = f"crypto_day:{coin_sym.lower()}:{m_date.group(0)}"
    return ev_key, family_key


def _try_take_signal(
    sig: PolymarketSignal,
    seen_families: set[str],
    event_ticker_by_id: dict[str, str],
    factor_counts: dict[str, int] | None = None,
    max_per_factor: int = 2,
) -> bool:
    """Take `sig` if its event/family is new and its correlation factor is under cap."""
    ev_key, family_key = _build_family_key(sig, event_ticker_by_id)
    if ev_key in seen_families or family_key in seen_families:
        return False
    factor = _factor_key(sig)
    if factor_counts is not None and factor_counts.get(factor, 0) >= max_per_factor:
        return False
    seen_families.add(ev_key)
    seen_families.add(family_key)
    if factor_counts is not None:
        factor_counts[factor] = factor_counts.get(factor, 0) + 1
    return True


def _pick_diversified_non_sports(
    pool: list[PolymarketSignal],
    target_count: int,
    seen_families: set[str],
    event_ticker_by_id: dict[str, str],
    now_ts: float | None = None,
    factor_counts: dict[str, int] | None = None,
) -> list[PolymarketSignal]:
    """
    Select up to `target_count` non-Sports picks from a quality-ranked pool
    (setup score primary; the caller sorts, maturity is only a tiebreak),
    balancing breadth across categories and capping correlation factors.
    Fewer than target_count is fine: standards are never relaxed to fill.
    """
    selected: list[PolymarketSignal] = []
    cat_counts: dict[str, int] = {}
    non_sports = [s for s in pool if s.category != "Sports"]

    for cap_per_cat in (1, 2, 999):
        if len(selected) >= target_count:
            break
        for sig in non_sports:
            if len(selected) >= target_count:
                break
            if sig in selected:
                continue
            if cat_counts.get(sig.category, 0) >= cap_per_cat:
                continue
            if not _try_take_signal(sig, seen_families, event_ticker_by_id, factor_counts):
                continue
            cat_counts[sig.category] = cat_counts.get(sig.category, 0) + 1
            selected.append(sig)

    return selected


def _scan_kalshi_signals_impl(
    query: str = "",
    limit: int = 10,
    min_confidence: int = 70,
    user_id: int | str | None = None,
    bet_size: float = 10.0,
    allow_unverified: bool = False,
) -> tuple[str, list[PolymarketSignal], dict]:
    """Strict-only Kalshi scan. Returns (message, signals, report).

    Standards are never relaxed to fill a quota: fewer than `limit` picks is
    a valid result. Novelty/entertainment stays banned. Custom queries still
    enforce the Goat whitelist unless allow_unverified=True, in which case
    picks are labelled not Goat-verified. Ranking is setup-score primary,
    maturity only a tiebreak; max 2 picks per correlation factor.
    """
    clean_query = query.strip().lower()
    report: dict = {
        "complete": True,
        "failed_series": [],
        "failed_categories": [],
        "failed": [],
        "strict_count": 0,
        "returned_count": 0,
        "note": "",
        "allow_unverified": bool(allow_unverified),
        "goat_verified": not allow_unverified,
        "query": query,
        "limit": limit,
    }
    raw_markets = fetch_raw_kalshi_markets(
        limit=250 if not clean_query else 120,
        query=query,
        allow_unverified=allow_unverified,
        report=report,
    )
    if not raw_markets:
        report["failed"] = list(report["failed_series"]) + list(report["failed_categories"])
        report["complete"] = not report["failed"]
        report["note"] = (
            "Partial scan: some series/categories failed to load; no picks returned."
            if not report["complete"] else
            "No markets returned by the feed; no picks returned."
        )
        return (
            "⚠️ <b>Kalshi live market feed is momentarily busy.</b> Please try <code>/poly</code> or <code>/kalshi</code> again in a few seconds.",
            [],
            report,
        )

    section_key = _resolve_section_key(clean_query)
    filtered_markets: list[dict] = []

    for m in raw_markets:
        if not _is_goat_funded_series_allowed(
            m,
            clean_query,
            allow_unverified=allow_unverified,
            enforce_whitelist=bool(clean_query),
        ):
            continue
        q_text = f"{m.get('title') or m.get('question') or ''} {m.get('yes_sub_title') or ''}".strip()
        ev_title = str(m.get("_event_title") or "")
        cat_text = str(m.get("_event_category") or m.get("category") or "")
        ticker_text = str(m.get("ticker") or m.get("id") or "")
        ev_ticker = str(m.get("event_ticker") or "")
        det_cat = _detect_category(q_text, m)
        combined_text = f"{q_text} {cat_text} {det_cat} {ev_title} {ticker_text} {ev_ticker}".lower()

        if clean_query:
            if section_key == "trump":
                if not _contains_keyword(f"{q_text} {ev_title}", _SECTION_TAG_MAP["trump"][2]):
                    continue
            elif clean_query in ("football", "soccer"):
                if not _contains_keyword(combined_text, _SOCCER_KEYWORDS):
                    continue
            elif section_key and section_key in _SECTION_TAG_MAP:
                _, sec_cat, sec_kws = _SECTION_TAG_MAP[section_key]
                cat_match = sec_cat.lower() in det_cat.lower() or sec_cat.lower() in cat_text.lower()
                if not cat_match and not _contains_keyword(combined_text, sec_kws):
                    continue
                if clean_query not in _BROAD_SECTION_ALIASES and clean_query not in combined_text:
                    continue
            else:
                if clean_query not in combined_text:
                    continue

        norm_ok = _extract_prices_vol_and_horizon(m, allow_relaxed=False, preferred_side=None)
        if norm_ok:
            m["_pre_vol"] = norm_ok["vol_24h"]
            filtered_markets.append(m)

    # Enrichment priority by liquidity only; final ranking is by setup score.
    filtered_markets.sort(key=lambda m: -float(m.get("_pre_vol") or 0.0))
    _enrich_candidates_with_candles(filtered_markets, max_enrich=40)
    _prewarm_crypto_spot_cache(filtered_markets)

    def _score_markets(markets_list: list[dict]) -> list[PolymarketSignal]:
        out: list[PolymarketSignal] = []
        seen_ids: set[str] = set()
        for m in markets_list:
            mid = str(m.get("ticker") or m.get("id") or "")
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            q_text = f"{m.get('title') or m.get('question') or ''} {m.get('yes_sub_title') or ''}".lower()
            is_crypto_q = _detect_crypto_coin(q_text) is not None
            sig = evaluate_kalshi_market(
                m,
                check_crypto_live=is_crypto_q,
                allow_relaxed=False,
                allow_novelty=False,
            )
            if sig and sig.confidence >= min_confidence:
                out.append(sig)
        return out

    event_ticker_by_id = {
        str(m.get("ticker") or m.get("id") or ""): str(m.get("event_ticker") or "")
        for m in filtered_markets
    }

    now_scan_ts = time.time()

    def _rank_key(sig: PolymarketSignal) -> tuple[int, int, float, float]:
        # Quality (setup score) primary; maturity tier/days only as tiebreak.
        tier = _signal_maturity_tier(sig, now_scan_ts)
        days_rem = ((sig.close_ts - now_scan_ts) / 86400.0) if sig.close_ts > now_scan_ts else 9999.0
        return (-sig.confidence, tier, days_rem, -sig.volume_24h)

    strict_candidates = _score_markets(filtered_markets)
    strict_candidates.sort(key=_rank_key)
    report["strict_count"] = len(strict_candidates)

    top_picks: list[PolymarketSignal] = []
    seen_families: set[str] = set()
    factor_counts: dict[str, int] = {}

    if not clean_query and limit >= 6:
        sports_quota = min(5, limit // 2)
        div_quota = limit - sports_quota
        sports_pool = [s for s in strict_candidates if s.category == "Sports"]
        non_sports_pool = [s for s in strict_candidates if s.category != "Sports"]

        sports_chosen: list[PolymarketSignal] = []
        for sig in sports_pool:
            if len(sports_chosen) >= sports_quota:
                break
            if _try_take_signal(sig, seen_families, event_ticker_by_id, factor_counts):
                sports_chosen.append(sig)

        div_chosen = _pick_diversified_non_sports(
            non_sports_pool,
            div_quota,
            seen_families,
            event_ticker_by_id,
            now_ts=now_scan_ts,
            factor_counts=factor_counts,
        )
        top_picks = sports_chosen + div_chosen

        # Backfill only from remaining STRICT picks (either pool). If strict
        # supply runs out, return fewer picks rather than relaxing standards.
        if len(top_picks) < limit:
            for sig in strict_candidates:
                if len(top_picks) >= limit:
                    break
                if sig in top_picks:
                    continue
                if _try_take_signal(sig, seen_families, event_ticker_by_id, factor_counts):
                    top_picks.append(sig)
    else:
        for sig in strict_candidates:
            if len(top_picks) >= limit:
                break
            if _try_take_signal(sig, seen_families, event_ticker_by_id, factor_counts):
                top_picks.append(sig)

    # Enrich Goat Funded event titles and Kalshi series slugs concurrently for final picks
    missing_ev = [
        (i, s, s.event_ticker or event_ticker_by_id.get(s.market_id, ""))
        for i, s in enumerate(top_picks)
        if (s.event_ticker or event_ticker_by_id.get(s.market_id))
        and (not s.event_title or s.event_title == s.question)
    ]
    missing_series_tickers = sorted({
        (s.series_ticker or (s.event_ticker or s.market_id).split("-")[0]).upper()
        for s in top_picks
        if not s.series_title and not os.getenv("PYTEST_CURRENT_TEST")
        and (s.series_ticker or s.event_ticker or s.market_id)
    })
    if missing_ev or missing_series_tickers:
        def _get_ev_title(ev_tick: str) -> str:
            try:
                resp = _kalshi_http_get(f"{KALSHI_EVENTS_URL}/{ev_tick}", headers=_REQ_HEADERS, timeout=2.5)
                if resp.status_code == 200:
                    return _strip_market_md(str((resp.json().get("event") or {}).get("title") or "").strip())
            except Exception:
                pass
            return ""

        ev_title_by_idx: dict[int, str] = {}
        ser_title_by_ticker: dict[str, str] = {}
        max_workers = max(1, min(10, len(missing_ev) + len(missing_series_tickers)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            ev_futs = {pool.submit(_get_ev_title, ev_tick): i for i, _s, ev_tick in missing_ev}
            ser_futs = {pool.submit(_fetch_kalshi_series_title, st): st for st in missing_series_tickers}
            for fut in as_completed(list(ev_futs) + list(ser_futs)):
                if fut in ev_futs:
                    ev_title_by_idx[ev_futs[fut]] = fut.result()
                else:
                    ser_title_by_ticker[ser_futs[fut]] = fut.result()

        for i, s in enumerate(top_picks):
            et = ev_title_by_idx.get(i, "")
            ser_key = (s.series_ticker or (s.event_ticker or s.market_id).split("-")[0]).upper()
            st = ser_title_by_ticker.get(ser_key, "") or s.series_title
            new_q = s.question
            new_ev = s.event_title
            new_opt = s.option_label or s.group_item
            if et:
                new_ev = et
                if et.lower() not in s.question.lower():
                    new_q = f"{s.question} — {et}"
                if new_opt and new_opt.lower() == new_ev.lower():
                    new_opt = ""
            new_slug = _kalshi_slugify(st or new_ev, fallback=ser_key or s.event_ticker or s.market_id)
            if (new_q != s.question) or (new_ev != s.event_title) or (st != s.series_title) or (new_slug != s.slug) or (new_opt != s.option_label):
                updated = replace(
                    s,
                    question=new_q,
                    event_title=new_ev,
                    series_title=st,
                    slug=new_slug,
                    option_label=new_opt,
                )
                top_picks[i] = updated
                _SIGNALS_BY_MARKET_ID[updated.market_id] = updated
                _SIGNALS_TS_BY_MARKET_ID[updated.market_id] = time.time()

    if allow_unverified:
        top_picks = [replace(s, goat_verified=False) for s in top_picks]
        for s in top_picks:
            _SIGNALS_BY_MARKET_ID[s.market_id] = s
            _SIGNALS_TS_BY_MARKET_ID[s.market_id] = s.signal_ts or time.time()

    scan_ts = time.time()
    if user_id is not None:
        uid_str = str(user_id)
        _RECENT_SIGNALS_BY_USER[uid_str] = top_picks
        _RECENT_SIGNALS_TS_BY_USER[uid_str] = scan_ts
        _save_recent_signals_to_cloud(uid_str, top_picks)
    _RECENT_SIGNALS_BY_USER["global"] = top_picks
    _RECENT_SIGNALS_TS_BY_USER["global"] = scan_ts

    report["failed"] = list(report["failed_series"]) + list(report["failed_categories"])
    report["complete"] = not report["failed"]
    report["returned_count"] = len(top_picks)
    notes: list[str] = []
    if not report["complete"]:
        notes.append(
            "Partial scan: failed to load "
            + ", ".join(str(f) for f in report["failed"][:8])
            + "; picks may be missing."
        )
    if len(top_picks) < limit:
        notes.append(
            f"Only {len(top_picks)} strict-quality pick(s) right now; "
            "standards were not relaxed to fill the list."
        )
    report["note"] = " ".join(notes)

    if not top_picks:
        topic_str = f" matching '<b>{html.escape(query)}</b>'" if clean_query else ""
        header = (
            "🔮 <b>Kalshi Prediction Scanner (Goat Funded Feed)</b>"
            if not allow_unverified else
            "🔮 <b>Kalshi Prediction Scanner (NOT Goat-verified)</b>"
        )
        partial_line = (
            f"\n⚠️ <i>{html.escape(report['note'])}</i>" if not report["complete"] else ""
        )
        return (
            f"{header}\n\n"
            f"No strict-quality setups found{topic_str} right now in the 38¢–74¢ ask-price band. "
            f"Standards were not relaxed to fill the list.{partial_line}\n"
            f"Try <code>/poly</code> / <code>/kalshi</code> for all categories, or <code>/poly sports</code>, <code>/poly macro</code>, <code>/poly crypto</code>.",
            [],
            report,
        )

    if clean_query:
        title_topic = f" — Filter: {html.escape(query.upper())}"
    elif limit <= 5:
        title_topic = f" — TOP {len(top_picks)} PICKS"
    else:
        n_sp = sum(1 for p in top_picks if p.category == "Sports")
        n_div = len(top_picks) - n_sp
        title_topic = f" — TOP {len(top_picks)} PICKS ({n_sp} Sports + {n_div} Diversified)"

    if allow_unverified:
        header_line = f"🔮 <b>KALSHI PREDICTION ENGINE{title_topic} — NOT GOAT-VERIFIED</b>"
        sub_line = (
            f"<i>Live Kalshi Data (unverified markets, may not exist on Goat Funded) · "
            f"Stake: <code>${bet_size:,.2f}</code> (/polybet &lt;amt&gt;)</i>"
        )
    else:
        header_line = f"🔮 <b>KALSHI PREDICTION ENGINE{title_topic}</b>"
        sub_line = (
            f"<i>Live Kalshi Data (Goat Funded Naming) · Stake: <code>${bet_size:,.2f}</code> "
            f"(/polybet &lt;amt&gt;)</i>"
        )
    lines = [header_line, sub_line]
    if report["note"]:
        lines.append(f"⚠️ <i>{html.escape(report['note'])}</i>")
    lines.append("")

    for idx, sig in enumerate(top_picks, start=1):
        lines.append(sig.to_message(index=idx, bet_size=bet_size))
        lines.append("")

    lines.append("👇 <b>Tap a button below to track a Practice Bet (Watched 24/7 for TP1 & SL):</b>")
    return "\n".join(lines).strip(), top_picks, report


def scan_kalshi_signals_with_report(
    query: str = "",
    limit: int = 10,
    min_confidence: int = 70,
    user_id: int | str | None = None,
    bet_size: float = 10.0,
    allow_unverified: bool = False,
) -> tuple[str, list[PolymarketSignal], dict]:
    """Scan and return (message, signals, report).

    Report keys: complete (bool), failed_series, failed_categories, failed
    (combined), strict_count, returned_count, note, allow_unverified,
    goat_verified, query, limit.
    """
    return _scan_kalshi_signals_impl(
        query=query,
        limit=limit,
        min_confidence=min_confidence,
        user_id=user_id,
        bet_size=bet_size,
        allow_unverified=allow_unverified,
    )


def scan_kalshi_signals(
    query: str = "",
    limit: int = 10,
    min_confidence: int = 70,
    user_id: int | str | None = None,
    bet_size: float = 10.0,
    allow_unverified: bool = False,
) -> tuple[str, list[PolymarketSignal]]:
    """
    Scans live Kalshi prediction markets for Goat-Funded-compatible setups.
    Strict-quality picks only; fewer than `limit` is returned rather than
    relaxing standards. Returns `(formatted_html_message, list_of_signals)`.
    """
    message, signals, _report = _scan_kalshi_signals_impl(
        query=query,
        limit=limit,
        min_confidence=min_confidence,
        user_id=user_id,
        bet_size=bet_size,
        allow_unverified=allow_unverified,
    )
    return message, signals


scan_polymarket_signals = scan_kalshi_signals
scan_polymarket_signals_with_report = scan_kalshi_signals_with_report


def get_cached_signal(user_id: int | str | None, index_or_market_id: str) -> PolymarketSignal | None:
    """
    Retrieves a signal from the user's last scan by 1-based index ('1'..'10')
    or by Kalshi ticker / legacy Polymarket ID.

    Freshness: cached signals older than 15 minutes are rejected; a missing
    timestamp is treated as stale. A named user NEVER falls back to the
    global list (so "bet #3" cannot open another user's scan); the global
    list is only used when user_id is None. An explicit ticker not in the
    user's fresh list is re-fetched and re-evaluated live instead.
    """
    raw_ref = str(index_or_market_id).strip().lstrip("#")
    pref_side: str | None = None
    if ":" in raw_ref:
        target, side_part = raw_ref.split(":", 1)
        target = target.strip()
        pref_side = side_part.strip().upper() or None
    else:
        target = raw_ref

    now_ts = time.time()

    def _is_fresh(sig: PolymarketSignal | None) -> bool:
        if sig is None:
            return False
        if pref_side is not None and sig.side != pref_side:
            return False
        if getattr(sig, "close_ts", 0.0) and now_ts >= float(sig.close_ts):
            return False
        ts_rec = float(getattr(sig, "signal_ts", 0.0) or 0.0)
        if ts_rec <= 0:
            ts_rec = float(_SIGNALS_TS_BY_MARKET_ID.get(sig.market_id) or 0.0)
        if ts_rec <= 0:
            return False  # missing timestamp = stale
        return (now_ts - ts_rec) <= _CACHED_SIGNAL_MAX_AGE_SEC

    is_index = target.isdigit() and int(target) <= 20

    if user_id is not None:
        uid_key = str(user_id)
        user_list = _RECENT_SIGNALS_BY_USER.get(uid_key)
        if not user_list:
            user_list = _load_recent_signals_from_cloud(uid_key)
            if user_list:
                _RECENT_SIGNALS_BY_USER[uid_key] = user_list
        # No global fallback for a named user, ever.
        if is_index:
            idx = int(target) - 1
            if user_list and 0 <= idx < len(user_list) and _is_fresh(user_list[idx]):
                return user_list[idx]
            return None
        if user_list and target:
            for s in user_list:
                if s.market_id == target and _is_fresh(s):
                    return s
    else:
        global_list = _RECENT_SIGNALS_BY_USER.get("global")
        if is_index:
            idx = int(target) - 1
            if global_list and 0 <= idx < len(global_list) and _is_fresh(global_list[idx]):
                return global_list[idx]
            return None
        if global_list and target:
            for s in global_list:
                if s.market_id == target and _is_fresh(s):
                    return s
        cached = _SIGNALS_BY_MARKET_ID.get(target)
        if _is_fresh(cached):
            return cached

    # Cold-start / stale recovery by fetching the Kalshi ticker directly and
    # re-evaluating at live prices (strict only; no relaxed second attempt).
    if target and not is_index:
        m = fetch_market_by_id(target)
        if m:
            sig = evaluate_kalshi_market(m, check_crypto_live=False, preferred_side=pref_side)
            if sig and (not getattr(sig, "close_ts", 0.0) or now_ts < float(sig.close_ts)):
                return sig
    return None


def _fetch_legacy_polymarket_by_id(market_id: str) -> dict | None:
    """Fallback lookup strictly for older open numeric Polymarket IDs."""
    for attempt in range(2):
        try:
            resp = requests.get(
                f"{GAMMA_MARKETS_URL}/{market_id}",
                headers={"Accept": "application/json", "User-Agent": "KalshiPropSignalBot/3.0"},
                timeout=4.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("id"):
                    return data
        except Exception:
            time.sleep(0.2)
    return None


def fetch_market_by_id(market_id: str) -> dict | None:
    """Fetches a Kalshi market by ticker (or legacy numeric Polymarket ID)."""
    clean_id = str(market_id).strip()
    if not clean_id:
        return None
    if clean_id.isdigit():
        return _fetch_legacy_polymarket_by_id(clean_id)

    for attempt in range(2):
        try:
            resp = requests.get(
                f"{KALSHI_MARKETS_URL}/{clean_id}",
                headers=_REQ_HEADERS,
                timeout=4.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                mkt = data.get("market") if isinstance(data, dict) and isinstance(data.get("market"), dict) else data
                if isinstance(mkt, dict) and (mkt.get("ticker") or mkt.get("id")):
                    return mkt
        except Exception:
            time.sleep(0.2)
    return None


def fetch_kalshi_quote(ticker: str) -> dict | None:
    """Fetch a live two-sided Kalshi quote for `ticker`.

    Returns {"ticker", "yes_bid", "yes_ask", "no_bid", "no_ask", "spread",
    "yes_bid_size", "yes_ask_size", "no_bid_size", "no_ask_size", "status",
    "result"} with prices in dollars, or None if the market cannot be fetched
    or has no valid book. NO prices are derived as complements when the API
    does not report them directly. Entry fills should use the ask for the
    side being bought; exits/marks should use the bid for the side held.
    """
    clean = str(ticker or "").strip()
    if not clean or clean.isdigit():
        return None
    m = fetch_market_by_id(clean)
    if not m:
        return None
    yb = _safe_float(m.get("yes_bid_dollars"), -1.0)
    ya = _safe_float(m.get("yes_ask_dollars"), -1.0)
    nb = _safe_float(m.get("no_bid_dollars"), -1.0)
    na = _safe_float(m.get("no_ask_dollars"), -1.0)
    if not (0.0 <= yb <= ya <= 1.0) or (yb == 0.0 and ya == 1.0):
        return None
    if not (0.0 <= nb <= na <= 1.0):
        nb, na = round(1.0 - ya, 4), round(1.0 - yb, 4)
    return {
        "ticker": str(m.get("ticker") or clean),
        "yes_bid": round(yb, 4),
        "yes_ask": round(ya, 4),
        "no_bid": round(nb, 4),
        "no_ask": round(na, 4),
        "spread": round(ya - yb, 4),
        "yes_bid_size": _safe_float(m.get("yes_bid_size_fp"), -1.0),
        "yes_ask_size": _safe_float(m.get("yes_ask_size_fp"), -1.0),
        "no_bid_size": _safe_float(m.get("no_bid_size_fp"), -1.0),
        "no_ask_size": _safe_float(m.get("no_ask_size_fp"), _safe_float(m.get("yes_bid_size_fp"), -1.0)),
        "status": str(m.get("status") or ""),
        "result": str(m.get("result") or ""),
    }


def get_live_share_price(market_id: str, side: str) -> tuple[float | None, bool, str | None]:
    """
    Fetches the live exit/mark price for a held `side` ('YES' or 'NO'):
    the BID for that side (what a holder can actually sell at), never the
    midpoint. Returns (bid_price, is_resolved, winning_side). A book wider
    than 50c, or no valid bid, returns None rather than an untradeable mark.
    Legacy numeric Polymarket positions return their outcome price (no book).
    """
    m = fetch_market_by_id(market_id)
    if not m:
        return None, False, None

    clean_side = side.strip().upper()

    # Kalshi market response
    if "ticker" in m or "yes_bid_dollars" in m or "result" in m:
        status = str(m.get("status") or "").strip().lower()
        result = str(m.get("result") or "").strip().lower()
        is_closed = status in {"closed", "settled", "finalized", "determined", "amended"}
        winning_side = result.upper() if (is_closed and result in ("yes", "no")) else None
        if is_closed and winning_side is not None:
            return (1.0 if clean_side == winning_side else 0.0), True, winning_side
        if is_closed:
            return None, False, None

        yb = _safe_float(m.get("yes_bid_dollars"), -1.0)
        ya = _safe_float(m.get("yes_ask_dollars"), -1.0)
        nb = _safe_float(m.get("no_bid_dollars"), -1.0)
        na = _safe_float(m.get("no_ask_dollars"), -1.0)

        has_valid_yes_book = (0.0 <= yb <= ya <= 1.0) and (yb > 0.0 or ya < 1.0) and ((ya - yb) <= 0.50)
        has_valid_no_book = (0.0 <= nb <= na <= 1.0) and (nb > 0.0 or na < 1.0) and ((na - nb) <= 0.50)

        if clean_side == "YES":
            curr_price = round(yb, 4) if has_valid_yes_book else None
        else:
            if has_valid_no_book:
                curr_price = round(nb, 4)
            elif has_valid_yes_book and ya < 1.0:
                curr_price = round(1.0 - ya, 4)
            else:
                curr_price = None

        if curr_price is None:
            return None, False, None
        return curr_price, is_closed, winning_side

    # Legacy Polymarket numeric market response
    outcomes = _parse_json_list(m.get("outcomes"))
    prices = _parse_json_list(m.get("outcomePrices"))
    if len(outcomes) < 2 or len(prices) < 2:
        return None, False, None

    try:
        yes_p = float(prices[0])
        no_p = float(prices[1])
    except (ValueError, TypeError):
        return None, False, None

    curr_price = yes_p if clean_side == "YES" else no_p
    is_closed = bool(m.get("closed"))
    winning_side = None
    if is_closed:
        if yes_p >= 0.98:
            winning_side = "YES"
        elif no_p >= 0.98:
            winning_side = "NO"

    return curr_price, is_closed, winning_side
