"""
🏛️ Binance Quantitative Smart Money Engine
Provides real-time institutional metrics directly from Binance Spot & Futures APIs:
- Ultra-low latency OHLCV klines with Taker Buy/Sell volume delta
- Futures Open Interest (OI) capital flow validation
- Funding Rate & liquidation squeeze analysis
- Top Trader long/short ACCOUNT ratio (count of accounts, not whale size)
"""

import os
from dataclasses import dataclass
import html
import threading
import time
import requests
import pandas as pd
from bot.symbols import BINANCE_SYMBOLS


BINANCE_SPOT_HOSTS = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
]

BINANCE_FUTURES_HOST = "https://fapi.binance.com"

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0"})
_THREAD_SESSIONS = threading.local()
_BACKOFF_LOCK = threading.Lock()
_HOST_BACKOFF_UNTIL: dict[str, float] = {}


def _get_http_session() -> requests.Session:
    if hasattr(_SESSION.get, "mock_calls"):
        return _SESSION
    sess = getattr(_THREAD_SESSIONS, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0"})
        _THREAD_SESSIONS.session = sess
    return sess


def _is_host_backed_off(host: str) -> bool:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    with _BACKOFF_LOCK:
        return time.time() < _HOST_BACKOFF_UNTIL.get(host, 0.0)


def _backoff_host(host: str, seconds: float = 180.0) -> None:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    with _BACKOFF_LOCK:
        _HOST_BACKOFF_UNTIL[host] = max(_HOST_BACKOFF_UNTIL.get(host, 0.0), time.time() + seconds)


def _backoff_binance_group(host: str, seconds: float = 180.0) -> None:
    _backoff_host(host, seconds)
    if "binance.vision" in host:
        for b_host in ("https://api.binance.com", "https://api1.binance.com", "https://api2.binance.com", BINANCE_FUTURES_HOST):
            _backoff_host(b_host, seconds)
    elif "binance.com" in host:
        for b_host in ("https://api.binance.com", "https://api1.binance.com", "https://api2.binance.com"):
            _backoff_host(b_host, seconds)


@dataclass(frozen=True)
class BinanceSmartMoneyMetrics:
    symbol: str
    taker_buy_pct: float | None = None
    taker_sell_pct: float | None = None
    open_interest: float | None = None
    funding_rate_pct: float | None = None
    funding_bias: str = "Neutral"
    top_trader_long_pct: float | None = None
    top_trader_ls_ratio: float | None = None
    # Net score of the dominant side: abs(bull_score - bear_score), capped.
    # It is NOT directionless "confluence": callers must add it only when
    # `bias` matches their trade direction and subtract it when opposed.
    confidence_modifier: int = 0
    bias: str = "NEUTRAL"
    summary_text: str = ""
    bull_score: int = 0
    bear_score: int = 0

    def is_vetoed(self, action: str) -> tuple[bool, str]:
        """
        Active Institutional VETO:
        Returns (True, reason) if positioning (top-trader accounts, funding rate, taker delta)
        directly opposes the intended trade direction, meaning retail is being trapped.
        """
        if action == "BUY":
            if self.top_trader_long_pct is not None and self.top_trader_long_pct <= 42.0:
                short_pct = 100.0 - self.top_trader_long_pct
                ls_str = f"{self.top_trader_ls_ratio:.2f}" if self.top_trader_ls_ratio is not None else "N/A"
                return True, f"VETO: Top trader accounts are heavily short ({short_pct:.1f}% short, L/S: {ls_str})"
            if self.funding_rate_pct is not None and self.funding_rate_pct >= 0.035:
                return True, f"VETO: Funding rate overheated ({self.funding_rate_pct:+.4f}%), severe long liquidation cascade risk"
            if self.taker_buy_pct is not None and self.taker_buy_pct <= 38.0:
                return True, f"VETO: Heavy aggressive taker selling ({100.0 - self.taker_buy_pct:.1f}% sells)"

        elif action == "SELL":
            if self.top_trader_long_pct is not None and self.top_trader_long_pct >= 58.0:
                ls_str = f"{self.top_trader_ls_ratio:.2f}" if self.top_trader_ls_ratio is not None else "N/A"
                return True, f"VETO: Top trader accounts are heavily long ({self.top_trader_long_pct:.1f}% long, L/S: {ls_str})"
            if self.funding_rate_pct is not None and self.funding_rate_pct <= -0.020:
                return True, f"VETO: Funding rate deeply negative ({self.funding_rate_pct:+.4f}%), high risk of short squeeze"
            if self.taker_buy_pct is not None and self.taker_buy_pct >= 62.0:
                return True, f"VETO: Heavy aggressive taker buying ({self.taker_buy_pct:.1f}% buys)"

        return False, ""


def get_binance_symbol_pair(symbol: str) -> tuple[str | None, str | None]:
    """
    Returns (spot_symbol, futures_symbol) for a given internal symbol,
    or (None, None) when the asset has no Binance mapping.
    """
    mapping = BINANCE_SYMBOLS.get(symbol)
    if mapping:
        return mapping.get("spot"), mapping.get("futures")
    return None, None


def _scale_for_prefix(sym: str) -> tuple[float, float]:
    s = str(sym or "").upper()
    if s.startswith("1000000"):
        return 1e-6, 1e6
    if s.startswith("1000"):
        return 1e-3, 1e3
    return 1.0, 1.0


def fetch_binance_klines(
    symbol: str,
    interval: str = "15m",
    limit: int = 250,
    timeout: float = 3.5,
) -> pd.DataFrame:
    """
    Fetches high-resolution OHLCV candles with Taker Buy Volume from Binance.
    Tries multiple Binance endpoints for high availability.
    """
    spot_sym, fut_sym = get_binance_symbol_pair(symbol)
    if not spot_sym and not fut_sym:
        raise RuntimeError(f"Symbol {symbol} is not mapped on Binance")

    sess = _get_http_session()
    target_sym = spot_sym or fut_sym

    if spot_sym:
        for host in ["https://data-api.binance.vision", "https://api.binance.com", "https://api1.binance.com", "https://api2.binance.com"]:
            if _is_host_backed_off(host):
                continue
            try:
                url = f"{host}/api/v3/klines"
                res = sess.get(
                    url,
                    params={"symbol": spot_sym, "interval": interval, "limit": limit},
                    timeout=min(timeout, 1.8),
                )
                if res.status_code == 200:
                    raw_data = res.json()
                    if raw_data and isinstance(raw_data, list):
                        p_scale, v_scale = _scale_for_prefix(spot_sym)
                        rows = []
                        for item in raw_data:
                            rows.append({
                                "time": pd.to_datetime(item[0], unit="ms", utc=True),
                                "open": float(item[1]) * p_scale,
                                "high": float(item[2]) * p_scale,
                                "low": float(item[3]) * p_scale,
                                "close": float(item[4]) * p_scale,
                                "volume": float(item[5]) * v_scale,
                                "taker_buy_base_vol": float(item[9]) * v_scale,
                                "taker_buy_quote_vol": float(item[10]),
                            })
                        if rows:
                            df = pd.DataFrame(rows)
                            return df.dropna().sort_values("time").reset_index(drop=True)
                elif res.status_code == 400:
                    break
                elif res.status_code in (418, 429, 451):
                    _backoff_binance_group(host, 300.0)
                    if "binance.com" in host:
                        break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                _backoff_binance_group(host, 180.0)
                if "binance.vision" in host or "binance.com" in host:
                    break
            except Exception:
                continue

    # Try Futures endpoint if Spot failed or pair is Futures-only
    if fut_sym and not _is_host_backed_off(BINANCE_FUTURES_HOST):
        try:
            url = f"{BINANCE_FUTURES_HOST}/fapi/v1/klines"
            res = sess.get(
                url,
                params={"symbol": fut_sym, "interval": interval, "limit": limit},
                timeout=min(timeout, 1.5),
            )
            if res.status_code == 200:
                raw_data = res.json()
                if raw_data and isinstance(raw_data, list):
                    p_scale, v_scale = _scale_for_prefix(fut_sym)
                    rows = []
                    for item in raw_data:
                        rows.append({
                            "time": pd.to_datetime(item[0], unit="ms", utc=True),
                            "open": float(item[1]) * p_scale,
                            "high": float(item[2]) * p_scale,
                            "low": float(item[3]) * p_scale,
                            "close": float(item[4]) * p_scale,
                            "volume": float(item[5]) * v_scale,
                            "taker_buy_base_vol": float(item[9]) * v_scale,
                            "taker_buy_quote_vol": float(item[10]),
                        })
                    if rows:
                        df = pd.DataFrame(rows)
                        return df.dropna().sort_values("time").reset_index(drop=True)
            elif res.status_code in (418, 429, 451):
                _backoff_host(BINANCE_FUTURES_HOST, 300.0)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _backoff_host(BINANCE_FUTURES_HOST, 180.0)
        except Exception:
            pass

    raise RuntimeError(f"Could not fetch Binance klines for {symbol} ({target_sym})")


def fetch_binance_derivatives(symbol: str, timeout: float = 1.5) -> dict:
    """
    Fetches Open Interest, Funding Rate, and Top Trader Long/Short account ratio.
    """
    _, fut_sym = get_binance_symbol_pair(symbol)
    if not fut_sym:
        return {}

    # Skip unmocked live network calls in automated test suite or backtests
    if (os.getenv("PYTEST_CURRENT_TEST") or os.getenv("BACKTEST_MODE")) and not (hasattr(_SESSION.get, "mock_calls") or hasattr(requests.get, "mock_calls")):
        return {}

    if _is_host_backed_off(BINANCE_FUTURES_HOST):
        return {}

    sess = _get_http_session()
    data: dict = {}

    # 1. Open Interest
    try:
        url_oi = f"{BINANCE_FUTURES_HOST}/fapi/v1/openInterest"
        res_oi = sess.get(url_oi, params={"symbol": fut_sym}, timeout=timeout)
        if res_oi.status_code == 200:
            data["open_interest"] = float(res_oi.json().get("openInterest", 0))
        elif res_oi.status_code == 400:
            return {}
        elif res_oi.status_code in (418, 429, 451):
            _backoff_host(BINANCE_FUTURES_HOST, 300.0)
            return {}
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        _backoff_host(BINANCE_FUTURES_HOST, 180.0)
        return {}
    except Exception:
        pass

    # 2. Funding Rate
    try:
        url_fr = f"{BINANCE_FUTURES_HOST}/fapi/v1/fundingRate"
        res_fr = sess.get(url_fr, params={"symbol": fut_sym, "limit": 1}, timeout=timeout)
        if res_fr.status_code == 200 and res_fr.json():
            fr_val = float(res_fr.json()[0].get("fundingRate", 0))
            data["funding_rate_pct"] = fr_val * 100
        elif res_fr.status_code == 400:
            return data
        elif res_fr.status_code in (418, 429, 451):
            _backoff_host(BINANCE_FUTURES_HOST, 300.0)
            return data
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        _backoff_host(BINANCE_FUTURES_HOST, 180.0)
        return data
    except Exception:
        pass

    # 3. Top Trader Long/Short Account Ratio
    try:
        url_ls = f"{BINANCE_FUTURES_HOST}/futures/data/topLongShortAccountRatio"
        res_ls = sess.get(url_ls, params={"symbol": fut_sym, "period": "15m", "limit": 1}, timeout=timeout)
        if res_ls.status_code == 200 and res_ls.json():
            item = res_ls.json()[0]
            data["top_trader_long_pct"] = float(item.get("longAccount", 0.5)) * 100
            data["top_trader_ls_ratio"] = float(item.get("longShortRatio", 1.0))
        elif res_ls.status_code in (418, 429, 451):
            _backoff_host(BINANCE_FUTURES_HOST, 300.0)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        _backoff_host(BINANCE_FUTURES_HOST, 180.0)
    except Exception:
        pass

    return data


def analyze_binance_smart_money(
    symbol: str,
    prices_df: pd.DataFrame | None = None,
) -> BinanceSmartMoneyMetrics:
    """
    Aggregates volume delta, Open Interest, Funding Rates, and Top Trader ratios
    into institutional confluence metrics.
    """
    # 1. Taker Buy/Sell Delta from the most recent bar with volume.
    # (Aggregating the last five 4H bars made this up to ~20h stale.)
    taker_buy_pct = None
    taker_sell_pct = None
    if prices_df is not None and "taker_buy_base_vol" in prices_df.columns and "volume" in prices_df.columns:
        for _, row in prices_df.iloc[::-1].iterrows():
            total_vol = float(row["volume"] or 0.0)
            if total_vol > 0:
                taker_buy_pct = (float(row["taker_buy_base_vol"] or 0.0) / total_vol) * 100
                taker_sell_pct = 100.0 - taker_buy_pct
                break

    # 2. Derivatives metrics
    deriv = fetch_binance_derivatives(symbol)
    open_interest = deriv.get("open_interest")
    funding_rate_pct = deriv.get("funding_rate_pct")
    top_trader_long_pct = deriv.get("top_trader_long_pct")
    top_trader_ls_ratio = deriv.get("top_trader_ls_ratio")

    # 3. Score bull and bear evidence SEPARATELY. Opposing evidence must
    # cancel, never add to the chosen direction's score.
    bull_score = 0
    bear_score = 0

    if taker_buy_pct is not None:
        if taker_buy_pct >= 58.0:
            bull_score += 5
        elif taker_buy_pct <= 42.0:
            bear_score += 5

    if top_trader_long_pct is not None:
        if top_trader_long_pct >= 58.0:
            bull_score += 5
        elif top_trader_long_pct <= 42.0:
            bear_score += 5

    # Funding here is the last SETTLED rate (up to 8h old), not a prediction.
    funding_bias = "Healthy (Neutral)"
    if funding_rate_pct is not None:
        if funding_rate_pct >= 0.025:
            funding_bias = "⚠️ Overheated Longs (Flush Risk)"
            bear_score += 5
        elif funding_rate_pct <= -0.012:
            funding_bias = "🔥 Short Squeeze Opportunity"
            bull_score += 5

    bias = "BULLISH" if bull_score > bear_score else ("BEARISH" if bear_score > bull_score else "NEUTRAL")
    modifier = min(abs(bull_score - bear_score), 15)

    # Build concise Telegram summary lines
    lines = []
    if taker_buy_pct is not None:
        emoji = "🟢" if taker_buy_pct >= 50 else "🔴"
        lines.append(f"• Taker Volume Delta: {emoji} <code>{taker_buy_pct:.1f}% Buys</code> / <code>{taker_sell_pct:.1f}% Sells</code>")

    if top_trader_long_pct is not None and top_trader_ls_ratio is not None:
        emoji = "🟢" if top_trader_long_pct >= 50 else "🔴"
        lines.append(f"• Top trader accounts: {emoji} <code>{top_trader_long_pct:.1f}% Long</code> (L/S: <code>{top_trader_ls_ratio:.2f}</code>)")

    if funding_rate_pct is not None:
        lines.append(f"• Funding Rate (last settled): <code>{funding_rate_pct:+.4f}%</code> ({html.escape(funding_bias)})")

    if open_interest is not None and open_interest > 0:
        lines.append(f"• Futures Open Interest: <code>{open_interest:,.0f} Contracts</code>")

    summary_text = "\n".join(lines)

    return BinanceSmartMoneyMetrics(
        symbol=symbol,
        taker_buy_pct=taker_buy_pct,
        taker_sell_pct=taker_sell_pct,
        open_interest=open_interest,
        funding_rate_pct=funding_rate_pct,
        funding_bias=funding_bias,
        top_trader_long_pct=top_trader_long_pct,
        top_trader_ls_ratio=top_trader_ls_ratio,
        confidence_modifier=modifier,
        bull_score=bull_score,
        bear_score=bear_score,
        bias=bias,
        summary_text=summary_text,
    )
