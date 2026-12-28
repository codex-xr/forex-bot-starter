from dataclasses import dataclass, replace
import html
import os
import threading
import numpy as np
import pandas as pd
from dotenv import load_dotenv

from bot.symbols import DISPLAY_NAMES

load_dotenv()

USE_LIMIT_ORDERS = os.getenv("USE_LIMIT_ORDERS", "false").lower() in ("true", "1", "yes")

# Minimum bars before EMA200-based signals are meaningful. 80 bars made the
# "EMA200" mostly its seed value; 220 gives the average real history.
MIN_BARS_FOR_SIGNAL = 220

# Trend-strength gate (2020-2026 backtest): setups in sideways chop
# (ADX < 20) earned ~nothing and doubled drawdown; ADX >= 20 doubled
# expectancy. Applied to BUY and SELL on every timeframe in
# _analyze_crypto_setup, so AutoPilot and manual scans agree.
ADX_MIN_TREND = 20.0

_INTERVAL_HOURS = {
    "15m": 0.25, "15min": 0.25, "30m": 0.5, "30min": 0.5,
    "1h": 1.0, "1hour": 1.0, "60m": 1.0, "60min": 1.0,
    "2h": 2.0, "4h": 4.0, "4hour": 4.0, "240m": 4.0,
    "1d": 24.0, "1day": 24.0, "daily": 24.0,
}


def _interval_hours(interval: str) -> float:
    """Bar length in hours for a supported interval; loud on typos."""
    key = str(interval or "").lower().strip().replace(" ", "")
    try:
        return _INTERVAL_HOURS[key]
    except KeyError:
        raise ValueError(f"Unsupported candle interval: {interval!r}") from None


def _tf_label(interval_hours: float) -> str:
    if interval_hours == 1.0:
        return "1H"
    if interval_hours == 4.0:
        return "4H"
    if interval_hours < 1.0:
        return f"{int(interval_hours * 60)}m"
    return f"{interval_hours:g}H"

# No liquidity floor: the watchlist is hand-picked by the owner, so every
# listed coin (memecoins included) is eligible to signal. Thin coins can
# still be flagged in the signal text via spread/slippage honesty, but
# volume alone never blocks a setup.


def _fmt_num(val: float | None) -> str:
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
    return f"{val:.10f}"


def _fmt_price(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"<code>{_fmt_num(val)}</code>"


@dataclass(frozen=True)
class SignalReport:
    symbol: str
    action: str
    confidence: int
    trend: str
    entry: float | None
    stop_loss: float | None
    take_profit: float | None
    reason: str
    tp1: float | None = None
    tp2: float | None = None
    tp3: float | None = None
    catalyst: str | None = None
    smart_money: str | None = None
    order_type: str = "MARKET"
    market_price: float | None = None
    # Leverage at which hitting the stop loses ~25% of margin (cap 20x).
    # `confidence` is a heuristic setup score out of 100, NOT a calibrated
    # win probability; user-facing text says "Setup score".
    suggested_max_leverage: float | None = None

    def to_message(self, index: int | None = None, bet_size: float = 10.0) -> str:
        safe_sym = html.escape(self.symbol)
        safe_reason = html.escape(self.reason)
        safe_trend = html.escape(self.trend)
        smart_money_block = f"\n🏛️ <b>Binance Smart Money:</b>\n{self.smart_money}\n" if self.smart_money else ""

        if self.action == "WAIT":
            return (
                f"<b>{safe_sym}</b>: <code>WAIT</code>\n"
                f"Trend: {safe_trend}\n"
                f"Setup score: <code>{self.confidence}/100</code> <i>(heuristic score, not a win probability)</i>\n"
                f"{smart_money_block}"
                f"Reason: {safe_reason}"
            )

        tp1_val = self.tp1 or self.take_profit
        tp2_val = self.tp2 or self.take_profit
        tp3_val = self.tp3 or self.take_profit

        catalyst_line = ""
        if self.catalyst:
            safe_cat = html.escape(self.catalyst)
            catalyst_line = f"📰 <b>News Catalyst:</b> <i>{safe_cat}</i>\n"

        if self.order_type == "LIMIT" and self.entry is not None:
            order_line = (
                f"⚡ <b>ORDER TYPE:</b> <b>{self.action} LIMIT</b>\n"
                f"📍 <b>LIMIT ENTRY:</b> {_fmt_price(self.entry)}\n"
            )
            market_line = (
                f"📊 <b>Current Price:</b> {_fmt_price(self.market_price or self.entry)} <i>(Waiting for retest)</i>\n"
                f"⏳ <b>Rule:</b> Cancel if TP1 reached before limit entry\n"
            )
        else:
            entry_p = self.entry or 0.0
            if self.action == "BUY":
                zone_low = entry_p * 0.9985
                zone_high = entry_p * 1.0020
            else:
                zone_low = entry_p * 0.9980
                zone_high = entry_p * 1.0015

            order_line = (
                f"⚡ <b>Action:</b> Instant Market <b>{self.action} NOW</b>\n"
                f"Entry: {_fmt_price(self.entry)}\n"
                f"📍 <b>Entry Zone:</b> {_fmt_price(zone_low)} – {_fmt_price(zone_high)}\n"
                if self.entry is not None else ""
            )
            market_line = ""

        risk_dist = abs(self.entry - self.stop_loss) if (self.entry is not None and self.stop_loss is not None) else 0.0
        rr1 = (abs(tp1_val - self.entry) / risk_dist) if (risk_dist > 0 and tp1_val is not None) else 2.0
        rr2 = (abs(tp2_val - self.entry) / risk_dist) if (risk_dist > 0 and tp2_val is not None) else 3.0
        rr3 = (abs(tp3_val - self.entry) / risk_dist) if (risk_dist > 0 and tp3_val is not None) else 4.0

        leverage_line = (
            f"Suggested max leverage: <code>{self.suggested_max_leverage:.1f}x</code> "
            f"<i>(stop-out risks ~25% of margin, before fees/funding)</i>\n"
            if self.suggested_max_leverage else ""
        )

        return (
            f"🚨 <b>VIP SIGNAL: {safe_sym}</b> 🚨\n"
            f"<b>{safe_sym}</b>: <b>{self.action} SETUP</b>\n"
            f"Trend: {safe_trend}\n"
            f"Setup score: <code>{self.confidence}/100</code> <i>(heuristic score, not a win probability)</i>\n"
            f"{order_line}"
            f"Stop Loss: {_fmt_price(self.stop_loss)}\n"
            f"TP 1 (1:{rr1:.1f}): {_fmt_price(tp1_val)} <i>(Core Target)</i>\n"
            f"TP 2 (1:{rr2:.1f}): {_fmt_price(tp2_val)} <i>(Runner Target)</i>\n"
            f"TP 3 (1:{rr3:.1f}): {_fmt_price(tp3_val)} <i>(Max Extension)</i>\n"
            f"<i>R:R is gross, before fees, spread, slippage and funding.</i>\n"
            f"{leverage_line}"
            f"{market_line}"
            f"{catalyst_line}"
            f"{smart_money_block}"
            f"Reason: {safe_reason}"
        )


@dataclass(frozen=True)
class StrategySignal:
    name: str
    action: str
    confidence: int
    reason: str


# ---------------------------------------------------------------------------
# Technical indicators
# ---------------------------------------------------------------------------

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta.clip(upper=0))
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi_val = 100.0 - (100.0 / (1.0 + rs))
    pure_up = (avg_loss == 0) & (avg_gain > 0)
    pure_flat = (avg_loss == 0) & (avg_gain == 0)
    rsi_val[pure_up] = 100.0
    rsi_val[pure_flat] = 50.0
    return rsi_val


