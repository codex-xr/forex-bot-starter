from dataclasses import dataclass
import html
import os
import threading
import numpy as np
import pandas as pd
from dotenv import load_dotenv

from bot.symbols import DISPLAY_NAMES

load_dotenv()

USE_LIMIT_ORDERS = os.getenv("USE_LIMIT_ORDERS", "false").lower() in ("true", "1", "yes")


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

    def to_message(self, index: int | None = None, bet_size: float = 10.0) -> str:
        safe_sym = html.escape(self.symbol)
        safe_reason = html.escape(self.reason)
        safe_trend = html.escape(self.trend)
        smart_money_block = f"\n🏛️ <b>Binance Smart Money:</b>\n{self.smart_money}\n" if self.smart_money else ""

        if self.action == "WAIT":
            return (
                f"<b>{safe_sym}</b>: <code>WAIT</code>\n"
                f"Trend: {safe_trend}\n"
                f"Confidence: <code>{self.confidence}%</code>\n"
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

        return (
            f"🚨 <b>VIP SIGNAL: {safe_sym}</b> 🚨\n"
            f"<b>{safe_sym}</b>: <b>{self.action} SETUP</b>\n"
            f"Trend: {safe_trend}\n"
            f"Confidence: <code>{self.confidence}%</code>\n"
            f"{order_line}"
            f"Stop Loss: {_fmt_price(self.stop_loss)}\n"
            f"TP 1 (1:{rr1:.1f}): {_fmt_price(tp1_val)} <i>(Core Target)</i>\n"
            f"TP 2 (1:{rr2:.1f}): {_fmt_price(tp2_val)} <i>(Runner Target)</i>\n"
            f"TP 3 (1:{rr3:.1f}): {_fmt_price(tp3_val)} <i>(Max Extension)</i>\n"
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
    high = prices["high"]
    low = prices["low"]
    close = prices["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs(),
    ], axis=1).max(axis=1)

    up = high - high.shift()
    down = low.shift() - low
    plus_dm = pd.Series(0.0, index=prices.index)
    minus_dm = pd.Series(0.0, index=prices.index)
    plus_dm.loc[(up > down) & (up > 0)] = up
    minus_dm.loc[(down > up) & (down > 0)] = down

    tr_s = tr.rolling(period).mean()
    pdi = 100 * (plus_dm.rolling(period).mean() / tr_s.replace(0, np.nan))
    mdi = 100 * (minus_dm.rolling(period).mean() / tr_s.replace(0, np.nan))
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.rolling(period).mean()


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
        raw_rvol = (d["volume"] / vol_ma).fillna(1.0)
        d["rvol"] = raw_rvol
        is_4h_plus = False
        if "time" in d.columns and len(d) >= 2:
            try:
                t_prev = pd.to_datetime(d["time"].iloc[-2], utc=True, errors="coerce")
                t_last = pd.to_datetime(d["time"].iloc[-1], utc=True, errors="coerce")
                if pd.notna(t_prev) and pd.notna(t_last) and (t_last - t_prev) >= pd.Timedelta(hours=3, minutes=30):
                    is_4h_plus = True
            except Exception:
                pass
        # If an unclosed sub-4H live candle just opened and volume is still partial, carry over closed candle RVol
        if not is_4h_plus and len(d) >= 2 and d["rvol"].iloc[-1] < 0.55 and d["rvol"].iloc[-2] >= 1.10:
            d.iloc[-1, d.columns.get_loc("rvol")] = float(d["rvol"].iloc[-2])
    else:
        d["rvol"] = 1.0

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
        d["taker_buy_ratio"] = (tb_sum / v_sum).fillna(0.50)
    else:
        d["taker_buy_ratio"] = 0.50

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
# 🚀 PART 1: CRYPTO & MEMECOIN STRATEGY ENGINE (100% UNTOUCHED & ISOLATED)
# ===========================================================================

CRYPTO_SYMBOLS = {
    # Major Cryptos (/c1)
    "BTC_USD", "ETH_USD", "SOL_USD", "XRP_USD", "DOGE_USD", "ADA_USD",
    # High-Momentum Altcoins (/c2)
    "BNB_USD", "AVAX_USD", "LINK_USD", "SUI_USD", "NEAR_USD", "LTC_USD",
    # Top Memecoins (/m1)
    "WIF_USD", "PEPE_USD", "SHIB_USD", "BONK_USD", "FLOKI_USD", "BRETT_USD", "ANSEM_USD",
    # Trending & Narrative Memecoins (/m2)
    "TRUMP_USD", "BOME_USD", "PENGU_USD", "MOG_USD", "PEOPLE_USD", "ELON_USD",
}

CRYPTO_LARGE_CAP = {"BTC_USD", "ETH_USD"}
CRYPTO_MID_CAP = {"SOL_USD", "XRP_USD", "ADA_USD", "BNB_USD", "AVAX_USD", "LINK_USD", "SUI_USD", "NEAR_USD", "LTC_USD"}
CRYPTO_MEME = {
    "DOGE_USD", "WIF_USD", "PEPE_USD", "SHIB_USD", "BONK_USD", "FLOKI_USD",
    "BRETT_USD", "ANSEM_USD", "TRUMP_USD", "BOME_USD", "PENGU_USD", "MOG_USD",
    "PEOPLE_USD", "ELON_USD",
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


def _crypto_momentum_surge(data: pd.DataFrame, symbol: str) -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS:
        return StrategySignal("Crypto Momentum Surge", "HOLD", 0, "")

    last = data.iloc[-1]
    prev = data.iloc[-2]
    close = float(last["close"])
    open_p = float(last["open"])
    body = abs(close - open_p)
    total_range = float(last["high"] - last["low"])
    last_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50
    last_adx = float(last["adx"]) if pd.notna(last["adx"]) else 0

    if last_adx < 18 or total_range == 0:
        return StrategySignal("Crypto Momentum Surge", "HOLD", 0, "")

    ref = data.iloc[-21:-1]
    prior_high = float(ref["high"].max())
    prior_low = float(ref["low"].min())

    last_rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.2
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and last["atr"] > 0 else max(total_range, 1e-8)

    # Anti-chasing filter: avoid buying/selling the extreme tip of an overextended climax candle
    is_overextended = (total_range > 2.8 * atr_val) or (abs(close - float(last["ema20"])) > 2.4 * atr_val)

    has_ema200 = "ema200" in last and pd.notna(last["ema200"])
    macro_bull = (close >= last["ema200"] and last["ema50"] >= last["ema200"]) if has_ema200 else True
    macro_bear = (close <= last["ema200"] and last["ema50"] <= last["ema200"]) if has_ema200 else True

    range_span = prior_high - prior_low
    range_pos = ((close - prior_low) / range_span) if range_span > 0 else 0.50
    has_real_body = body >= 0.25 * atr_val
    prev_bull = float(prev["close"]) >= float(prev["open"])
    prev_bear = float(prev["close"]) <= float(prev["open"])

    ema_spread = abs(float(last["ema20"]) - float(last["ema50"]))
    bull_trend = macro_bull and last["ema20"] > last["ema50"] and close > last["ema20"] * 0.998
    bear_trend = macro_bear and last["ema20"] < last["ema50"] and close < last["ema20"] * 1.002

    if bull_trend and 48 <= last_rsi <= 68 and last["macd_hist"] > 0:
        is_breakout = (
            not is_overextended
            and close > prior_high
            and close > open_p
            and body >= 0.35 * total_range
            and last_rvol >= 1.20
            and last_adx >= 20
        )
        is_ema_bounce = (
            not is_overextended
            and ema_spread >= 0.35 * atr_val
            and range_pos <= 0.70
            and (has_real_body or prev_bull)
            and prev["low"] <= last["ema20"] * 1.0018
            and close >= last["ema20"]
            and last_adx >= 20
            and last_rvol >= 1.10
            and (check_rejection(last, "buy") or (close > open_p and body >= 0.42 * total_range))
        )

        if is_breakout:
            rvol_str = f", RVol {last_rvol:.1f}x" if last_rvol > 1.0 else ""
            return StrategySignal(
                "Crypto Momentum Surge", "BUY", 86,
                f"High-volume breakout ({_fmt_num(close)} > {_fmt_num(prior_high)}), RSI {last_rsi:.0f}, ADX {last_adx:.0f}{rvol_str}",
            )
        if is_ema_bounce:
            return StrategySignal(
                "Crypto Momentum Surge", "BUY", 72,
                f"EMA 20 dynamic support bounce, RSI {last_rsi:.0f}, RVol {last_rvol:.1f}x trend continuation",
            )

    if bear_trend and 32 <= last_rsi <= 52 and last["macd_hist"] < 0:
        is_breakdown = (
            not is_overextended
            and close < prior_low
            and close < open_p
            and body >= 0.35 * total_range
            and last_rvol >= 1.20
            and last_adx >= 20
        )
        is_ema_reject = (
            not is_overextended
            and ema_spread >= 0.35 * atr_val
            and range_pos >= 0.30
            and (has_real_body or prev_bear)
            and prev["high"] >= last["ema20"] * 0.9982
            and close <= last["ema20"]
            and last_adx >= 20
            and last_rvol >= 1.10
            and (check_rejection(last, "sell") or (close < open_p and body >= 0.42 * total_range))
        )

        if is_breakdown:
            rvol_str = f", RVol {last_rvol:.1f}x" if last_rvol > 1.0 else ""
            return StrategySignal(
                "Crypto Momentum Surge", "SELL", 86,
                f"High-volume breakdown ({_fmt_num(close)} < {_fmt_num(prior_low)}), RSI {last_rsi:.0f}, ADX {last_adx:.0f}{rvol_str}",
            )
        if is_ema_reject:
            return StrategySignal(
                "Crypto Momentum Surge", "SELL", 72,
                f"EMA 20 dynamic resistance rejection, RSI {last_rsi:.0f}, RVol {last_rvol:.1f}x trend continuation",
            )

    return StrategySignal("Crypto Momentum Surge", "HOLD", 0, "")


def _trend_pullback_reclaim(data: pd.DataFrame, symbol: str) -> StrategySignal:
    """Find a 15-minute pullback/reclaim setup aligned with a completed 1-hour trend."""
    name = "1H Trend Pullback Reclaim"
    if symbol not in CRYPTO_SYMBOLS or "time" not in data.columns or len(data) < 80:
        return StrategySignal(name, "HOLD", 0, "")

    # The live feed includes the currently forming 15-minute candle. Exclude it
    # so both the trigger candle and higher-timeframe trend use closed bars.
    backtest_mode = os.getenv("BACKTEST_MODE", "").strip().lower() in ("1", "true", "yes")
    trigger_data = data if backtest_mode else data.iloc[:-1]
    if len(trigger_data) < 60:
        return StrategySignal(name, "HOLD", 0, "")

    timestamps = pd.to_datetime(trigger_data["time"], utc=True, errors="coerce")
    source = trigger_data.assign(_time=timestamps).dropna(subset=["_time"])
    if len(source) < 60:
        return StrategySignal(name, "HOLD", 0, "")

    source = source.sort_values("_time").set_index("_time")
    aggregation = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
    }
    if "volume" in source.columns:
        aggregation["volume"] = "sum"
    hourly = source.resample("1h", label="left", closed="left").agg(aggregation)
    # Require all four 15-minute bars. This avoids treating a partial hour or
    # an hour with missing candles as a completed higher-timeframe bar.
    hourly_counts = source["close"].resample("1h", label="left", closed="left").count()
    hourly = hourly.loc[hourly_counts >= 4].dropna(subset=["open", "high", "low", "close"])
    if len(hourly) < 55:
        return StrategySignal(name, "HOLD", 0, "")

    latest_hour_end = hourly.index[-1] + pd.Timedelta(hours=1)
    latest_input_end = source.index[-1] + pd.Timedelta(minutes=15)
    if latest_input_end - latest_hour_end > pd.Timedelta(hours=2):
        return StrategySignal(name, "HOLD", 0, "")

    hourly = compute_indicators(hourly)
    h_last = hourly.iloc[-1]
    h_prev = hourly.iloc[-2]
    h_close = float(h_last["close"])
    h_ema20 = float(h_last["ema20"])
    h_ema50 = float(h_last["ema50"])
    h_prev_ema20 = float(h_prev["ema20"])
    h_adx = float(h_last["adx"]) if pd.notna(h_last["adx"]) else 0.0
    uptrend = h_close > h_ema20 > h_ema50 and h_ema20 > h_prev_ema20 and h_adx >= 18.0
    downtrend = h_close < h_ema20 < h_ema50 and h_ema20 < h_prev_ema20 and h_adx >= 18.0
    if not uptrend and not downtrend:
        return StrategySignal(name, "HOLD", 0, "")

    last = trigger_data.iloc[-1]
    prev = trigger_data.iloc[-2]
    prior = trigger_data.iloc[-3]
    close = float(last["close"])
    open_p = float(last["open"])
    ema20 = float(last["ema20"])
    vwap = float(last["vwap20"]) if pd.notna(last["vwap20"]) else ema20
    prev_ema20 = float(prev["ema20"])
    prev_vwap = float(prev["vwap20"]) if pd.notna(prev["vwap20"]) else prev_ema20
    atr_val = float(last["atr"]) if pd.notna(last["atr"]) and float(last["atr"]) > 0 else 0.0
    prev_atr = float(prev["atr"]) if pd.notna(prev["atr"]) and float(prev["atr"]) > 0 else atr_val
    rsi_v = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    rvol_v = float(last["rvol"]) if pd.notna(last["rvol"]) else 1.0
    adx_v = float(last["adx"]) if pd.notna(last["adx"]) else 0.0
    candle_range = float(last["high"] - last["low"])
    if atr_val <= 0 or prev_atr <= 0 or candle_range > 2.5 * atr_val or adx_v < 14.0:
        return StrategySignal(name, "HOLD", 0, "")

    # A pullback should visit the EMA20/VWAP area without extending far beyond
    # it, then the next closed candle must reclaim the area and break the
    # pullback candle's extreme with above-average volume.
    buy_zone = max(prev_ema20, prev_vwap)
    buy_floor = min(prev_ema20, prev_vwap) - 0.35 * prev_atr
    buy_pullback = (
        float(prev["low"]) <= buy_zone + 0.10 * prev_atr
        and float(prev["low"]) >= buy_floor
        and float(prev["close"]) < float(prior["close"])
    )
    sell_zone = min(prev_ema20, prev_vwap)
    sell_ceiling = max(prev_ema20, prev_vwap) + 0.35 * prev_atr
    sell_pullback = (
        float(prev["high"]) >= sell_zone - 0.10 * prev_atr
        and float(prev["high"]) <= sell_ceiling
        and float(prev["close"]) > float(prior["close"])
    )

    if (
        uptrend
        and buy_pullback
        and close > max(ema20, vwap)
        and close > float(prev["high"])
        and close > open_p
        and float(last["ema20"]) > float(last["ema50"])
        and 50.0 <= rsi_v <= 67.0
        and rvol_v >= 1.10
        and abs(close - ema20) <= 1.0 * atr_val
    ):
        return StrategySignal(
            name,
            "BUY",
            78,
            f"Closed 1H uptrend; 15m EMA20/VWAP pullback reclaimed above {_fmt_num(max(ema20, vwap))} with {rvol_v:.1f}x volume",
        )

    if (
        downtrend
        and sell_pullback
        and close < min(ema20, vwap)
        and close < float(prev["low"])
        and close < open_p
        and float(last["ema20"]) < float(last["ema50"])
        and 33.0 <= rsi_v <= 50.0
        and rvol_v >= 1.10
        and abs(close - ema20) <= 1.0 * atr_val
    ):
        return StrategySignal(
            name,
            "SELL",
            78,
            f"Closed 1H downtrend; 15m EMA20/VWAP pullback rejected below {_fmt_num(min(ema20, vwap))} with {rvol_v:.1f}x volume",
        )

    return StrategySignal(name, "HOLD", 0, "")


def _news_catalyst_momentum(data: pd.DataFrame, symbol: str, bias: str = "neutral") -> StrategySignal:
    try:
        from bot.news_engine import get_asset_catalyst
        cat_info = get_asset_catalyst(symbol)
    except Exception:
        cat_info = None

    if not cat_info:
        return StrategySignal("News Catalyst Momentum", "HOLD", 0, "")

    sentiment_label, score, headline = cat_info
    last = data.iloc[-1]
    close = float(last["close"])
    ema20 = float(last["ema20"])
    rsi_v = float(last["rsi"]) if pd.notna(last["rsi"]) else 50
    adx_v = float(last["adx"]) if pd.notna(last["adx"]) else 20

    open_p = float(last["open"])
    macd_h = float(last["macd_hist"]) if "macd_hist" in last and pd.notna(last["macd_hist"]) else 0.0
    if sentiment_label == "Bullish" and bias != "bearish" and close >= ema20 and close > open_p and macd_h >= 0 and 48 <= rsi_v <= 68 and adx_v >= 18:
        conf = min(92, 82 + abs(score) // 12)
        return StrategySignal(
            "News Catalyst Momentum", "BUY", conf,
            f"Bullish news catalyst: '{headline[:60]}...' confirmed by EMA20 breakout (RSI {rsi_v:.0f}, ADX {adx_v:.0f})",
        )

    if sentiment_label == "Bearish" and bias != "bullish" and close <= ema20 and close < open_p and macd_h <= 0 and 32 <= rsi_v <= 52 and adx_v >= 18:
        conf = min(92, 82 + abs(score) // 12)
        return StrategySignal(
            "News Catalyst Momentum", "SELL", conf,
            f"Bearish news catalyst: '{headline[:60]}...' confirmed by EMA20 breakdown (RSI {rsi_v:.0f}, ADX {adx_v:.0f})",
        )

    return StrategySignal("News Catalyst Momentum", "HOLD", 0, "")


def _mean_reversion(data: pd.DataFrame, symbol: str = "", bias: str = "neutral") -> StrategySignal:
    last = data.iloc[-1]
    last_adx = float(last["adx"]) if pd.notna(last["adx"]) else 999
    # Crypto has higher baseline volatility; allow mean reversion up to ADX 28
    adx_ceiling = 28 if symbol in CRYPTO_SYMBOLS else 22
    if last_adx >= adx_ceiling:
        return StrategySignal("Mean Reversion", "HOLD", 0, "")

    allow_buy = not (last_adx >= 22 and bias == "bearish")
    allow_sell = not (last_adx >= 22 and bias == "bullish")
    if allow_buy and last["low"] <= last["lower_band"] and last["rsi"] <= 38 and last["close"] >= last["open"] and check_rejection(last, "buy"):
        return StrategySignal("Mean Reversion", "BUY", 80,
                              f"Lower BB touch ({_fmt_num(float(last['lower_band']))}), RSI {last['rsi']:.0f}, bullish rejection")
    if allow_sell and last["high"] >= last["upper_band"] and last["rsi"] >= 62 and last["close"] <= last["open"] and check_rejection(last, "sell"):
        return StrategySignal("Mean Reversion", "SELL", 80,
                              f"Upper BB touch ({_fmt_num(float(last['upper_band']))}), RSI {last['rsi']:.0f}, bearish rejection")
    return StrategySignal("Mean Reversion", "HOLD", 0, "")


def _smc_sweep(data: pd.DataFrame, bias: str = "neutral", symbol: str = "") -> StrategySignal:
    last = data.iloc[-1]
    prev = data.iloc[-2]
    close = float(last["close"])

    ref = data.iloc[-31:-1]
    support = float(ref["low"].min())
    resistance = float(ref["high"].max())

    last_rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.0
    has_vol_support = last_rvol >= 0.90

    if symbol in CRYPTO_SYMBOLS:
        last_adx = float(last["adx"]) if pd.notna(last["adx"]) else 0
        # Block counter-trend sweeps in clear trends (ADX >= 25)
        if last_adx >= 25:
            if bias == "bearish":
                allow_buy, allow_sell = False, True
            elif bias == "bullish":
                allow_buy, allow_sell = True, False
            else:
                allow_buy = allow_sell = True
        else:
            allow_buy = allow_sell = True
    else:
        allow_buy = allow_sell = True

    macd_turning_up = last["macd_hist"] >= prev["macd_hist"]
    macd_turning_down = last["macd_hist"] <= prev["macd_hist"]

    if allow_buy and has_vol_support and last["low"] < support and close > support and check_rejection(last, "buy") and macd_turning_up:
        return StrategySignal(
            "SMC Sweep", "BUY", 84,
            f"Price swept below support ({_fmt_num(support)}) and closed back above with rejection & volume confirmation",
        )
    if allow_sell and has_vol_support and last["high"] > resistance and close < resistance and check_rejection(last, "sell") and macd_turning_down:
        return StrategySignal(
            "SMC Sweep", "SELL", 84,
            f"Price swept above resistance ({_fmt_num(resistance)}) and closed back below with rejection & volume confirmation",
        )
    return StrategySignal("SMC Sweep", "HOLD", 0, "")


def _vwap_orderflow_surge(data: pd.DataFrame, symbol: str = "", bias: str = "neutral") -> StrategySignal:
    """
    Institutional Session VWAP + Binance Taker Order-Flow Delta Strategy.
    Detects when price reclaims or rejects rolling 20-period VWAP backed by aggressive
    Binance Taker Buy/Sell volume dominance (>= 55% buys for BUY, <= 45% buys for SELL).
    """
    if symbol not in CRYPTO_SYMBOLS or len(data) < 25:
        return StrategySignal("VWAP Order-Flow Surge", "HOLD", 0, "")

    last = data.iloc[-1]
    prev = data.iloc[-2]
    close = float(last["close"])
    open_p = float(last["open"])
    vwap = float(last["vwap20"]) if "vwap20" in last and pd.notna(last["vwap20"]) else float(last["ema20"])
    ema20 = float(last["ema20"])
    rsi_v = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    adx_v = float(last["adx"]) if pd.notna(last["adx"]) else 0.0
    rvol_v = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.0
    tb_ratio = float(last["taker_buy_ratio"]) if "taker_buy_ratio" in last and pd.notna(last["taker_buy_ratio"]) else 0.50
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and last["atr"] > 0 else max(abs(close - open_p), 1e-8)

    if adx_v < 20 or abs(close - ema20) > 2.2 * atr_val:
        return StrategySignal("VWAP Order-Flow Surge", "HOLD", 0, "")

    ref = data.iloc[-21:-1]
    prior_high = float(ref["high"].max())
    prior_low = float(ref["low"].min())
    span = prior_high - prior_low
    range_pos = ((close - prior_low) / span) if span > 0 else 0.50

    body = abs(close - open_p)
    has_real_body = body >= 0.22 * atr_val
    prev_bull = float(prev["close"]) > float(prev["open"])
    prev_bear = float(prev["close"]) < float(prev["open"])

    # Bullish VWAP Reclaim / Expansion with Taker Buy Dominance
    if (
        bias == "bullish"
        and close > vwap
        and close > ema20
        and close > open_p
        and (has_real_body or prev_bull)
        and (range_pos <= 0.76 or close > prior_high)
        and 48 <= rsi_v <= 66
        and last["macd_hist"] > 0
        and tb_ratio >= 0.55
        and rvol_v >= 1.10
    ):
        return StrategySignal(
            "VWAP Order-Flow Surge",
            "BUY",
            85,
            f"Institutional VWAP reclaim ({_fmt_num(vwap)}) backed by {tb_ratio * 100:.0f}% Taker Buy flow, RVol {rvol_v:.1f}x",
        )

    # Bearish VWAP Rejection / Breakdown with Taker Sell Dominance
    if (
        bias == "bearish"
        and close < vwap
        and close < ema20
        and close < open_p
        and (has_real_body or prev_bear)
        and (range_pos >= 0.24 or close < prior_low)
        and 34 <= rsi_v <= 52
        and last["macd_hist"] < 0
        and tb_ratio <= 0.45
        and rvol_v >= 1.10
    ):
        sell_pct = (1.0 - tb_ratio) * 100.0
        return StrategySignal(
            "VWAP Order-Flow Surge",
            "SELL",
            85,
            f"Institutional VWAP breakdown ({_fmt_num(vwap)}) backed by {sell_pct:.0f}% Taker Sell flow, RVol {rvol_v:.1f}x",
        )

    return StrategySignal("VWAP Order-Flow Surge", "HOLD", 0, "")


def _volatility_squeeze_breakout(data: pd.DataFrame, symbol: str = "", bias: str = "neutral") -> StrategySignal:
    """
    Bollinger Band Volatility Compression Squeeze -> Expansion Breakout Strategy.
    Catches the beginning of explosive trend expansions right as price breaks out of a tight range.
    """
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal("Volatility Squeeze Breakout", "HOLD", 0, "")

    last = data.iloc[-1]
    prev = data.iloc[-2]
    close = float(last["close"])
    open_p = float(last["open"])
    body = abs(close - open_p)
    total_range = float(last["high"] - last["low"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and last["atr"] > 0 else max(total_range, 1e-8)

    adx_v = float(last["adx"]) if "adx" in last and pd.notna(last["adx"]) else 0.0
    if total_range == 0 or total_range > 2.6 * atr_val or body < 0.45 * total_range or adx_v < 20:
        return StrategySignal("Volatility Squeeze Breakout", "HOLD", 0, "")

    bb_series = data["bb_width"].iloc[-50:-1]
    recent_min_bb = float(data["bb_width"].iloc[-7:-1].min())
    squeeze_threshold = float(bb_series.quantile(0.20))
    if recent_min_bb > squeeze_threshold:
        return StrategySignal("Volatility Squeeze Breakout", "HOLD", 0, "")

    box_ref = data.iloc[-13:-1]
    box_high = float(box_ref["high"].max())
    box_low = float(box_ref["low"].min())
    rsi_v = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    rvol_v = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.0
    has_ema200 = "ema200" in last and pd.notna(last["ema200"])
    sqz_bull = float(last["ema20"]) > float(last["ema50"]) and (close >= float(last["ema200"]) if has_ema200 else True)
    sqz_bear = float(last["ema20"]) < float(last["ema50"]) and (close <= float(last["ema200"]) if has_ema200 else True)
    sqz_conf = 72 if rvol_v >= 1.70 else 70

    if (
        sqz_bull
        and bias != "bearish"
        and close > box_high
        and close > float(last["ema20"])
        and close > open_p
        and 50 <= rsi_v <= 66
        and last["macd_hist"] > prev["macd_hist"]
        and last["macd_hist"] > 0
        and rvol_v >= 1.45
    ):
        return StrategySignal(
            "Volatility Squeeze Breakout",
            "BUY",
            sqz_conf,
            f"Volatility squeeze expansion breakout above {_fmt_num(box_high)} (RVol {rvol_v:.1f}x, RSI {rsi_v:.0f})",
        )

    if (
        sqz_bear
        and bias != "bullish"
        and close < box_low
        and close < float(last["ema20"])
        and close < open_p
        and 34 <= rsi_v <= 50
        and last["macd_hist"] < prev["macd_hist"]
        and last["macd_hist"] < 0
        and rvol_v >= 1.45
    ):
        return StrategySignal(
            "Volatility Squeeze Breakout",
            "SELL",
            sqz_conf,
            f"Volatility squeeze expansion breakdown below {_fmt_num(box_low)} (RVol {rvol_v:.1f}x, RSI {rsi_v:.0f})",
        )

    return StrategySignal("Volatility Squeeze Breakout", "HOLD", 0, "")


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
                 catalyst: str | None = None) -> SignalReport:
    sl_mult, _ = _sl_tp_mult(symbol)
    is_crypto = symbol in CRYPTO_SYMBOLS or symbol in CRYPTO_MEME or symbol in CRYPTO_MID_CAP or symbol in CRYPTO_LARGE_CAP

    # Calibrate 4H swing stop bounds so normal candle noise does not trigger premature stop-outs
    # and fee drag stays small (recommended 10x-15x leverage).
    if symbol in CRYPTO_MEME:
        max_risk_pct = 0.045
    elif symbol in CRYPTO_LARGE_CAP:
        max_risk_pct = 0.035
    elif is_crypto:
        max_risk_pct = 0.040
    else:
        max_risk_pct = 0.020
    max_risk_dist = close * max_risk_pct

    if is_crypto:
        min_risk_pct = 0.012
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
    )


def _quality_gate(
    strategies: list[StrategySignal],
    bias: str,
    data: pd.DataFrame,
    symbol: str,
    min_confidence: int = 65,
) -> SignalReport:
    last = data.iloc[-1]
    close = float(last["close"])
    atr_val = float(last["atr"]) if pd.notna(last["atr"]) else 0.0010
    trend = "Bullish" if bias == "bullish" else ("Bearish" if bias == "bearish" else "Ranging")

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
        for s in same:
            if s.name == "News Catalyst Momentum":
                catalyst = s.reason.split("confirmed by")[0].strip()

        # Two different strategies agreeing (Confluence)
        unique_strategies = {s.name for s in same}
        if len(unique_strategies) >= 2:
            base_conf = max(s.confidence for s in same)
            confluence_bonus = min(4 * (len(unique_strategies) - 1), 8)
            compounded_conf = min(98, base_conf + confluence_bonus)
            if compounded_conf >= gate_threshold:
                reason = " | ".join(s.reason for s in same)
                return _make_report(symbol, direction, compounded_conf, trend, close, atr_val, reason, data=data, catalyst=catalyst)

        # Quality Gate threshold
        if cand.confidence >= gate_threshold:
            return _make_report(symbol, direction, cand.confidence, trend, close, atr_val, cand.reason, data=data, catalyst=catalyst)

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
        return _make_report(symbol, fb_action, fb_conf, trend, close, atr_val, fb_reason, data=data)

    raw_wait_conf = min(max(long_s, short_s), fb_conf) if fb_action != "WAIT" else max(long_s, short_s)
    fallback_conf = min(raw_wait_conf, max(0, gate_threshold - 1), 59)
    wait_reason = f"Below confidence threshold ({fb_conf}% < {gate_threshold}%): {fb_reason}" if fb_action != "WAIT" else fb_reason
    return _make_report(symbol, "WAIT", fallback_conf, trend, close, atr_val, wait_reason, data=data)


_BTC_LEADER_LOCK = threading.Lock()
_BTC_LEADER_CACHE: dict[str, object] = {"ts": 0.0, "data": None}
_BTC_MACRO_OVERRIDE: dict | None = None


def _trim_unclosed_4h_candle(df: pd.DataFrame) -> pd.DataFrame:
    """Drop trailing unclosed 4H bar when running on live exchange feeds."""
    if df is None or len(df) < 85 or "time" not in df.columns:
        return df
    try:
        t0 = pd.to_datetime(df["time"].iloc[-2], utc=True, errors="coerce")
        t1 = pd.to_datetime(df["time"].iloc[-1], utc=True, errors="coerce")
        if pd.isna(t0) or pd.isna(t1) or (t1 - t0) < pd.Timedelta(hours=3, minutes=30):
            return df
        age = pd.Timestamp.now(tz="UTC") - t1
        if pd.Timedelta(0) <= age < pd.Timedelta(hours=3, minutes=55):
            return df.iloc[:-1].reset_index(drop=True)
    except Exception:
        pass
    return df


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
    now = time.time()
    with _BTC_LEADER_LOCK:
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
            with _BTC_LEADER_LOCK:
                _BTC_LEADER_CACHE["ts"] = now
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


def _crypto_trend_pullback_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None) -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal("4H Trend Pullback", "HOLD", 0, "")
    last = data.iloc[-1]
    close = float(last["close"])
    open_p = float(last["open"])
    ema20 = float(last["ema20"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0

    if ema50 > ema200 and _btc_direction_ok(btc_state, "BUY", last):
        if 38.0 <= curr_rsi <= 50.0 and close > open_p and close > ema20:
            return StrategySignal(
                "4H Trend Pullback", "BUY", 86,
                f"4H Trend Pullback BUY (Dip Reclaim > EMA20, RSI {curr_rsi:.0f}, Macro Bullish)",
            )
    elif ema50 < ema200 and _btc_direction_ok(btc_state, "SELL", last):
        if 50.0 <= curr_rsi <= 62.0 and close < open_p and close < ema20:
            return StrategySignal(
                "4H Trend Pullback", "SELL", 86,
                f"4H Trend Pullback SELL (Bounce Reject < EMA20, RSI {curr_rsi:.0f}, Macro Bearish)",
            )
    return StrategySignal("4H Trend Pullback", "HOLD", 0, "")


def _crypto_bull_breakout_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None) -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal("4H Bull Breakout", "HOLD", 0, "")
    last = data.iloc[-1]
    hi30 = last.get("hi30")
    if hi30 is None or pd.isna(hi30):
        return StrategySignal("4H Bull Breakout", "HOLD", 0, "")
    close = float(last["close"])
    ema20 = float(last["ema20"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.0

    if (
        ema50 > ema200
        and ema20 > ema50
        and _btc_direction_ok(btc_state, "BUY", last, require_strong_bull=True)
        and close > float(hi30)
        and curr_rsi < 68.0
        and rvol >= 1.15
    ):
        return StrategySignal(
            "4H Bull Breakout", "BUY", 84,
            f"4H Bull Breakout BUY (30-Bar High Break, RVol {rvol:.1f}x, RSI {curr_rsi:.0f})",
        )
    return StrategySignal("4H Bull Breakout", "HOLD", 0, "")


def _crypto_bear_breakdown_4h(data: pd.DataFrame, symbol: str, btc_state: dict | None = None) -> StrategySignal:
    if symbol not in CRYPTO_SYMBOLS or len(data) < 50:
        return StrategySignal("4H Bear Breakdown", "HOLD", 0, "")
    last = data.iloc[-1]
    lo20 = last.get("lo20")
    if lo20 is None or pd.isna(lo20):
        return StrategySignal("4H Bear Breakdown", "HOLD", 0, "")
    close = float(last["close"])
    ema50 = float(last["ema50"])
    ema200 = float(last["ema200"])
    curr_rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    rvol = float(last["rvol"]) if "rvol" in last and pd.notna(last["rvol"]) else 1.0

    if (
        ema50 < ema200
        and _btc_direction_ok(btc_state, "SELL", last)
        and close < float(lo20)
        and rvol >= 1.15
        and curr_rsi > 32.0
    ):
        return StrategySignal(
            "4H Bear Breakdown", "SELL", 85,
            f"4H Bear Breakdown SELL (20-Bar Support Break, RVol {rvol:.1f}x, RSI {curr_rsi:.0f})",
        )
    return StrategySignal("4H Bear Breakdown", "HOLD", 0, "")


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


def _analyze_crypto_setup(
    symbol: str,
    data: pd.DataFrame,
    bias: str,
    min_confidence: int = 65,
) -> SignalReport:
    """
    Dedicated Crypto & Memecoin Trading Pipeline enhanced with
    Binance Smart Money Confluence (Taker Volume Delta, Open Interest, Funding Rate, Top Trader Whales).
    """
    # Historical backtests must not mix today's live derivatives/news context
    # into old candles. Keep only features available from the candle window.
    backtest_mode = os.getenv("BACKTEST_MODE", "").strip().lower() in ("1", "true", "yes")

    # 1. Query Binance Smart Money Metrics only during live analysis. The
    # derivative endpoints return current values, which would leak future data
    # when this function is evaluated on historical windows.
    sm_metrics = None
    if not backtest_mode:
        try:
            from bot.binance_engine import analyze_binance_smart_money
            sm_metrics = analyze_binance_smart_money(symbol, data)
        except Exception as sm_err:
            print(f"[SignalEngine] Binance smart money error for {symbol}: {sm_err}")

    btc_state = _get_btc_macro_state(symbol, data)
    strategies = [
        _crypto_trend_pullback_4h(data, symbol, btc_state),
        _crypto_bull_breakout_4h(data, symbol, btc_state),
        _crypto_bear_breakdown_4h(data, symbol, btc_state),
    ]

    report = _quality_gate(strategies, bias, data, symbol, min_confidence)

    # 2. RSI Exhaustion Guard: Prevent "Selling the Bottom" & "Buying the Top"
    # When RSI <= 32 (oversold), fresh shorts are blocked to protect against selling the local bottom / relief bounce.
    # When RSI >= 68 (overbought), fresh longs are blocked to protect against buying into extended resistance.
    if report.action in ("BUY", "SELL"):
        last_row = data.iloc[-1]
        curr_rsi = float(last_row["rsi"]) if "rsi" in last_row and pd.notna(last_row["rsi"]) else 50.0

        if report.action == "SELL" and curr_rsi <= 32.0:
            return SignalReport(
                symbol=report.symbol,
                action="WAIT",
                confidence=40,
                trend=report.trend,
                entry=None,
                stop_loss=None,
                take_profit=None,
                reason=f"⛔ RSI Oversold Climax ({curr_rsi:.0f} ≤ 32) — Short blocked to protect against selling local bottom / relief bounce",
                smart_money=sm_metrics.summary_text if sm_metrics else None,
            )

        if report.action == "BUY" and curr_rsi >= 68.0:
            return SignalReport(
                symbol=report.symbol,
                action="WAIT",
                confidence=40,
                trend=report.trend,
                entry=None,
                stop_loss=None,
                take_profit=None,
                reason=f"⛔ RSI Overbought Climax ({curr_rsi:.0f} ≥ 68) — Long blocked to protect against buying extended top",
                smart_money=sm_metrics.summary_text if sm_metrics else None,
            )

        btc_vetoed, btc_reason = _check_btc_leader_veto(symbol, report.action)
        if btc_vetoed:
            return SignalReport(
                symbol=report.symbol,
                action="WAIT",
                confidence=42,
                trend=report.trend,
                entry=None,
                stop_loss=None,
                take_profit=None,
                reason=f"⛔ {btc_reason}",
                smart_money=sm_metrics.summary_text if sm_metrics else None,
            )

        if not backtest_mode:
            try:
                from bot.news_engine import should_pause_for_news_whipsaw
                news_paused, news_pause_reason = should_pause_for_news_whipsaw(symbol)
                if news_paused:
                    return SignalReport(
                        symbol=report.symbol,
                        action="WAIT",
                        confidence=42,
                        trend=report.trend,
                        entry=None,
                        stop_loss=None,
                        take_profit=None,
                        reason=f"⛔ {news_pause_reason}",
                        smart_money=sm_metrics.summary_text if sm_metrics else None,
                    )
            except Exception:
                pass

    # 3. Active Smart Money VETO: Protect capital if whales or funding directly contradict the signal
    if sm_metrics and report.action in ("BUY", "SELL"):
        is_vetoed, veto_reason = sm_metrics.is_vetoed(report.action)
        if is_vetoed:
            return SignalReport(
                symbol=report.symbol,
                action="WAIT",
                confidence=45,
                trend=report.trend,
                entry=None,
                stop_loss=None,
                take_profit=None,
                reason=f"⛔ {veto_reason} (Signal vetoed to protect capital)",
                smart_money=sm_metrics.summary_text,
            order_type=report.order_type,
            market_price=report.market_price,
            )

    # 3. Layer Smart Money Confluence onto report
    if sm_metrics and sm_metrics.summary_text:
        conf = report.confidence
        if report.action == "BUY" and sm_metrics.bias == "BULLISH":
            conf = min(98, conf + sm_metrics.confidence_modifier)
        elif report.action == "SELL" and sm_metrics.bias == "BEARISH":
            conf = min(98, conf + sm_metrics.confidence_modifier)

        return SignalReport(
            symbol=report.symbol,
            action=report.action,
            confidence=conf,
            trend=report.trend,
            entry=report.entry,
            stop_loss=report.stop_loss,
            take_profit=report.take_profit,
            reason=report.reason,
            tp1=report.tp1,
            tp2=report.tp2,
            tp3=report.tp3,
            catalyst=report.catalyst,
            smart_money=sm_metrics.summary_text,
            order_type=report.order_type,
            market_price=report.market_price,
        )

    return report


# ===========================================================================
# 🌐 PUBLIC ENTRY POINT (CRYPTO & MEMECOIN SIGNAL ROUTER)
# ===========================================================================

def analyze_setup(
    symbol: str,
    prices: pd.DataFrame,
    min_confidence: int = 60,
    session_key: str | None = None,
) -> SignalReport:
    if len(prices) < 80:
        return SignalReport(
            DISPLAY_NAMES.get(symbol, symbol),
            "WAIT", 0, "Unknown", None, None, None,
            "Not enough candle data",
        )

    prices = _trim_unclosed_4h_candle(prices)
    data = compute_indicators(prices)
    bias = htf_bias(data)

    return _analyze_crypto_setup(symbol, data, bias, min_confidence=min_confidence)


def compute_trade_levels(symbol: str, action: str, prices: pd.DataFrame) -> SignalReport:
    """
    Computes exact structural Entry, Stop Loss, and 1:2 TP1 for a requested BUY/SELL action,
    even if a re-scan moments later returned WAIT or a different direction.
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

    data = compute_indicators(prices) if "atr" not in prices.columns else prices
    last = data.iloc[-1]
    close = float(last["close"])
    atr_val = float(last["atr"]) if "atr" in last and pd.notna(last["atr"]) and float(last["atr"]) > 0 else close * 0.005
    return _make_report(symbol, clean_act, 75, "Directional", close, atr_val, "Direct execution", data=data)



