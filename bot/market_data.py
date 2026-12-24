import math
import time
from datetime import datetime, timezone

import pandas as pd
import requests

from bot.symbols import (
    BINANCE_SYMBOLS,
    DEX_POOLS,
    DEX_POOL_FALLBACKS,
    GATE_SYMBOLS,
    SYMBOL_ALIASES,
    normalize_symbol,
)


_INTERVAL_MAP_BINANCE = {
    "1m": "1m", "1min": "1m",
    "5m": "5m", "5min": "5m",
    "15m": "15m", "15min": "15m",
    "30m": "30m", "30min": "30m",
    "1h": "1h", "1hour": "1h", "60m": "1h", "60min": "1h",
    "4h": "4h", "4hour": "4h", "240m": "4h",
    "1d": "1d", "1day": "1d", "d": "1d", "daily": "1d",
}

_INTERVAL_MAP_DEX = {
    "1m": ("minute", 1), "1min": ("minute", 1),
    "5m": ("minute", 5), "5min": ("minute", 5),
    "15m": ("minute", 15), "15min": ("minute", 15),
    "30m": ("minute", 30), "30min": ("minute", 30),
    "1h": ("hour", 1), "1hour": ("hour", 1), "60m": ("hour", 1), "60min": ("hour", 1),
    "4h": ("hour", 4), "4hour": ("hour", 4), "240m": ("hour", 4),
    "1d": ("day", 1), "1day": ("day", 1), "d": ("day", 1), "daily": ("day", 1),
}


def _map_interval_to_binance(interval: str) -> str:
    s = str(interval or "").lower().strip().replace(" ", "")
    try:
        return _INTERVAL_MAP_BINANCE[s]
    except KeyError:
        raise ValueError(f"Unsupported candle interval: {interval!r}") from None


def _map_interval_to_dex(interval: str) -> tuple[str, int]:
    s = str(interval or "").lower().strip().replace(" ", "")
    try:
        return _INTERVAL_MAP_DEX[s]
    except KeyError:
        raise ValueError(f"Unsupported candle interval: {interval!r}") from None


def _tag_source(df: pd.DataFrame, source: str) -> pd.DataFrame:
    """Record provenance on the frame so callers can tell venue/age apart."""
    df.attrs["source"] = source
    df.attrs["fetched_at"] = datetime.now(timezone.utc).isoformat()
    return df