def atr(prices: pd.DataFrame, period: int = 14) -> pd.Series:
    hl = prices["high"] - prices["low"]
    hc = (prices["high"] - prices["close"].shift()).abs()
    lc = (prices["low"] - prices["close"].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def adx(prices: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder's ADX: Wilder-smoothed TR/+DM/-DM, then Wilder-smoothed DX.

    The previous version used simple rolling means, so its values were not
    comparable to standard ADX thresholds (25 = trending, etc.).
    """
    high = prices["high"].to_numpy(dtype=float)
    low = prices["low"].to_numpy(dtype=float)
    close = prices["close"].to_numpy(dtype=float)
    n = len(prices)
    out = np.full(n, np.nan)
    if n < 2 * period + 1:
        return pd.Series(out, index=prices.index)

    tr = np.zeros(n)
    plus_dm = np.zeros(n)
    minus_dm = np.zeros(n)
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
        up = high[i] - high[i - 1]
        down = low[i - 1] - low[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0

    def wilder_sum(x: np.ndarray) -> np.ndarray:
        """Wilder smoothing seeded with the sum of the first `period` values."""
        sm = np.full(n, np.nan)
        sm[period] = x[1:period + 1].sum()
        for i in range(period + 1, n):
            sm[i] = sm[i - 1] - sm[i - 1] / period + x[i]
        return sm

    tr_s = wilder_sum(tr)
    pdi = np.where(tr_s > 0, 100.0 * wilder_sum(plus_dm) / np.where(tr_s == 0, np.nan, tr_s), 0.0)
    mdi = np.where(tr_s > 0, 100.0 * wilder_sum(minus_dm) / np.where(tr_s == 0, np.nan, tr_s), 0.0)
    denom = pdi + mdi
    dx = np.where(denom > 0, 100.0 * np.abs(pdi - mdi) / np.where(denom == 0, np.nan, denom), 0.0)
    dx[:period] = np.nan

    # First ADX = mean of first `period` DX values, then Wilder recursion.
    first = 2 * period - 1
    if first < n:
        out[first] = np.nanmean(dx[period:first + 1])
        for i in range(first + 1, n):
            out[i] = (out[i - 1] * (period - 1) + dx[i]) / period
    return pd.Series(out, index=prices.index)

def macd(close: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    e12 = close.ewm(span=12, adjust=False).mean()
    e26 = close.ewm(span=26, adjust=False).mean()
    line = e12 - e26
    signal = line.ewm(span=9, adjust=False).mean()
    return line, signal, line - signal


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["ema20"] = d["close"].ewm(span=20, adjust=False).mean()
    d["ema50"] = d["close"].ewm(span=50, adjust=False).mean()
    d["ema100"] = d["close"].ewm(span=100, adjust=False).mean()
    d["ema200"] = d["close"].ewm(span=200, adjust=False).mean()
    d["rsi"] = rsi(d["close"])
    d["atr"] = atr(d)
    d["adx"] = adx(d)
    d["macd_line"], d["macd_signal"], d["macd_hist"] = macd(d["close"])
    d["sma20"] = d["close"].rolling(20).mean()
    d["std20"] = d["close"].rolling(20).std()
    d["upper_band"] = d["sma20"] + 2.5 * d["std20"]
    d["lower_band"] = d["sma20"] - 2.5 * d["std20"]
    d["bb_width"] = ((d["upper_band"] - d["lower_band"]) / d["sma20"].replace(0, np.nan)).fillna(0.02)
    d["hi30"] = d["high"].shift(1).rolling(30).max()
    d["lo20"] = d["low"].shift(1).rolling(20).min()
    if "volume" in d.columns:
        vol_ma = d["volume"].shift(1).rolling(20, min_periods=5).mean().replace(0, np.nan)
        # Missing/zero volume stays NaN (unknown), never a fabricated 1.0x
        # "neutral" that strategies could read as volume confirmation.
        d["rvol"] = (d["volume"] / vol_ma).where(d["volume"] > 0)
    else:
        d["rvol"] = np.nan

    typical_price = (d["high"] + d["low"] + d["close"]) / 3.0
    if "volume" in d.columns:
        tp_vol = (typical_price * d["volume"]).rolling(20, min_periods=5).sum()
        vol_sum = d["volume"].rolling(20, min_periods=5).sum().replace(0, np.nan)
        d["vwap20"] = (tp_vol / vol_sum).fillna(d["sma20"])
    else:
        d["vwap20"] = d["sma20"]

    if "taker_buy_base_vol" in d.columns and "volume" in d.columns:
        tb_sum = d["taker_buy_base_vol"].rolling(3, min_periods=1).sum()
        v_sum = d["volume"].rolling(3, min_periods=1).sum().replace(0, np.nan)
        d["taker_buy_ratio"] = tb_sum / v_sum
    else:
        d["taker_buy_ratio"] = np.nan

    return d


def check_rejection(row: pd.Series, direction: str) -> bool:
    body = abs(row["close"] - row["open"])
    upper_wick = row["high"] - max(row["open"], row["close"])
    lower_wick = min(row["open"], row["close"]) - row["low"]
    total_range = row["high"] - row["low"]

    if total_range == 0:
        return False

    if direction == "buy":
        is_standard_hammer = (
            body > 0
            and lower_wick > body * 1.8
            and lower_wick >= total_range * 0.35
            and row["close"] > row["open"]
        )
        is_pinbar_hammer = (
            lower_wick >= total_range * 0.55
            and upper_wick <= total_range * 0.20
        )
        return bool(is_standard_hammer or is_pinbar_hammer)

    is_standard_star = (
        body > 0
        and upper_wick > body * 1.8
        and upper_wick >= total_range * 0.35
        and row["close"] < row["open"]
    )
    is_pinbar_star = (
        upper_wick >= total_range * 0.55
        and lower_wick <= total_range * 0.20
    )
    return bool(is_standard_star or is_pinbar_star)


def htf_bias(data: pd.DataFrame) -> str:
    if "ema50" not in data.columns:
        return "neutral"
    ema50 = data["ema50"]
    slope = ema50.iloc[-1] - ema50.iloc[-5] if len(ema50) >= 5 else 0.0
    if "ema200" in data.columns and len(data) >= 20:
        close = float(data["close"].iloc[-1])
        e50 = float(ema50.iloc[-1])
        ema200 = float(data["ema200"].iloc[-1])
        if close > ema200 and e50 > ema200 and slope > 0:
            return "bullish"
        if close < ema200 and e50 < ema200 and slope < 0:
            return "bearish"
        return "neutral"
    if slope > 0:
        return "bullish"
    if slope < 0:
        return "bearish"
    return "neutral"


# ===========================================================================
# Crypto & memecoin universe. Live strategies are the three 4H setups near
# the bottom of this file plus the fallback scorer; seven never-called
# strategies were removed in the 2026-12 audit cleanup.
# ===========================================================================

CRYPTO_SYMBOLS = {
    # Major Cryptos (/c1)
    "BTC_USD", "ETH_USD", "SOL_USD", "XRP_USD", "DOGE_USD", "ADA_USD",
    # High-Momentum Altcoins (/c2)
    "BNB_USD", "AVAX_USD", "LINK_USD", "SUI_USD", "NEAR_USD", "LTC_USD",
    # Top Memecoins (/m1)
    "WIF_USD", "PEPE_USD", "SHIB_USD", "BONK_USD", "FLOKI_USD", "BRETT_USD",
    # Trending & Narrative Memecoins (/m2)
    "TRUMP_USD", "BOME_USD", "PENGU_USD", "PEOPLE_USD",
    # Upcomers / Hyperliquid additions
    "HYPE_USD", "FARTCOIN_USD", "POPCAT_USD", "VIRTUAL_USD", "AAVE_USD",
    "UNI_USD", "ENA_USD", "ONDO_USD", "TAO_USD", "FET_USD", "RENDER_USD", "ARB_USD", "OP_USD", "INJ_USD", "TIA_USD", "SEI_USD", "JUP_USD", "GOAT_USD", "PNUT_USD", "MOODENG_USD", "MELANIA_USD", "TURBO_USD", "SPX_USD",
}

CRYPTO_LARGE_CAP = {"BTC_USD", "ETH_USD"}
CRYPTO_MID_CAP = {"SOL_USD", "XRP_USD", "ADA_USD", "BNB_USD", "AVAX_USD", "LINK_USD", "SUI_USD", "NEAR_USD", "LTC_USD", "HYPE_USD", "VIRTUAL_USD", "AAVE_USD", "UNI_USD", "ENA_USD", "ONDO_USD", "TAO_USD", "FET_USD", "RENDER_USD", "ARB_USD", "OP_USD", "INJ_USD", "TIA_USD", "SEI_USD", "JUP_USD"}
CRYPTO_MEME = {
    "DOGE_USD", "WIF_USD", "PEPE_USD", "SHIB_USD", "BONK_USD", "FLOKI_USD",
    "BRETT_USD", "TRUMP_USD", "BOME_USD", "PENGU_USD",
    "PEOPLE_USD", "FARTCOIN_USD", "POPCAT_USD", "GOAT_USD", "PNUT_USD", "MOODENG_USD", "MELANIA_USD", "TURBO_USD", "SPX_USD",
}


def _sl_tp_mult(symbol: str) -> tuple[float, float]:
    if symbol in ("XAU_USD", "US30"):
        return 2.0, 4.0
    if symbol in CRYPTO_LARGE_CAP:
        return 2.0, 3.0  # BTC/ETH: tighter institutional stops
    if symbol in CRYPTO_MID_CAP:
        return 2.5, 3.5  # Mid-caps: standard
    if symbol in CRYPTO_MEME:
        return 3.5, 5.0  # Memecoins: wider stops, bigger runners
    if symbol in CRYPTO_SYMBOLS:
        return 2.5, 3.5  # Fallback for any new crypto
    return 1.8, 3.5


_FACTOR_WEIGHTS = [
    ("trend", 0.30),
    ("structure", 0.25),
    ("momentum", 0.20),
    ("volatility", 0.15),
    ("price_action", 0.10),
]


def _f_trend(data: pd.DataFrame) -> tuple[int, int, list[str], list[str]]:
    last = data.iloc[-1]
    lg, sg = 0, 0
    lr, sr = [], []

    bull_ema = last["close"] > last["ema20"] > last["ema50"]
    bear_ema = last["close"] < last["ema20"] < last["ema50"]
    bull_ribbon = last["ema20"] > last["ema50"] > last["ema100"] > last["ema200"]
    bear_ribbon = last["ema20"] < last["ema50"] < last["ema100"] < last["ema200"]

    if bull_ema:
        lg += 50
        lr.append("bullish EMA 20/50")
    if bear_ema:
        sg += 50
        sr.append("bearish EMA 20/50")
    if bull_ribbon:
        lg += 50
        lr.append("EMA ribbon bull-aligned")
    if bear_ribbon:
        sg += 50
        sr.append("EMA ribbon bear-aligned")

    return lg, sg, lr, sr


def _f_structure(data: pd.DataFrame) -> tuple[int, int, list[str], list[str]]:
    recent = data.iloc[-30:]
    prior = data.iloc[-60:-30]
    lg, sg = 0, 0
    lr, sr = [], []

    if recent["high"].max() > prior["high"].max() and recent["low"].min() > prior["low"].min():
        lg = 100
        lr.append("higher highs/lows")
    if recent["high"].max() < prior["high"].max() and recent["low"].min() < prior["low"].min():
        sg = 100
        sr.append("lower highs/lows")

    return lg, sg, lr, sr


def _f_momentum(data: pd.DataFrame) -> tuple[int, int, list[str], list[str]]:
    last, prev = data.iloc[-1], data.iloc[-2]
    lg, sg = 0, 0
    lr, sr = [], []

    rsi_v = float(last["rsi"]) if pd.notna(last["rsi"]) else 50
    if 50 <= rsi_v <= 70:
        lg += 50
        lr.append(f"RSI {rsi_v:.0f}")
    if 30 <= rsi_v <= 50:
        sg += 50
        sr.append(f"RSI {rsi_v:.0f}")

    macd_rising = last["macd_hist"] > prev["macd_hist"]
    macd_falling = last["macd_hist"] < prev["macd_hist"]
    if last["macd_hist"] > 0 and macd_rising:
        lg += 50
        lr.append("MACD rising bullish")
    if last["macd_hist"] < 0 and macd_falling:
        sg += 50
        sr.append("MACD falling bearish")

    return lg, sg, lr, sr


def _f_volatility(data: pd.DataFrame) -> tuple[int, int, list[str], list[str]]:
    last = data.iloc[-1]
    recent = data.iloc[-30:]
    prior = data.iloc[-60:-30]
    lg, sg = 0, 0
    lr, sr = [], []

    last_adx = float(last["adx"]) if pd.notna(last["adx"]) else 0
    if last_adx >= 25:
        lg += 30
        sg += 30
        lr.append(f"ADX {last_adx:.0f}")
        sr.append(f"ADX {last_adx:.0f}")

    recent_range = recent["high"].max() - recent["low"].min()
    prior_range = prior["high"].max() - prior["low"].min()
    if prior_range > 0 and recent_range < prior_range * 0.7:
        close = float(last["close"])
        if close > recent["high"].iloc[:-1].max():
            lg += 70
            lr.append("compression breakout up")
        elif close < recent["low"].iloc[:-1].min():
            sg += 70
            sr.append("compression breakout down")

    return lg, sg, lr, sr


def _f_price_action(data: pd.DataFrame) -> tuple[int, int, list[str], list[str]]:
    last = data.iloc[-1]
    lg, sg = 0, 0
    lr, sr = [], []

    if check_rejection(last, "buy"):
        lg = 100
        lr.append("bullish rejection")
    if check_rejection(last, "sell"):
        sg = 100
        sr.append("bearish rejection")

    return lg, sg, lr, sr


_FALLBACK_SCORERS = [_f_trend, _f_structure, _f_momentum, _f_volatility, _f_price_action]


def _fallback_scoring(data: pd.DataFrame) -> tuple[str, int, str, int, int]:
    total_long = 0.0
    total_short = 0.0
    all_lr, all_sr = [], []

    for scorer, (_, weight) in zip(_FALLBACK_SCORERS, _FACTOR_WEIGHTS):
        lg, sg, lr, sr = scorer(data)
        total_long += lg * weight
        total_short += sg * weight
        all_lr.extend(lr)
        all_sr.extend(sr)

    long_score = int(total_long)
    short_score = int(total_short)

    last = data.iloc[-1]
    close = float(last["close"])
    open_p = float(last["open"])
    ema20 = float(last["ema20"]) if "ema20" in last and pd.notna(last["ema20"]) else close
    rsi_v = float(last["rsi"]) if "rsi" in last and pd.notna(last["rsi"]) else 50.0
    adx_v = float(last["adx"]) if "adx" in last and pd.notna(last["adx"]) else 20.0
    bb_w = float(last["bb_width"]) if "bb_width" in last and pd.notna(last["bb_width"]) else 0.02

    # 1. Chop / Squeeze Filter: block fallback signals in dead low-volatility chop
    if adx_v < 17 or (adx_v < 19 and bb_w < 0.012):
        return "WAIT", min(max(long_score, short_score), 64), "Low-volatility chop squeeze (ADX < 19)", long_score, short_score

    # 2. Directional Candle, Range Structure & Closed-Candle Confirmation:
    # Block buying into the top 22% of a 20-bar range ceiling or selling into the bottom 22% support floor,
    # and require genuine candle body confirmation when no primary strategy fired.
    prev = data.iloc[-2]
    atr_v = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and last["atr"] > 0 else max(abs(close - open_p), 1e-8)
    has_solid_body = abs(close - open_p) >= 0.22 * atr_v
    prev_bull_ok = float(prev["close"]) >= float(prev["open"])
    prev_bear_ok = float(prev["close"]) <= float(prev["open"])

    ref20 = data.iloc[-21:-1] if len(data) >= 22 else data.iloc[:-1]
    hi20 = float(ref20["high"].max()) if len(ref20) > 0 else close
    lo20 = float(ref20["low"].min()) if len(ref20) > 0 else close
    span20 = hi20 - lo20
    r_pos = ((close - lo20) / span20) if span20 > 0 else 0.50

    bull_range_ok = (r_pos <= 0.78) or (close > hi20)
    bear_range_ok = (r_pos >= 0.22) or (close < lo20)

    bull_candle_ok = close > open_p and has_solid_body and close >= ema20 * 0.999 and rsi_v <= 66 and prev_bull_ok and bull_range_ok
    bear_candle_ok = close < open_p and has_solid_body and close <= ema20 * 1.001 and rsi_v >= 34 and prev_bear_ok and bear_range_ok

    if long_score >= 65 and long_score >= short_score + 12 and bull_candle_ok:
        return "BUY", min(long_score, 68), "; ".join(all_lr), long_score, short_score
    if short_score >= 65 and short_score >= long_score + 12 and bear_candle_ok:
        return "SELL", min(short_score, 68), "; ".join(all_sr), long_score, short_score

    return "WAIT", min(max(long_score, short_score), 64), "Setup not strong enough", long_score, short_score


def _make_report(symbol: str, action: str, confidence: int, trend: str,
                 close: float, atr_val: float, reason: str,
                 data: pd.DataFrame | None = None,
                 catalyst: str | None = None,
                 interval_hours: float = 4.0) -> SignalReport:
    sl_mult, _ = _sl_tp_mult(symbol)
    is_crypto = symbol in CRYPTO_SYMBOLS or symbol in CRYPTO_MEME or symbol in CRYPTO_MID_CAP or symbol in CRYPTO_LARGE_CAP

    # Calibrate swing stop bounds so normal candle noise does not trigger
    # premature stop-outs. Leverage guidance is derived from the stop
    # distance below (never a blanket 10-15x: at 15x a 4.5% stop is ~68%
    # of margin before fees).
    if symbol in CRYPTO_MEME:
        max_risk_pct = 0.045
    elif symbol in CRYPTO_LARGE_CAP:
        max_risk_pct = 0.035
    elif is_crypto:
        max_risk_pct = 0.040
    else:
        max_risk_pct = 0.020
    if is_crypto and interval_hours != 4.0:
        # Stop bounds scale with sqrt(time): a 1H stop floor/cap is half the
        # 4H one, matching ATR's own scaling, instead of forcing 4H-sized
        # risk onto a 1H setup (or letting noise hunt a too-tight stop).
        import math as _math
        _tf_scale = _math.sqrt(max(interval_hours, 0.05) / 4.0)
        max_risk_pct *= _tf_scale
    else:
        _tf_scale = 1.0
    max_risk_dist = close * max_risk_pct

    if is_crypto:
        min_risk_pct = 0.012 * _tf_scale
    elif symbol in ("XAU_USD", "US30"):
        min_risk_pct = 0.004
    else:
        min_risk_pct = 0.002
    if is_crypto:
        min_risk_dist = close * min_risk_pct
    else:
        min_risk_dist = min(max(atr_val * 1.5, close * min_risk_pct), max_risk_dist * 0.85)

    if action == "BUY":
        if not is_crypto and data is not None and len(data) >= 15:
            swing_low = float(data.iloc[-21:-1]["low"].min())
            sl = min(close - atr_val * sl_mult, swing_low - atr_val * 0.5)
        else:
            sl = close - atr_val * sl_mult
        # Enforce minimum risk floor (sl cannot be too close to entry)
        sl = min(sl, close - min_risk_dist)
        # Volatility tier stop cap (sl cannot exceed tier max risk)
        sl = max(sl, close - max_risk_dist)

        if USE_LIMIT_ORDERS:
            pullback = max(0.20 * atr_val, close * 0.0025)
            limit_entry = close - pullback
            if limit_entry <= sl:
                limit_entry = close - (close - sl) * 0.3
            risk = max(limit_entry - sl, close * 1e-8)
            tp1 = limit_entry + risk * 2.0  # 1:2.0 Core Target
            tp2 = limit_entry + risk * 3.0  # 1:3.0 Runner Target
            tp3 = limit_entry + risk * 4.0  # 1:4.0 Max Extension
            entry = limit_entry
            order_type = "LIMIT"
        else:
            risk = close - sl
            tp1 = close + risk * 2.0  # 1:2.0 Core Target
            tp2 = close + risk * 3.0  # 1:3.0 Runner Target
            tp3 = close + risk * 4.0  # 1:4.0 Max Extension
            entry = close
            order_type = "MARKET"
        tp = tp1
    elif action == "SELL":
        if not is_crypto and data is not None and len(data) >= 15:
            swing_high = float(data.iloc[-21:-1]["high"].max())
            sl = max(close + atr_val * sl_mult, swing_high + atr_val * 0.5)
        else:
            sl = close + atr_val * sl_mult
        # Enforce minimum risk floor (sl cannot be too close to entry)
        sl = max(sl, close + min_risk_dist)
        # Volatility tier stop cap (sl cannot exceed tier max risk)
        sl = min(sl, close + max_risk_dist)

        if USE_LIMIT_ORDERS:
            pullback = max(0.20 * atr_val, close * 0.0025)
            limit_entry = close + pullback
            if limit_entry >= sl:
                limit_entry = close + (sl - close) * 0.3
            risk = max(sl - limit_entry, close * 1e-8)
            tp1 = limit_entry - risk * 2.0  # 1:2.0 Core Target
            tp2 = limit_entry - risk * 3.0  # 1:3.0 Runner Target
            tp3 = limit_entry - risk * 4.0  # 1:4.0 Max Extension
            entry = limit_entry
            order_type = "LIMIT"
        else:
            risk = sl - close
            tp1 = close - risk * 2.0  # 1:2.0 Core Target
            tp2 = close - risk * 3.0  # 1:3.0 Runner Target
            tp3 = close - risk * 4.0  # 1:4.0 Max Extension
            entry = close
            order_type = "MARKET"
        tp = tp1
    else:
        sl = tp = tp1 = tp2 = tp3 = None
        entry = None
        order_type = "LIMIT" if USE_LIMIT_ORDERS else "MARKET"

    suggested_max_leverage = None
    if action in ("BUY", "SELL") and entry and sl and entry > 0:
        sl_pct = abs(entry - sl) / entry
        if sl_pct > 0:
            # Cap leverage so a stop-out loses at most ~25% of margin.
            suggested_max_leverage = round(min(20.0, 0.25 / sl_pct), 1)

    return SignalReport(
        symbol=DISPLAY_NAMES.get(symbol, symbol),
        action=action,
        confidence=confidence,
        trend=trend,
        entry=entry if action != "WAIT" else None,
        stop_loss=sl,
        take_profit=tp,
        reason=reason,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        catalyst=catalyst,
        order_type=order_type,
        market_price=close if action != "WAIT" else None,
        suggested_max_leverage=suggested_max_leverage,
    )


def _quality_gate(
    strategies: list[StrategySignal],
    bias: str,
    data: pd.DataFrame,
    symbol: str,
    min_confidence: int = 65,
    interval_hours: float = 4.0,
) -> SignalReport:
    last = data.iloc[-1]
    close = float(last["close"])
    atr_val = float(last["atr"]) if pd.notna(last["atr"]) else 0.0010
    trend = "Bullish" if bias == "bullish" else ("Bearish" if bias == "bearish" else "Ranging")

    if symbol not in CRYPTO_SYMBOLS:
        return _make_report(
            symbol, "WAIT", 0, trend, close, atr_val,
            f"Unsupported symbol {symbol}: not in the traded crypto universe",
            data=data, interval_hours=interval_hours,
        )

    buys = [s for s in strategies if s.action == "BUY"]
    sells = [s for s in strategies if s.action == "SELL"]

    best_buy = max(buys, key=lambda s: s.confidence) if buys else None
    best_sell = max(sells, key=lambda s: s.confidence) if sells else None

    gate_threshold = min_confidence if (min_confidence is not None and min_confidence > 0) else 65

    # Prioritize direction with highest confidence!
    candidates = []
    if best_buy is not None:
        candidates.append((best_buy, "BUY", buys))
    if best_sell is not None:
        candidates.append((best_sell, "SELL", sells))
    candidates.sort(key=lambda item: item[0].confidence, reverse=True)

    for cand, direction, same in candidates:
        catalyst = None

        # Two different strategies agreeing (Confluence)
        unique_strategies = {s.name for s in same}
        if len(unique_strategies) >= 2:
            base_conf = max(s.confidence for s in same)
            confluence_bonus = min(4 * (len(unique_strategies) - 1), 8)
            compounded_conf = min(98, base_conf + confluence_bonus)
            if compounded_conf >= gate_threshold:
                reason = " | ".join(s.reason for s in same)
                return _make_report(symbol, direction, compounded_conf, trend, close, atr_val, reason, data=data, catalyst=catalyst, interval_hours=interval_hours)

        # Quality Gate threshold
        if cand.confidence >= gate_threshold:
            return _make_report(symbol, direction, cand.confidence, trend, close, atr_val, cand.reason, data=data, catalyst=catalyst, interval_hours=interval_hours)

    fb_action, fb_conf, fb_reason, long_s, short_s = _fallback_scoring(data)
    if fb_action != "WAIT":
        # Multi-Timeframe (MTF) 1-Hour / 200-EMA Trend Confluence Check:
        # Block fallback signals that directly fight a clear macro trend (ADX >= 22)
        last_adx = float(last["adx"]) if "adx" in last and pd.notna(last["adx"]) else 0.0
        if (fb_action == "BUY" and bias == "bearish" and last_adx >= 22) or (
            fb_action == "SELL" and bias == "bullish" and last_adx >= 22
        ):
            fb_action = "WAIT"
            fb_reason = f"Blocked counter-trend fallback against {trend} macro bias"
        elif (fb_action == "BUY" and bias == "bullish") or (fb_action == "SELL" and bias == "bearish"):
            fb_conf = min(69, fb_conf + 2)

    if fb_action != "WAIT" and fb_conf >= gate_threshold:
        return _make_report(symbol, fb_action, fb_conf, trend, close, atr_val, fb_reason, data=data, interval_hours=interval_hours)

    raw_wait_conf = min(max(long_s, short_s), fb_conf) if fb_action != "WAIT" else max(long_s, short_s)
    fallback_conf = min(raw_wait_conf, max(0, gate_threshold - 1), 59)
    wait_reason = f"Below setup-score threshold ({fb_conf}/100 < {gate_threshold}/100): {fb_reason}" if fb_action != "WAIT" else fb_reason
    return _make_report(symbol, "WAIT", fallback_conf, trend, close, atr_val, wait_reason, data=data, interval_hours=interval_hours)


_BTC_LEADER_LOCK = threading.Lock()
_BTC_LEADER_CACHE: dict[str, object] = {"ts": 0.0, "data": None}
_BTC_MACRO_OVERRIDE: dict | None = None


def _trim_unclosed_candle(df: pd.DataFrame, interval_hours: float = 4.0) -> pd.DataFrame:
    """Drop the trailing still-forming bar, whatever the row count.

    A bar whose start time is less than one interval ago has not closed;
    signalling on it repaints. Frames without timestamps, or whose last
    bar is not on a ~interval grid, are returned unchanged (freshness
    validation in analyze_setup decides whether that is acceptable).
    """
    if df is None or len(df) < 2 or "time" not in df.columns:
        return df
    try:
        t0 = pd.to_datetime(df["time"].iloc[-2], utc=True, errors="coerce")
        t1 = pd.to_datetime(df["time"].iloc[-1], utc=True, errors="coerce")
        if pd.isna(t0) or pd.isna(t1) or (t1 - t0) < pd.Timedelta(hours=interval_hours * 0.875):
            return df
        age = pd.Timestamp.now(tz="UTC") - t1
        if pd.Timedelta(0) <= age < pd.Timedelta(hours=interval_hours):
            trimmed = df.iloc[:-1].reset_index(drop=True)
            trimmed.attrs.update(df.attrs)
            return trimmed
    except Exception:
        pass
    return df


def _trim_unclosed_4h_candle(df: pd.DataFrame) -> pd.DataFrame:
    return _trim_unclosed_candle(df, 4.0)


def _get_btc_macro_state(symbol: str, data: pd.DataFrame | None = None) -> dict | None:
    """Return latest 4H Bitcoin macro trend snapshot (`close`, `ema50`, `ema200`)."""
    if isinstance(_BTC_MACRO_OVERRIDE, dict):
        return _BTC_MACRO_OVERRIDE

    if symbol == "BTC_USD" and data is not None and not data.empty:
        last = data.iloc[-1]
        if "ema50" in last and "ema200" in last:
            return {
                "close": float(last["close"]),
                "ema20": float(last.get("ema20", last["close"])),
                "ema50": float(last["ema50"]),
                "ema200": float(last["ema200"]),
                "rsi": float(last["rsi"]) if "rsi" in last and pd.notna(last["rsi"]) else 50.0,
                "macd_hist": float(last["macd_hist"]) if "macd_hist" in last and pd.notna(last["macd_hist"]) else 0.0,
                "bias": htf_bias(data),
            }

    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("BACKTEST_MODE"):
        return None

    import time
    # Single-flight: hold the lock across the fetch so 20 scan workers on a
    # cold cache do not all fetch BTC candles at once. Waiters re-check the
    # cache after acquiring the lock (double-checked locking) and reuse the
    # fresh snapshot instead of fetching again.
    with _BTC_LEADER_LOCK:
        now = time.time()
        cached_ts = float(_BTC_LEADER_CACHE.get("ts") or 0.0)
        cached = _BTC_LEADER_CACHE.get("data")
        if isinstance(cached, dict) and "ema200" in cached and (now - cached_ts) <= 60.0:
            return cached
        try:
            from bot.market_data import fetch_live_candles
            btc_raw = fetch_live_candles("BTC_USD", interval="4h", outputsize=300)
            btc_raw = _trim_unclosed_4h_candle(btc_raw)
            if btc_raw is not None and len(btc_raw) >= 40:
                btc_df = compute_indicators(btc_raw)
                b_last = btc_df.iloc[-1]
                btc_state = {
                    "bias": htf_bias(btc_df),
                    "close": float(b_last["close"]),
                    "ema20": float(b_last["ema20"]),
                    "ema50": float(b_last["ema50"]),
                    "ema200": float(b_last["ema200"]),
                    "rsi": float(b_last["rsi"]) if pd.notna(b_last["rsi"]) else 50.0,
                    "macd_hist": float(b_last["macd_hist"]) if pd.notna(b_last["macd_hist"]) else 0.0,
                }
                _BTC_LEADER_CACHE["ts"] = time.time()
                _BTC_LEADER_CACHE["data"] = btc_state
                return btc_state
        except Exception:
            pass
        if isinstance(cached, dict) and (now - cached_ts) <= 600.0:
            return cached
        return None


def _btc_direction_ok(btc_state: dict | None, side: str, data_last: pd.Series, require_strong_bull: bool = False) -> bool:
    if isinstance(btc_state, dict) and "ema200" in btc_state:
        bc = float(btc_state["close"])
        be50 = float(btc_state["ema50"])
        be200 = float(btc_state["ema200"])
        if side == "BUY":
            return bc > be200 and (not require_strong_bull or be50 > be200)
        return bc < be200
    # Fallback when offline BTC context unavailable (e.g., standalone unit test): use coin's macro alignment
    cc = float(data_last["close"])
    ce50 = float(data_last["ema50"])
    ce200 = float(data_last["ema200"])
    if side == "BUY":
        return cc > ce200 and ce50 > ce200
    return cc < ce200 and ce50 < ce200



def _graduated_score(base: float, action: str, last: pd.Series,
                     extension_atr: float, rsi_ideal: float,
                     rsi_span: float = 14.0) -> int:
    """Continuous quality adjustment on top of a strategy's base score.

    The three 4H strategies used to emit fixed 86/84/85, so ranking 45
    pairs was mostly watchlist order. This spreads firing setups roughly
    78-95 from measurable quality: RSI position vs the strategy's ideal,
    extension beyond EMA20/breakout level (closer = less chasing), ADX
    trend strength, relative volume, and EMA50/200 separation in ATRs.
    Adjustments are bounded and can only reward a setup that already met
    every hard strategy condition -- a weak/non-firing setup never gets
    here, so nothing crosses the 80 bar that did not genuinely qualify.
    Missing indicators contribute 0 (neutral), never a fabricated bonus.
    """
    score = float(base)
    try:
        rsi_v = float(last["rsi"]) if "rsi" in last and pd.notna(last["rsi"]) else None
    except Exception:
        rsi_v = None
    if rsi_v is not None and rsi_span > 0:
        # +3 at the ideal RSI, fading to -2 at the edge of the allowed band.
        closeness = max(0.0, 1.0 - abs(rsi_v - rsi_ideal) / rsi_span)
        score += -2.0 + 5.0 * closeness
    # Extension: 0 ATR past the level = +3, 1 ATR (the chase cap) = 0.
    ext = min(max(float(extension_atr or 0.0), 0.0), 1.0)
    score += 3.0 * (1.0 - ext)
    try:
        adx_v = float(last["adx"]) if "adx" in last and pd.notna(last["adx"]) else None
    except Exception:
        adx_v = None
    if adx_v is not None:
        # ADX 15 (no trend) = -1, 40+ (strong trend) = +3.
        score += -1.0 + 4.0 * min(max((adx_v - 15.0) / 25.0, 0.0), 1.0)
    try:
        rvol_v = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else None
    except Exception:
        rvol_v = None
    if rvol_v is not None and rvol_v > 0:
        # RVol 0.8x = 0, 2.0x+ = +3. Thin volume never subtracts (no
        # liquidity floor by owner decision); it just earns no bonus.
        score += 3.0 * min(max((rvol_v - 0.8) / 1.2, 0.0), 1.0)
    try:
        atr_v = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) else 0.0
        sep = abs(float(last["ema50"]) - float(last["ema200"])) / atr_v if atr_v > 0 else 0.0
        score += 2.0 * min(sep / 2.0, 1.0)
    except Exception:
        pass
    return int(round(min(95.0, max(78.0, score))))


def _crypto_trend_pullback_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None, tf_label: str = "4H") -> StrategySignal:
    """Trend pullback: an actual dip toward EMA20 in the last 6 bars, then a
    reclaim — not merely "uptrend + green candle". Extension cap: close may
    not be more than 1 ATR beyond EMA20 (no chasing)."""
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal(f"{tf_label} Trend Pullback", "HOLD", 0, "")
    last = data.iloc[-1]
    prior = data.iloc[-7:-1]  # the 6 bars before the signal bar
    close = float(last["close"])
    open_p = float(last["open"])
    ema20 = float(last["ema20"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) else 0.0
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    if atr_val <= 0 or len(prior) < 3:
        return StrategySignal(f"{tf_label} Trend Pullback", "HOLD", 0, "")

    if ema50 > ema200 and _btc_direction_ok(btc_state, "BUY", last):
        dipped = bool(
            (prior["low"] <= prior["ema20"] * 1.002).any()
            or (prior["close"] <= prior["ema20"] * 1.005).any()
            or (prior["rsi"].min() <= 45.0 and curr_rsi > float(prior["rsi"].min()))
        )
        not_extended = (close - ema20) <= 1.0 * atr_val
        if dipped and not_extended and 38.0 <= curr_rsi <= 50.0 and close > open_p and close > ema20:
            return StrategySignal(
                f"{tf_label} Trend Pullback", "BUY",
                _graduated_score(80, "BUY", last, (close - ema20) / atr_val, rsi_ideal=44.0),
                f"{tf_label} Trend Pullback BUY (dip to EMA20 reclaimed, RSI {curr_rsi:.0f}, within 1 ATR of EMA20, macro bullish)",
            )
    elif ema50 < ema200 and _btc_direction_ok(btc_state, "SELL", last):
        bounced = bool(
            (prior["high"] >= prior["ema20"] * 0.998).any()
            or (prior["close"] >= prior["ema20"] * 0.995).any()
            or (prior["rsi"].max() >= 55.0 and curr_rsi < float(prior["rsi"].max()))
        )
        not_extended = (ema20 - close) <= 1.0 * atr_val
        if bounced and not_extended and 50.0 <= curr_rsi <= 62.0 and close < open_p and close < ema20:
            return StrategySignal(
                f"{tf_label} Trend Pullback", "SELL",
                _graduated_score(80, "SELL", last, (ema20 - close) / atr_val, rsi_ideal=56.0),
                f"{tf_label} Trend Pullback SELL (bounce to EMA20 rejected, RSI {curr_rsi:.0f}, within 1 ATR of EMA20, macro bearish)",
            )
    return StrategySignal(f"{tf_label} Trend Pullback", "HOLD", 0, "")


def _crypto_bull_breakout_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None, tf_label: str = "4H") -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal(f"{tf_label} Bull Breakout", "HOLD", 0, "")
    last = data.iloc[-1]
    hi30 = last.get("hi30")
    if hi30 is None or pd.isna(hi30):
        return StrategySignal(f"{tf_label} Bull Breakout", "HOLD", 0, "")
    close = float(last["close"])
    ema20 = float(last["ema20"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) else 0.0
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    # Missing volume = unknown = no volume confirmation (never default 1.0x).
    rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 0.0

    if (
        ema50 > ema200
        and ema20 > ema50
        and _btc_direction_ok(btc_state, "BUY", last, require_strong_bull=True)
        and close > float(hi30)
        # Extension cap: do not chase a close already >1 ATR past the level.
        and atr_val > 0 and (close - float(hi30)) <= 1.0 * atr_val
        and curr_rsi < 68.0
        and rvol >= 1.15
    ):
        return StrategySignal(
            f"{tf_label} Bull Breakout", "BUY",
            _graduated_score(79, "BUY", last, (close - float(hi30)) / atr_val, rsi_ideal=60.0),
            f"{tf_label} Bull Breakout BUY (30-bar high break within 1 ATR, RVol {rvol:.1f}x, RSI {curr_rsi:.0f})",
        )
    return StrategySignal(f"{tf_label} Bull Breakout", "HOLD", 0, "")


def _crypto_bear_breakdown_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None, tf_label: str = "4H") -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal(f"{tf_label} Bear Breakdown", "HOLD", 0, "")
    last = data.iloc[-1]
    lo20 = last.get("lo20")
    if lo20 is None or pd.isna(lo20):
        return StrategySignal(f"{tf_label} Bear Breakdown", "HOLD", 0, "")
    close = float(last["close"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) else 0.0
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 0.0

    if (
        ema50 < ema200
        and _btc_direction_ok(btc_state, "SELL", last)
        and close < float(lo20)
        and atr_val > 0 and (float(lo20) - close) <= 1.0 * atr_val
        and rvol >= 1.15
        and curr_rsi > 32.0
    ):
        return StrategySignal(
            f"{tf_label} Bear Breakdown", "SELL",
            _graduated_score(79, "SELL", last, (float(lo20) - close) / atr_val, rsi_ideal=40.0),
            f"{tf_label} Bear Breakdown SELL (20-bar support break within 1 ATR, RVol {rvol:.1f}x, RSI {curr_rsi:.0f})",
        )
    return StrategySignal(f"{tf_label} Bear Breakdown", "HOLD", 0, "")

def _check_btc_leader_veto(symbol: str, action: str) -> tuple[bool, str]:
    """
    Market-Leader Correlation Guard:
    Prevents opening altcoin/memecoin BUY baskets when Bitcoin (BTC_USD) is actively dumping,
    or altcoin/memecoin SELL baskets when Bitcoin is actively surging.
    """
    if symbol == "BTC_USD" or symbol not in CRYPTO_SYMBOLS or action not in ("BUY", "SELL"):
        return False, ""
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("BACKTEST_MODE"):
        return False, ""

    btc_state = _get_btc_macro_state("BTC_USD")
    if not isinstance(btc_state, dict):
        return False, ""

    b_bias = str(btc_state.get("bias") or "neutral")
    b_close = float(btc_state.get("close") or 0.0)
    b_ema20 = float(btc_state.get("ema20") or 0.0)
    b_rsi = float(btc_state.get("rsi") or 50.0)
    b_macd = float(btc_state.get("macd_hist") or 0.0)

    if action == "BUY" and b_bias == "bearish" and b_rsi <= 43.0 and b_close < b_ema20 * 0.997 and b_macd < 0:
        return True, f"BTC Market-Leader Veto: Bitcoin is actively dumping (Bearish, RSI {b_rsi:.0f}) — Altcoin BUY blocked"
    if action == "SELL" and b_bias == "bullish" and b_rsi >= 57.0 and b_close > b_ema20 * 1.003 and b_macd > 0:
        return True, f"BTC Market-Leader Veto: Bitcoin is actively surging (Bullish, RSI {b_rsi:.0f}) — Altcoin SELL blocked"

    return False, ""


def _wait_report(report: SignalReport, confidence: int, reason: str,
                 smart_money: str | None = None) -> SignalReport:
    return replace(
        report, action="WAIT", confidence=confidence, entry=None,
        stop_loss=None, take_profit=None, tp1=None, tp2=None, tp3=None,
        reason=reason, suggested_max_leverage=None,
        smart_money=smart_money if smart_money is not None else report.smart_money,
    )



_SM_CACHE_LOCK = threading.Lock()
_SM_CACHE: dict[str, tuple[float, object]] = {}
_SM_CACHE_TTL_SEC = 300.0


def _get_smart_money(symbol: str, data: pd.DataFrame):
    """Smart-money metrics for a candidate, cached per symbol ~5 minutes.

    Returns None when the pair has no Binance derivatives coverage or the
    fetch fails -- callers treat that as modifier 0 / no veto, never a crash.
    """
    import time
    now = time.time()
    with _SM_CACHE_LOCK:
        hit = _SM_CACHE.get(symbol)
        if hit is not None and (now - hit[0]) <= _SM_CACHE_TTL_SEC:
            return hit[1]
    metrics = None
    try:
        from bot.binance_engine import analyze_binance_smart_money
        metrics = analyze_binance_smart_money(symbol, data)
    except Exception as sm_err:
        print(f"[SignalEngine] Binance smart money error for {symbol}: {sm_err}")
        metrics = None
    # A metrics object with no evidence at all (no taker data, no
    # derivatives) is "no coverage", not a neutral reading.
    if metrics is not None and not getattr(metrics, "summary_text", None) \
            and not getattr(metrics, "confidence_modifier", 0):
        metrics = None
    with _SM_CACHE_LOCK:
        _SM_CACHE[symbol] = (now, metrics)
    return metrics


def _analyze_crypto_setup(
    symbol: str,
    data: pd.DataFrame,
    bias: str,
    min_confidence: int = 65,
    interval_hours: float = 4.0,
) -> SignalReport:
    """
    Crypto pipeline: three trend/breakout strategies on the given timeframe
    + fallback scorer, then RSI/BTC/news vetoes and signed smart-money
    score adjustment. BTC macro context is always the 4H picture, even
    when analysing 1H bars (1H entry, 4H direction).
    """
    # Historical backtests must not mix today's live derivatives/news context
    # into old candles. Keep only features available from the candle window.
    backtest_mode = os.getenv("BACKTEST_MODE", "").strip().lower() in ("1", "true", "yes")

    # Smart money is fetched ONLY for an actual BUY/SELL candidate below,
    # not for all 45 symbols every cycle (that was up to 135 HTTP calls
    # before knowing whether any setup existed).
    sm_metrics = None
    sm_text = None

    if interval_hours == 4.0:
        btc_state = _get_btc_macro_state(symbol, data)
    else:
        # Do not mistake BTC's own 1H bars for the 4H macro picture.
        btc_state = _get_btc_macro_state("BTC_USD")
    tf_label = _tf_label(interval_hours)
    strategies = [
        _crypto_trend_pullback_4h(data, symbol, btc_state, tf_label),
        _crypto_bull_breakout_4h(data, symbol, btc_state, tf_label),
        _crypto_bear_breakdown_4h(data, symbol, btc_state, tf_label),
    ]

    report = _quality_gate(strategies, bias, data, symbol, min_confidence,
                           interval_hours=interval_hours)

    # ADX trend-strength gate: no signal in sideways chop. Fail-closed
    # when ADX is missing/NaN -- with >=220 bars it should always exist,
    # and an unverifiable trend is not a tradeable one. Confidence is
    # preserved so the card shows the setup that was blocked and why.
    if report.action in ("BUY", "SELL"):
        last_row = data.iloc[-1]
        adx_v = float(last_row["adx"]) if "adx" in last_row and pd.notna(last_row["adx"]) else None
        if adx_v is None or adx_v < ADX_MIN_TREND:
            adx_txt = f"{adx_v:.0f}" if adx_v is not None else "unavailable"
            return _wait_report(
                report, report.confidence,
                f"⛔ ADX trend gate: ADX {adx_txt} < {ADX_MIN_TREND:.0f} "
                f"({tf_label} sideways chop — no trend, no signal): {report.reason}",
                sm_text)

    # RSI exhaustion guard: no selling the bottom / buying the top.
    if report.action in ("BUY", "SELL"):
        last_row = data.iloc[-1]
        curr_rsi = float(last_row["rsi"]) if "rsi" in last_row and pd.notna(last_row["rsi"]) else 50.0

        if report.action == "SELL" and curr_rsi <= 32.0:
            return _wait_report(report, 40,
                f"⛔ RSI Oversold Climax ({curr_rsi:.0f} ≤ 32) — Short blocked to protect against selling local bottom / relief bounce",
                sm_text)
        if report.action == "BUY" and curr_rsi >= 68.0:
            return _wait_report(report, 40,
                f"⛔ RSI Overbought Climax ({curr_rsi:.0f} ≥ 68) — Long blocked to protect against buying extended top",
                sm_text)

        btc_vetoed, btc_reason = _check_btc_leader_veto(symbol, report.action)
        if btc_vetoed:
            return _wait_report(report, 42, f"⛔ {btc_reason}", sm_text)

        if not backtest_mode:
            try:
                from bot.news_engine import should_pause_for_news_whipsaw
                news_paused, news_pause_reason = should_pause_for_news_whipsaw(symbol)
                if news_paused:
                    return _wait_report(report, 42, f"⛔ {news_pause_reason}", sm_text)
            except Exception:
                pass

    if report.action in ("BUY", "SELL") and not backtest_mode:
        sm_metrics = _get_smart_money(symbol, data)
        sm_text = sm_metrics.summary_text if sm_metrics and sm_metrics.summary_text else None
        if sm_metrics is None:
            # No derivatives coverage for this pair: modifier 0, no veto,
            # and the reason says so instead of silently pretending.
            report = replace(report, reason=report.reason + " (no Binance derivatives coverage; smart-money modifier 0)")

    # Smart-money veto, then SIGNED score adjustment: evidence for the trade
    # adds, evidence against it subtracts, neutral does nothing. (Previously
    # opposing evidence could only ever inflate the score.)
    if sm_metrics and report.action in ("BUY", "SELL"):
        is_vetoed, veto_reason = sm_metrics.is_vetoed(report.action)
        if is_vetoed:
            return _wait_report(report, 45,
                f"⛔ {veto_reason} (Signal vetoed to protect capital)", sm_text)

        modifier = int(sm_metrics.confidence_modifier or 0)
        aligned = (
            (report.action == "BUY" and sm_metrics.bias == "BULLISH")
            or (report.action == "SELL" and sm_metrics.bias == "BEARISH")
        )
        opposed = (
            (report.action == "BUY" and sm_metrics.bias == "BEARISH")
            or (report.action == "SELL" and sm_metrics.bias == "BULLISH")
        )
        delta = modifier if aligned else (-modifier if opposed else 0)
        conf = max(0, min(98, report.confidence + delta))
        # Threshold integrity: the signed adjustment must not smuggle a
        # sub-threshold score through as a signal. An 86 opposed by smart
        # money (-15) is a 71 -- below an 80 AutoPilot bar it is a WAIT,
        # never a BUY/SELL labelled as meeting the bar.
        gate_threshold = min_confidence if (min_confidence is not None and min_confidence > 0) else 65
        if conf < gate_threshold:
            return _wait_report(
                report, conf,
                f"Below setup-score threshold after smart-money adjustment "
                f"({conf}/100 < {gate_threshold}/100): {report.reason}",
                sm_text)
        return replace(report, confidence=conf, smart_money=sm_text)

    if sm_text:
        return replace(report, smart_money=sm_text)
    return report


def _freshness_problem(prices: pd.DataFrame, interval_hours: float = 4.0) -> str | None:
    """Validate fresh, ordered bars of the expected spacing. Reason or None."""
    label = _tf_label(interval_hours)
    if "time" not in prices.columns:
        return "Stale/unverifiable data: candles have no timestamps"
    times = pd.to_datetime(prices["time"], utc=True, errors="coerce")
    if times.isna().any():
        return "Stale/unverifiable data: unparseable candle timestamps"
    if not times.is_monotonic_increasing or times.duplicated().any():
        return "Stale/unverifiable data: candle timestamps out of order or duplicated"
    if len(times) >= 3:
        spacing_h = times.diff().dt.total_seconds().iloc[1:] / 3600.0
        median_spacing = float(spacing_h.iloc[-50:].median())
        if not (interval_hours * 0.875 <= median_spacing <= interval_hours * 1.125):
            return (
                f"Wrong timeframe: median bar spacing is {median_spacing:.2f}h, "
                f"expected ~{interval_hours:g}h bars for this strategy"
            )
    now = pd.Timestamp.now(tz="UTC")
    last_start = times.iloc[-1]
    if last_start > now + pd.Timedelta(minutes=15):
        return "Stale/unverifiable data: last candle is dated in the future"
    # After trimming the forming bar, the last closed bar started
    # 1-2 intervals ago (4H: 4-8h; 1H: 1-2h).
    max_age = pd.Timedelta(hours=2 * interval_hours, minutes=15)
    if now - last_start > max_age:
        return (
            f"Stale data: last closed {label} candle started {last_start:%Y-%m-%d %H:%M} UTC "
            f"({(now - last_start).total_seconds() / 3600.0:.1f}h ago); refusing to signal on it"
        )
    return None


def _volume_data_problem(symbol: str, prices: pd.DataFrame, require_fresh: bool) -> str | None:
    """No liquidity floor (owner's watchlist is the filter).

    The only volume-related block left is a data-integrity one: in
    fresh/live mode, a feed with no volume data at all cannot be verified,
    so the signal waits. Any real volume, however thin, passes.
    """
    if "volume" not in prices.columns or prices["volume"].fillna(0).le(0).all():
        if require_fresh:
            return "Unverifiable data: feed returned no volume data for this market"
        return None
    return None


def _apply_live_price_check(report: SignalReport, live_price: float | None,
                            atr_val: float) -> SignalReport:
    """Cancel a signal whose entry price the market has already left behind."""
    if live_price is None or report.action not in ("BUY", "SELL") or not report.entry:
        return report
    try:
        live = float(live_price)
    except (TypeError, ValueError):
        live = float("nan")
    if not (live > 0) or live != live:  # non-positive or NaN
        return _wait_report(report, report.confidence,
                            "price moved/stale entry: live price unavailable or invalid; signal cancelled")
    entry = float(report.entry)
    tp1 = report.tp1 or report.take_profit
    beyond = (
        (report.action == "BUY" and ((report.stop_loss and live <= report.stop_loss) or (tp1 and live >= tp1)))
        or (report.action == "SELL" and ((report.stop_loss and live >= report.stop_loss) or (tp1 and live <= tp1)))
    )
    tolerance = max(0.005 * entry, 0.75 * atr_val if atr_val and atr_val > 0 else 0.0)
    moved = abs(live - entry)
    if beyond or moved > tolerance:
        pct = (live - entry) / entry * 100.0
        return _wait_report(
            report, report.confidence,
            f"price moved/stale entry: live price {_fmt_num(live)} is {pct:+.2f}% from "
            f"signal entry {_fmt_num(entry)}"
            + (" and already beyond TP1/SL" if beyond else "")
            + "; signal cancelled, wait for a fresh setup",
        )
    return replace(report, market_price=live)


def analyze_setup(
    symbol: str,
    prices: pd.DataFrame,
    min_confidence: int = 60,
    session_key: str | None = None,
    live_price: float | None = None,
    require_fresh: bool = False,
    interval: str = "4h",
) -> SignalReport:
    """Analyse a candle frame (default 4H; AutoPilot also runs 1H).

    live_price: current market price at send time; a BUY/SELL whose entry
        the market has already moved away from (or through TP1/SL) is
        downgraded to WAIT. Callers sending live signals should pass
        bot.market_data.fetch_live_price(symbol).
    require_fresh: validate timestamps (present, ordered, spacing matching
        *interval*, last closed bar started <=2 intervals + 15m ago) and
        require volume data. Live callers should pass True; backtests
        leave it False.
    interval: bar interval of *prices* ("1h" or "4h" for AutoPilot).
    """
    interval_hours = _interval_hours(interval)
    display = DISPLAY_NAMES.get(symbol, symbol)
    if symbol not in CRYPTO_SYMBOLS:
        return SignalReport(display, "WAIT", 0, "Unknown", None, None, None,
                            f"Unsupported symbol {symbol}: not in the traded crypto universe")
    if prices is None or len(prices) < MIN_BARS_FOR_SIGNAL:
        have = 0 if prices is None else len(prices)
        return SignalReport(
            display, "WAIT", 0, "Unknown", None, None, None,
            f"Not enough history: need at least {MIN_BARS_FOR_SIGNAL} bars for "
            f"EMA200-based signals, got {have}",
        )

    prices = _trim_unclosed_candle(prices, interval_hours)
    if len(prices) < MIN_BARS_FOR_SIGNAL:
        return SignalReport(
            display, "WAIT", 0, "Unknown", None, None, None,
            f"Not enough history after dropping the forming candle: "
            f"{len(prices)} closed bars, need {MIN_BARS_FOR_SIGNAL}",
        )
    if require_fresh:
        problem = _freshness_problem(prices, interval_hours)
        if problem:
            return SignalReport(display, "WAIT", 0, "Unknown", None, None, None, problem)
    problem = _volume_data_problem(symbol, prices, require_fresh)
    if problem:
        return SignalReport(display, "WAIT", 0, "Unknown", None, None, None, problem)

    data = compute_indicators(prices)
    bias = htf_bias(data)
    report = _analyze_crypto_setup(symbol, data, bias, min_confidence=min_confidence,
                                   interval_hours=interval_hours)
    atr_val = float(data["atr"].iloc[-1]) if "atr" in data.columns and pd.notna(data["atr"].iloc[-1]) else 0.0
    return _apply_live_price_check(report, live_price, atr_val)


def compute_trade_levels(symbol: str, action: str, prices: pd.DataFrame) -> SignalReport:
    """
    Computes exact structural Entry, Stop Loss, and 1:2 TP1 for a requested BUY/SELL action,
    even if a re-scan moments later returned WAIT or a different direction.
    Entry is the last CLOSED 4H close (forming bar trimmed).
    """
    raw_act = str(action or "").strip().upper()
    if raw_act in ("BUY", "LONG"):
        clean_act = "BUY"
    elif raw_act in ("SELL", "SHORT"):
        clean_act = "SELL"
    else:
        return SignalReport(DISPLAY_NAMES.get(symbol, symbol), "WAIT", 0, "Unknown", None, None, None, "Invalid trade direction")

    if prices is None or prices.empty:
        return SignalReport(DISPLAY_NAMES.get(symbol, symbol), "WAIT", 0, "Unknown", None, None, None, "Not enough candle data")

    prices = _trim_unclosed_4h_candle(prices)
    data = compute_indicators(prices) if "atr" not in prices.columns else prices
    last = data.iloc[-1]
    close = float(last["close"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and float(last["atr"]) > 0 else close * 0.005
    # User-directed entry: no setup was scored, so score is 0 (not an invented 75).
    return _make_report(symbol, clean_act, 0, "Directional", close, atr_val, "Direct execution (user-directed, no setup score)", data=data)