def fetch_dex_candles(
    network: str,
    pool_address: str,
    aggregate: int = 15,
    limit: int = 250,
    timeframe: str = "minute",
    timeout: float = 2.5,
) -> pd.DataFrame:
    url = f"https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool_address}/ohlcv/{timeframe}"
    response = requests.get(
        url,
        params={"aggregate": aggregate, "limit": min(limit, 1000)},
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    if not response.ok:
        raise RuntimeError(f"HTTP {response.status_code} from GeckoTerminal for pool {pool_address}")

    payload = response.json()
    raw_list = payload.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
    if not raw_list:
        raise RuntimeError(f"No candle data available from DEX for pool {pool_address}")

    rows = []
    for item in raw_list:
        if len(item) < 5:
            continue
        rows.append({
            "time": pd.to_datetime(item[0], unit="s", utc=True),
            "open": float(item[1]),
            "high": float(item[2]),
            "low": float(item[3]),
            "close": float(item[4]),
            "volume": float(item[5]) if len(item) > 5 else 0.0,
        })

    if not rows:
        raise RuntimeError(f"Empty OHLCV rows from DEX for pool {pool_address}")

    data = pd.DataFrame(rows)
    return data.dropna().sort_values("time").reset_index(drop=True)


def fetch_gate_candles(gate_pair: str, interval: str = "15min", limit: int = 250, timeout: float = 2.5) -> pd.DataFrame:
    """
    Fetches OHLCV candlesticks from Gate.io public Spot REST API.
    Gate format per bar: [timestamp_s, quote_vol, close, high, low, open, base_vol, is_closed].
    """
    g_interval = _map_interval_to_binance(interval)
    url = "https://api.gateio.ws/api/v4/spot/candlesticks"
    response = None
    for attempt in range(2):
        try:
            response = requests.get(
                url,
                params={"currency_pair": gate_pair, "interval": g_interval, "limit": min(limit, 1000)},
                headers={"Accept": "application/json"},
                timeout=timeout,
            )
            if response.ok:
                break
        except requests.exceptions.Timeout:
            if attempt == 0:
                time.sleep(0.15)
                continue
            raise
    if response is None or not response.ok:
        status = response.status_code if response is not None else "no-response"
        raise RuntimeError(f"HTTP {status} from Gate.io for {gate_pair}")

    raw_list = response.json()
    if not raw_list or not isinstance(raw_list, list):
        raise RuntimeError(f"No candle data from Gate.io for {gate_pair}")

    rows = []
    for item in raw_list:
        if len(item) < 6:
            continue
        rows.append({
            "time": pd.to_datetime(int(item[0]), unit="s", utc=True),
            "open": float(item[5]),
            "high": float(item[3]),
            "low": float(item[4]),
            "close": float(item[2]),
            "volume": float(item[6]) if len(item) > 6 else 0.0,
        })

    if not rows:
        raise RuntimeError(f"Empty OHLCV rows from Gate.io for {gate_pair}")

    data = pd.DataFrame(rows)
    return data.dropna().sort_values("time").reset_index(drop=True)


def fetch_live_candles(symbol: str, interval: str = "15min", outputsize: int = 250) -> pd.DataFrame:
    """Fetch live candles from a real venue.

    There is deliberately NO local-CSV fallback: a stale file must never be
    presented as live market data. If every venue fails this raises
    RuntimeError; an unknown interval raises ValueError. The returned frame
    carries df.attrs['source'] and df.attrs['fetched_at'] (UTC ISO string).
    """
    symbol = normalize_symbol(symbol)
    # Validate the interval up front so a typo fails loudly instead of
    # silently fetching a different timeframe.
    _map_interval_to_binance(interval)
    tf, agg = _map_interval_to_dex(interval)

    # 1. Specialized DEX Pools (e.g. $ANSEM)
    if symbol in DEX_POOLS:
        network, pool = DEX_POOLS[symbol]
        try:
            dex_df = fetch_dex_candles(network, pool, aggregate=agg, limit=outputsize, timeframe=tf)
            if dex_df is not None and len(dex_df) >= 10:
                return _tag_source(dex_df, f"dex:{network}")
            raise RuntimeError(f"Insufficient DEX candle rows ({0 if dex_df is None else len(dex_df)})")
        except Exception as dex_err:
            raise RuntimeError(f"DEX fetch failed for {symbol}: {dex_err}") from dex_err

    # 2. Binance Quantitative High-Speed Engine for all Crypto & Memecoins
    if symbol in BINANCE_SYMBOLS:
        try:
            from bot.binance_engine import fetch_binance_klines
            b_interval = _map_interval_to_binance(interval)
            b_df = fetch_binance_klines(symbol, interval=b_interval, limit=outputsize)
            if b_df is not None and len(b_df) >= 10:
                return _tag_source(b_df, "binance")
        except Exception as b_err:
            print(f"[MarketData] Binance fetch fallback for {symbol}: {b_err}")

    # 3. Gate.io Public Spot CEX Fallback (handles Futures-only / geo-restricted pairs cleanly)
    if symbol in GATE_SYMBOLS:
        try:
            g_df = fetch_gate_candles(GATE_SYMBOLS[symbol], interval=interval, limit=outputsize)
            if g_df is not None and len(g_df) >= 10:
                return _tag_source(g_df, "gate")
        except Exception as g_err:
            print(f"[MarketData] Gate fallback failed for {symbol}: {g_err}")

    # 4. GeckoTerminal DEX Pool Fallback (e.g. BRETT, MOG, ELON)
    if symbol in DEX_POOL_FALLBACKS:
        network, pool = DEX_POOL_FALLBACKS[symbol]
        try:
            dex_df = fetch_dex_candles(network, pool, aggregate=agg, limit=outputsize, timeframe=tf)
            if dex_df is not None and len(dex_df) >= 10:
                return _tag_source(dex_df, f"dex:{network}")
        except Exception as dex_err:
            print(f"[MarketData] DEX fallback failed for {symbol}: {dex_err}")

    raise RuntimeError(f"Real-time data temporarily unavailable for {symbol}")


def fetch_live_price(symbol: str) -> float:
    """Latest traded price for *symbol* from 1m candles (15m fallback).

    Raises RuntimeError if no venue returns a usable positive price. Callers
    use this to re-quote a signal at send/entry time instead of trusting the
    (possibly hours-old) signal entry price.
    """
    last_err: Exception | None = None
    for interval in ("1m", "15m"):
        try:
            df = fetch_live_candles(symbol, interval=interval, outputsize=5)
            price = float(df["close"].iloc[-1])
            if math.isfinite(price) and price > 0:
                return price
            last_err = RuntimeError(f"Non-positive live price for {symbol}: {price!r}")
        except Exception as err:  # venue failure -> try coarser interval
            last_err = err
    raise RuntimeError(f"Live price unavailable for {symbol}: {last_err}")

