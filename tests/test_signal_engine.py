import pandas as pd
import numpy as np
from unittest.mock import patch
from bot.signal_engine import (
    SignalReport,
    StrategySignal,
    rsi,
    atr,
    adx,
    macd,
    check_rejection,
    compute_indicators,
    htf_bias,
    _fallback_scoring,
    _quality_gate,
    _analyze_crypto_setup,
    analyze_setup,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ohcv_close(close: list[float]) -> pd.DataFrame:
    """Build minimal OHLC + time DataFrame from a close series with noise."""
    n = len(close)
    np.random.seed(42)
    noise = np.random.uniform(-0.005, 0.005, n)
    opens = [close[0]] + close[:-1]
    highs = [max(o, c) + abs(n) * 2 for o, c, n in zip(opens, close, noise)]
    lows  = [min(o, c) - abs(n) * 2 for o, c, n in zip(opens, close, noise)]
    times = pd.date_range("2025-01-01 08:00:00", periods=n, freq="15min", tz="UTC")
    return pd.DataFrame({
        "time": times, "open": opens, "high": highs,
        "low": lows, "close": close,
    })


# ============================== INDICATORS ==============================


class TestRSI:
    def test_rsi_bounds(self):
        close = pd.Series(range(1, 101))
        vals = rsi(close).dropna()
        assert vals.iloc[-1] > 80

    def test_rsi_all_ones(self):
        close = pd.Series([1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1])
        vals = rsi(close).dropna()
        assert (vals == 50).all()


class TestATR:
    def test_atr_positive(self):
        prices = _ohcv_close([1, 2, 3, 4, 5, 6, 7, 8, 9, 10] * 3)
        vals = atr(prices).dropna()
        assert (vals > 0).all()


class TestADX:
    def test_adx_trending(self):
        prices = _ohcv_close([100.0 + i * 0.5 for i in range(200)])
        vals = adx(prices).dropna()
        assert vals.iloc[-1] > 20
        assert vals.between(0, 100).all()

    def test_adx_flat_is_low(self):
        prices = _ohcv_close([100.0] * 200)
        vals = adx(prices).dropna()
        assert vals.iloc[-1] < 10

    def test_adx_trend_beats_chop(self):
        trend = adx(_ohcv_close([100.0 + i * 0.5 for i in range(200)])).iloc[-1]
        closes = [100.0 + (1.0 if i % 2 else -1.0) for i in range(200)]
        chop_df = pd.DataFrame({
            "open": closes, "close": closes,
            "high": [c + 0.1 for c in closes], "low": [c - 0.1 for c in closes],
        })
        chop = adx(chop_df).iloc[-1]
        assert trend > chop


class TestMACD:
    def test_macd_shapes(self):
        close = pd.Series(range(1, 101), dtype=float)
        line, sig, hist = macd(close)
        assert len(line) == len(close)
        assert len(sig) == len(close)
        assert len(hist) == len(close)

    def test_macd_uptrend(self):
        close = pd.Series(range(1, 101), dtype=float)
        line, sig, hist = macd(close)
        assert line.iloc[-1] > 0
        assert hist.iloc[-1] > 0


# ============================== CANDLE PATTERNS ==============================


class TestCheckRejection:
    def test_strong_bullish_rejection(self):
        row = pd.Series({
            "open": 1.05, "close": 1.10,
            "high": 1.12, "low": 0.90,
        })
        assert check_rejection(row, "buy") is True

    def test_strong_bearish_rejection(self):
        row = pd.Series({
            "open": 1.10, "close": 1.05,
            "high": 1.25, "low": 1.03,
        })
        assert check_rejection(row, "sell") is True

    def test_no_rejection_small_wick(self):
        row = pd.Series({
            "open": 1.00, "close": 1.08,
            "high": 1.09, "low": 0.99,
        })
        assert check_rejection(row, "buy") is False
        assert check_rejection(row, "sell") is False

    def test_marubozu_no_rejection(self):
        row = pd.Series({
            "open": 1.00, "close": 1.10,
            "high": 1.10, "low": 1.00,
        })
        assert check_rejection(row, "buy") is False


# ============================== HTF BIAS ==============================


class TestHtfBias:
    def test_bullish_bias(self):
        close = pd.Series(range(1, 101), dtype=float)
        data = pd.DataFrame({"close": close})
        data["ema50"] = data["close"].ewm(span=50, adjust=False).mean()
        assert htf_bias(data) == "bullish"

    def test_bearish_bias(self):
        close = pd.Series(range(100, 0, -1), dtype=float)
        data = pd.DataFrame({"close": close})
        data["ema50"] = data["close"].ewm(span=50, adjust=False).mean()
        assert htf_bias(data) == "bearish"


# ============================== SIGNAL REPORT ==============================


class TestSignalReport:
    def test_wait_message(self):
        r = SignalReport("EURUSD", "WAIT", 50, "Ranging", None, None, None, "Choppy")
        msg = r.to_message()
        assert "EURUSD" in msg
        assert "WAIT" in msg
        assert "Setup score" in msg and "50/100" in msg

    def test_buy_message(self):
        r = SignalReport("EURUSD", "BUY", 88, "Bullish", 1.0850, 1.0800, 1.0950, "ICT Sweep")
        msg = r.to_message()
        assert "EURUSD" in msg
        assert "BUY SETUP" in msg
        assert "Setup score" in msg and "88/100" in msg
        assert "gross, before fees" in msg
        assert "1.08500" in msg
        assert "1.08000" in msg


# ============================== STRATEGIES ==============================



# ============================== FALLBACK SCORING ==============================


class TestFallbackScoring:
    def test_returns_tuple(self):
        data = compute_indicators(_ohcv_close([1.0] * 100))
        result = _fallback_scoring(data)
        assert len(result) == 5
        assert result[0] in ("BUY", "SELL", "WAIT")


# ============================== QUALITY GATE ==============================


class TestQualityGate:
    def test_no_active_strategies_falls_back(self):
        data = compute_indicators(_ohcv_close([1.0] * 100))
        strategies = [
            StrategySignal("Sweep", "HOLD", 0, ""),
            StrategySignal("Breakout", "HOLD", 0, ""),
            StrategySignal("Pullback", "HOLD", 0, ""),
            StrategySignal("MR", "HOLD", 0, ""),
        ]
        report = _quality_gate(strategies, "neutral", data, "BTC_USD", 60)
        assert report.action in ("BUY", "SELL", "WAIT")

    def test_single_active_with_htf_alignment_qualifies(self):
        data = compute_indicators(_ohcv_close(list(range(1, 101))))
        strategies = [
            StrategySignal("SMC Sweep", "BUY", 88, "Sweep below support"),
            StrategySignal("Breakout", "HOLD", 0, ""),
            StrategySignal("Pullback", "HOLD", 0, ""),
            StrategySignal("MR", "HOLD", 0, ""),
        ]
        report = _quality_gate(strategies, "bullish", data, "BTC_USD", 60)
        assert report.action == "BUY"
        assert report.confidence == 88
        assert "Sweep below support" in report.reason

    def test_two_agreeing_strategies_qualify(self):
        data = compute_indicators(_ohcv_close([1.0] * 100))
        strategies = [
            StrategySignal("Strategy A", "BUY", 80, "Reason A"),
            StrategySignal("Strategy B", "BUY", 84, "Reason B"),
            StrategySignal("Strategy C", "HOLD", 0, ""),
            StrategySignal("Strategy D", "HOLD", 0, ""),
        ]
        report = _quality_gate(strategies, "neutral", data, "BTC_USD", 60)
        assert report.action == "BUY"
        # Compounded confidence: 84 + 4 = 88 (not diluted to 82)
        assert report.confidence == 88
        assert "Reason A | Reason B" in report.reason

    def test_highest_conviction_direction_wins(self):
        """Ensure SELL with 92% confidence wins over BUY with 78% confidence (no hardcoded BUY bias)."""
        data = compute_indicators(_ohcv_close([1.0] * 100))
        strategies = [
            StrategySignal("Weak Buy", "BUY", 78, "Weak bounce"),
            StrategySignal("Strong Sell", "SELL", 92, "Institutional breakdown"),
        ]
        report = _quality_gate(strategies, "neutral", data, "BTC_USD", 60)
        assert report.action == "SELL"
        assert report.confidence == 92
        assert "Institutional breakdown" in report.reason


# ============================== INTEGRATION ==============================


class TestAnalyzeSetup:
    def test_not_enough_candles(self):
        for n in (50, 150, 219):
            report = analyze_setup("BTC_USD", _ohcv_close([1.0] * n))
            assert report.action == "WAIT"
            assert "Not enough history" in report.reason

    def test_sufficient_candles_returns_report(self):
        prices = _ohcv_close([100.0] * 300)
        report = analyze_setup("BTC_USD", prices)
        assert isinstance(report, SignalReport)
        assert report.action in ("BUY", "SELL", "WAIT")
        assert 0 <= report.confidence <= 95

    def test_display_symbol_used(self):
        prices = _ohcv_close([100.0] * 300)
        assert analyze_setup("BTC_USD", prices).symbol == "BTCUSD"
        assert analyze_setup("SOL_USD", prices).symbol == "SOLUSD"
        assert analyze_setup("ETH_USD", prices).symbol == "ETHUSD"
        assert analyze_setup("DOGE_USD", prices).symbol == "DOGEUSD"
        assert analyze_setup("ANSEM_USD", prices).symbol == "ANSEM"
        assert analyze_setup("WIF_USD", prices).symbol == "WIFUSD"

    def test_min_confidence_zero_allows_fallback(self):
        n = 300
        np.random.seed(0)
        close = 1.0 + np.random.randn(n).cumsum() * 0.01
        prices = _ohcv_close(close.tolist())
        report_low = analyze_setup("BTC_USD", prices, min_confidence=0)
        report_high = analyze_setup("BTC_USD", prices, min_confidence=99)
        assert report_high.action == "WAIT"

    def test_crypto_sl_tp_multipliers(self):
        from bot.signal_engine import _sl_tp_mult
        # Large cap: tighter stops
        assert _sl_tp_mult("BTC_USD") == (2.0, 3.0)
        assert _sl_tp_mult("ETH_USD") == (2.0, 3.0)
        # Mid cap: standard
        assert _sl_tp_mult("SOL_USD") == (2.5, 3.5)
        assert _sl_tp_mult("LINK_USD") == (2.5, 3.5)
        # Memecoins: wider stops, bigger runners
        assert _sl_tp_mult("DOGE_USD") == (3.5, 5.0)
        assert _sl_tp_mult("FARTCOIN_USD") == (3.5, 5.0)
        assert _sl_tp_mult("HYPE_USD") == (2.5, 3.5)
        assert _sl_tp_mult("WIF_USD") == (3.5, 5.0)
        assert _sl_tp_mult("PEPE_USD") == (3.5, 5.0)
        assert _sl_tp_mult("TRUMP_USD") == (3.5, 5.0)


class TestSmartMoneyVeto:
    def test_buy_vetoed_when_whales_are_short(self):
        from bot.binance_engine import BinanceSmartMoneyMetrics
        metrics = BinanceSmartMoneyMetrics(
            symbol="BTC_USD",
            top_trader_long_pct=35.0,  # 65% short
            top_trader_ls_ratio=0.54,
        )
        is_vetoed, reason = metrics.is_vetoed("BUY")
        assert is_vetoed is True
        assert "Top trader accounts are heavily short" in reason

    def test_buy_vetoed_when_funding_overheated(self):
        from bot.binance_engine import BinanceSmartMoneyMetrics
        metrics = BinanceSmartMoneyMetrics(
            symbol="BTC_USD",
            funding_rate_pct=0.045,  # Overheated long flush risk
        )
        is_vetoed, reason = metrics.is_vetoed("BUY")
        assert is_vetoed is True
        assert "Funding rate overheated" in reason

    def test_sell_vetoed_when_whales_are_long(self):
        from bot.binance_engine import BinanceSmartMoneyMetrics
        metrics = BinanceSmartMoneyMetrics(
            symbol="ETH_USD",
            top_trader_long_pct=68.0,  # 68% long
            top_trader_ls_ratio=2.12,
        )
        is_vetoed, reason = metrics.is_vetoed("SELL")
        assert is_vetoed is True
        assert "Top trader accounts are heavily long" in reason

    def test_sell_vetoed_when_funding_negative_squeeze(self):
        from bot.binance_engine import BinanceSmartMoneyMetrics
        metrics = BinanceSmartMoneyMetrics(
            symbol="SOL_USD",
            funding_rate_pct=-0.035,  # Extreme short squeeze risk
        )
        is_vetoed, reason = metrics.is_vetoed("SELL")
        assert is_vetoed is True
        assert "short squeeze" in reason


class TestLeverageStopLossClamp:
    def test_crypto_sl_clamped_by_volatility_tier(self):
        from bot.signal_engine import _make_report
        prices = _ohcv_close([100.0] * 100)
        prices.loc[80, "low"] = 70.0
        data = compute_indicators(prices)
        # Large cap: max risk 3.5% => sl >= 96.5
        btc_rep = _make_report("BTC_USD", "BUY", 90, "Bullish", 100.0, 5.0, "Breakout", data=data)
        assert btc_rep.stop_loss is not None
        assert btc_rep.stop_loss >= 96.5
        # Mid cap: max risk 4.0% => sl >= 96.0
        sol_rep = _make_report("SOL_USD", "BUY", 90, "Bullish", 100.0, 5.0, "Breakout", data=data)
        assert sol_rep.stop_loss is not None
        assert sol_rep.stop_loss >= 96.0
        # Meme: max risk 4.5% => sl >= 95.5
        doge_rep = _make_report("DOGE_USD", "BUY", 90, "Bullish", 100.0, 5.0, "Breakout", data=data)
        assert doge_rep.stop_loss is not None
        assert doge_rep.stop_loss >= 95.5



class TestLimitOrderSignals:
    def test_crypto_buy_limit_pricing(self, monkeypatch):
        import bot.signal_engine as se
        monkeypatch.setattr(se, "USE_LIMIT_ORDERS", True)
        prices = _ohcv_close([50000.0] * 100)
        data = compute_indicators(prices)
        report = se._make_report("BTC_USD", "BUY", 90, "Bullish", 50000.0, 500.0, "Breakout", data=data)
        assert report.order_type == "LIMIT"
        assert report.entry is not None
        assert report.entry < 50000.0  # Discount pullback
        assert report.stop_loss is not None
        assert report.entry > report.stop_loss
        expected_tp1 = round(report.entry + (report.entry - report.stop_loss) * 2.0, 8)
        assert round(report.tp1, 4) == round(expected_tp1, 4)

    def test_crypto_sell_limit_pricing(self, monkeypatch):
        import bot.signal_engine as se
        monkeypatch.setattr(se, "USE_LIMIT_ORDERS", True)
        prices = _ohcv_close([50000.0] * 100)
        data = compute_indicators(prices)
        report = se._make_report("BTC_USD", "SELL", 90, "Bearish", 50000.0, 500.0, "Breakdown", data=data)
        assert report.order_type == "LIMIT"
        assert report.entry is not None
        assert report.entry > 50000.0  # Premium pullback
        assert report.stop_loss is not None
        assert report.entry < report.stop_loss
        expected_tp1 = round(report.entry - (report.stop_loss - report.entry) * 2.0, 8)
        assert round(report.tp1, 4) == round(expected_tp1, 4)

    def test_market_order_default_and_entry_zone(self):
        import bot.signal_engine as se
        prices = _ohcv_close([50000.0] * 100)
        data = compute_indicators(prices)
        report = se._make_report("BTC_USD", "BUY", 90, "Bullish", 50000.0, 500.0, "Breakout", data=data)
        assert report.order_type == "MARKET"
        assert report.entry == 50000.0
        msg = report.to_message()
        assert "Instant Market <b>BUY NOW</b>" in msg
        assert "📍 <b>Entry Zone:</b>" in msg

    def test_stop_loss_minimum_buffer(self):
        import bot.signal_engine as se
        prices = _ohcv_close([85000.0] * 100)
        data = compute_indicators(prices)
        # Low ATR on crypto still keeps at least 1.2% ($1,020 on BTC @ 85k) breathing room
        report = se._make_report("BTC_USD", "BUY", 90, "Bullish", 85000.0, 50.0, "Breakout", data=data)
        sl_dist = report.entry - report.stop_loss
        assert sl_dist >= 85000.0 * 0.012  # at least $1020

    def test_limit_order_toggle_reversibility(self, monkeypatch):
        import bot.signal_engine as se
        monkeypatch.setattr(se, "USE_LIMIT_ORDERS", False)
        prices = _ohcv_close([50000.0] * 100)
        data = compute_indicators(prices)
        report = se._make_report("BTC_USD", "BUY", 90, "Bullish", 50000.0, 500.0, "Breakout", data=data)
        assert report.order_type == "MARKET"
        assert report.entry == 50000.0

        monkeypatch.setattr(se, "USE_LIMIT_ORDERS", True)
        report_limit = se._make_report("BTC_USD", "BUY", 90, "Bullish", 50000.0, 500.0, "Breakout", data=data)
        assert report_limit.order_type == "LIMIT"
        assert report_limit.entry < 50000.0

    def test_limit_order_copy_paste_message_format(self):
        from bot.signal_engine import SignalReport
        r = SignalReport(
            symbol="BTCUSD",
            action="BUY",
            confidence=85,
            trend="Bullish",
            entry=49800.0,
            stop_loss=49000.0,
            take_profit=50600.0,
            reason="ICT Sweep + FVG",
            tp1=50600.0,
            tp2=51400.0,
            tp3=52600.0,
            order_type="LIMIT",
            market_price=50000.0,
        )
        msg = r.to_message()
        assert "VIP SIGNAL: BTCUSD" in msg
        assert "ORDER TYPE:</b> <b>BUY LIMIT" in msg
        assert "LIMIT ENTRY:</b> <code>49800.00" in msg
        assert "Current Price:</b> <code>50000.00" in msg
        assert "Cancel if TP1 reached before limit entry" in msg


class TestSignalQualityUpgrades:
    def test_fallback_scoring_blocks_opposite_color_candle(self):
        # Uptrending series where the final candle dumps hard red below open
        closes = [100.0 + i * 0.5 for i in range(99)] + [148.0]
        prices = _ohcv_close(closes)
        prices.loc[99, "open"] = 152.0  # Bearish red candle (close 148 < open 152)
        prices.loc[99, "high"] = 152.5
        prices.loc[99, "low"] = 147.5
        data = compute_indicators(prices)
        action, _, _, _, _ = _fallback_scoring(data)
        assert action != "BUY"


class TestRSIExhaustionGuard:
    def test_oversold_climax_blocks_sell(self):
        prices = _ohcv_close([100.0 - i * 0.5 for i in range(100)])
        data = compute_indicators(prices)
        assert data["rsi"].iloc[-1] <= 32.0

        with patch("bot.signal_engine._quality_gate") as mock_gate:
            mock_gate.return_value = SignalReport(
                symbol="BTCUSD", action="SELL", confidence=88, trend="Bearish",
                entry=50.0, stop_loss=51.0, take_profit=48.0, reason="Breakdown",
            )
            report = _analyze_crypto_setup("BTC_USD", data, "bearish", min_confidence=50)
            assert report.action == "WAIT"
            assert "RSI Oversold Climax" in report.reason

    def test_overbought_climax_blocks_buy(self):
        prices = _ohcv_close([100.0 + i * 0.8 for i in range(100)])
        data = compute_indicators(prices)
        assert data["rsi"].iloc[-1] >= 68.0

        with patch("bot.signal_engine._quality_gate") as mock_gate:
            mock_gate.return_value = SignalReport(
                symbol="BTCUSD", action="BUY", confidence=88, trend="Bullish",
                entry=180.0, stop_loss=178.0, take_profit=184.0, reason="Breakout",
            )
            report = _analyze_crypto_setup("BTC_USD", data, "bullish", min_confidence=50)
            assert report.action == "WAIT"
            assert "RSI Overbought Climax" in report.reason

    def test_smart_money_preserves_order_type_and_market_price(self):
        from bot.binance_engine import BinanceSmartMoneyMetrics
        prices = _ohcv_close([100.0] * 100)
        data = compute_indicators(prices)
        data["adx"] = 25.0  # trending: pass ADX>=20 gate

        mock_sm = BinanceSmartMoneyMetrics(
            symbol="BTC_USD",
            taker_buy_pct=60.0,
            taker_sell_pct=40.0,
            bias="BULLISH",
            confidence_modifier=5,
            summary_text="• Taker Volume Delta: 60% Buys",
        )
        with patch("bot.signal_engine._quality_gate") as mock_gate, \
             patch("bot.binance_engine.analyze_binance_smart_money", return_value=mock_sm):
            mock_gate.return_value = SignalReport(
                symbol="BTCUSD", action="BUY", confidence=85, trend="Bullish",
                entry=99.5, stop_loss=98.0, take_profit=101.0, reason="Breakout",
                order_type="LIMIT", market_price=100.0,
            )
            report = _analyze_crypto_setup("BTC_USD", data, "bullish", min_confidence=50)
            assert report.action == "BUY"
            assert report.order_type == "LIMIT"
            assert report.market_price == 100.0

    def test_fallback_capped_below_autopilot_threshold(self):
        # Even a clean steady uptrend without a primary pattern stays below 75% AutoPilot bar
        data = compute_indicators(_ohcv_close([100.0 + i * 0.5 for i in range(100)]))
        strategies = [StrategySignal("None", "HOLD", 0, "")]
        report = _quality_gate(strategies, "bullish", data, "BTC_USD", min_confidence=75)
        assert report.action == "WAIT"
        assert report.confidence < 75


class TestCrypto4HEngine:
    def test_4h_trend_pullback_buy_and_1_to_2_rr(self):
        import bot.signal_engine as se
        # Steady bull uptrend followed by healthy RSI dip (38-50) and green reclaim above EMA20
        closes = [100.0 + i * 0.6 for i in range(210)]
        for k in range(8):
            closes.append(closes[-1] - 1.6)
        closes.append(closes[-1] + 2.2)
        prices = _ohcv_close(closes)
        prices["open"] = prices["close"].shift(1).fillna(closes[0])
        prices.iloc[-1, prices.columns.get_loc("open")] = closes[-1] - 2.0
        data = compute_indicators(prices)
        last = data.iloc[-1]
        assert last["ema50"] > last["ema200"]
        assert 38.0 <= last["rsi"] <= 55.0
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        sig = se._crypto_trend_pullback_4h(data, "ETH_USD", btc_ok)
        if 38.0 <= last["rsi"] <= 50.0 and last["close"] > last["ema20"]:
            assert sig.action == "BUY"
            assert 78 <= sig.confidence <= 95
        rep = se._make_report("ETH_USD", "BUY", 86, "Bullish", float(last["close"]), float(last["atr"]), "Test", data=data)
        risk = rep.entry - rep.stop_loss
        assert round(rep.tp1 - rep.entry, 4) == round(risk * 2.0, 4)

    def test_4h_bear_breakdown_respects_btc_and_rvol(self):
        import bot.signal_engine as se
        closes = [200.0 - i * 0.4 for i in range(220)] + [105.0]
        prices = _ohcv_close(closes)
        prices["volume"] = [1000.0] * 220 + [2000.0]
        data = compute_indicators(prices)
        btc_bear = {"close": 60000.0, "ema50": 65000.0, "ema200": 70000.0}
        btc_bull = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        # Counter-BTC bear breakdown must stay HOLD
        assert se._crypto_bear_breakdown_4h(data, "SOL_USD", btc_bull).action == "HOLD"
        # Respects RSI > 32 exhaustion guard
        sig_bear = se._crypto_bear_breakdown_4h(data, "SOL_USD", btc_bear)
        assert sig_bear.action in ("SELL", "HOLD")

    def test_trim_unclosed_4h_candle_drops_live_forming_bar(self):
        import bot.signal_engine as se
        now = pd.Timestamp.now(tz="UTC").floor("4h")
        times = pd.date_range(end=now, periods=90, freq="4h", tz="UTC")
        df = pd.DataFrame({
            "time": times, "open": [100.0] * 90, "high": [101.0] * 90,
            "low": [99.0] * 90, "close": [100.0] * 90, "volume": [100.0] * 90,
        })
        trimmed = se._trim_unclosed_4h_candle(df)
        # If current wall-clock time is at least 1s into the candle block and < 3h55m, trailing forming bar is dropped
        age = pd.Timestamp.now(tz="UTC") - now
        if pd.Timedelta(0) <= age < pd.Timedelta(hours=3, minutes=55):
            assert len(trimmed) == 89
        else:
            assert len(trimmed) == 90







# ============================== AUDIT FIXES 2026-12 ==============================


def _fresh_4h_df(n=300, close=100.0, volume=10000.0, end=None):
    """n closed 4H bars ending with the most recent closed bar."""
    now = pd.Timestamp.now(tz="UTC").floor("4h")
    end = end if end is not None else now - pd.Timedelta(hours=4)
    times = pd.date_range(end=end, periods=n, freq="4h", tz="UTC")
    return pd.DataFrame({
        "time": times, "open": [close] * n, "high": [close * 1.01] * n,
        "low": [close * 0.99] * n, "close": [close] * n,
        "volume": [volume] * n,
    })


class TestMarketDataHonesty:
    def test_no_csv_fallback_when_venues_fail(self, tmp_path, monkeypatch):
        import pytest
        from bot.market_data import fetch_live_candles
        # Even with a stale local CSV sitting in data/, live fetch must raise.
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "btc_usd.csv").write_text("time,open,high,low,close\n2020-01-01,1,1,1,1\n")
        monkeypatch.chdir(tmp_path)
        with patch("bot.binance_engine.fetch_binance_klines", side_effect=RuntimeError("down")), \
             patch("bot.market_data.fetch_gate_candles", side_effect=RuntimeError("down")):
            with pytest.raises(RuntimeError):
                fetch_live_candles("BTC_USD", interval="4h")

    def test_unknown_interval_raises(self):
        import pytest
        from bot.market_data import fetch_live_candles
        with pytest.raises(ValueError):
            fetch_live_candles("BTC_USD", interval="7h")
        with pytest.raises(ValueError):
            fetch_live_candles("BTC_USD", interval="")

    def test_source_tagged_and_live_price(self):
        from bot.market_data import fetch_live_candles, fetch_live_price
        df = _fresh_4h_df(20, close=123.0)
        with patch("bot.binance_engine.fetch_binance_klines", return_value=df.copy()):
            out = fetch_live_candles("BTC_USD", interval="4h")
            assert out.attrs["source"] == "binance"
            assert "fetched_at" in out.attrs
            assert fetch_live_price("BTC_USD") == 123.0


class TestFreshnessAndLivePrice:
    def test_stale_bars_wait_when_require_fresh(self):
        old_end = pd.Timestamp.now(tz="UTC").floor("4h") - pd.Timedelta(days=3)
        report = analyze_setup("BTC_USD", _fresh_4h_df(end=old_end), require_fresh=True)
        assert report.action == "WAIT"
        assert "Stale data" in report.reason

    def test_wrong_timeframe_wait_when_require_fresh(self):
        df = _fresh_4h_df()
        df["time"] = pd.date_range(end=df["time"].iloc[-1], periods=len(df), freq="15min", tz="UTC")
        report = analyze_setup("BTC_USD", df, require_fresh=True)
        assert report.action == "WAIT"
        assert "Wrong timeframe" in report.reason

    def test_missing_timestamps_wait_when_require_fresh(self):
        df = _fresh_4h_df().drop(columns=["time"])
        report = analyze_setup("BTC_USD", df, require_fresh=True)
        assert report.action == "WAIT"
        assert "no timestamps" in report.reason

    def test_fresh_bars_pass_freshness_gate(self):
        report = analyze_setup("BTC_USD", _fresh_4h_df(), require_fresh=True)
        assert "Stale" not in report.reason and "Wrong timeframe" not in report.reason

    def _buy_report(self):
        return SignalReport("BTCUSD", "BUY", 86, "Bullish", 100.0, 96.0, 108.0,
                            "test setup", tp1=108.0, tp2=112.0, tp3=116.0)

    def _trending_df(self):
        # Oscillating uptrend: ADX >= 20 (passes trend gate) but RSI
        # stays moderate (no overbought-climax block).
        import math
        df = _fresh_4h_df()
        scale = [1.0 + 0.001 * i + 0.02 * math.sin(2 * math.pi * i / 20)
                 for i in range(len(df))]
        for col in ("open", "high", "low", "close"):
            df[col] = [v * s for v, s in zip(df[col], scale)]
        return df

    def test_live_price_moved_cancels_signal(self):
        with patch("bot.signal_engine._quality_gate", return_value=self._buy_report()):
            report = analyze_setup("BTC_USD", self._trending_df(), live_price=103.0)
        assert report.action == "WAIT"
        assert "price moved/stale entry" in report.reason

    def test_live_price_beyond_tp1_cancels_signal(self):
        with patch("bot.signal_engine._quality_gate", return_value=self._buy_report()):
            report = analyze_setup("BTC_USD", self._trending_df(), live_price=109.0)
        assert report.action == "WAIT"
        assert "beyond TP1/SL" in report.reason

    def test_live_price_near_entry_keeps_signal(self):
        with patch("bot.signal_engine._quality_gate", return_value=self._buy_report()):
            report = analyze_setup("BTC_USD", self._trending_df(), live_price=100.2)
        assert report.action == "BUY"
        assert report.market_price == 100.2


class TestUniverseAndLiquidity:
    def test_unsupported_symbol_never_signals(self):
        closes = [100.0 + i * 0.5 for i in range(300)]
        df = _ohcv_close(closes)
        df["volume"] = [100000.0] * 300
        report = analyze_setup("EUR_USD", df, min_confidence=0)
        assert report.action == "WAIT"
        assert "Unsupported symbol" in report.reason

    def test_thin_market_not_blocked_for_liquidity(self):
        # No liquidity floor: owner's hand-picked watchlist is the filter.
        # $100 close x 10 units = $1k quote volume per bar must not block.
        report = analyze_setup("BTC_USD", _fresh_4h_df(volume=10.0))
        assert "Illiquid" not in report.reason
        assert "liquidity" not in report.reason.lower()

    def test_missing_volume_blocks_only_fresh_mode(self):
        df = _fresh_4h_df().drop(columns=["volume"])
        fresh = analyze_setup("BTC_USD", df, require_fresh=True)
        assert fresh.action == "WAIT" and "no volume data" in fresh.reason
        relaxed = analyze_setup("BTC_USD", df, require_fresh=False)
        assert "no volume data" not in relaxed.reason

    def test_missing_volume_rvol_is_nan_not_fabricated(self):
        data = compute_indicators(_ohcv_close([100.0] * 50))
        assert data["rvol"].isna().all()
        df = _ohcv_close([100.0] * 50)
        df["volume"] = [0.0] * 50
        assert compute_indicators(df)["rvol"].isna().all()


def _strategy_df(last_close, prior_lows=None, prior_closes=None, rsi_last=45.0,
                 prior_rsi=44.0, ema20=100.0, atr_val=2.0, hi30=99.0, lo20=101.0,
                 rvol=1.5):
    n = 60
    closes = [last_close] * n
    df = pd.DataFrame({
        "open": [c - 0.5 for c in closes], "close": closes,
        "high": [c + 0.5 for c in closes], "low": [c - 0.5 for c in closes],
        "ema20": [ema20] * n, "ema50": [ema20 + 2] * n, "ema200": [ema20 - 5] * n,
        "rsi": [prior_rsi] * (n - 1) + [rsi_last],
        "atr": [atr_val] * n, "hi30": [hi30] * n, "lo20": [lo20] * n,
        "rvol": [rvol] * n,
    })
    if prior_lows is not None:
        df.loc[df.index[-7:-1], "low"] = prior_lows
    if prior_closes is not None:
        df.loc[df.index[-7:-1], "close"] = prior_closes
    return df


class TestPullbackAndBreakoutRules:
    def test_pullback_requires_actual_dip(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        # Green reclaim above EMA20 but price never dipped to EMA20 and RSI
        # never dipped: old code fired, new code must HOLD.
        no_dip = _strategy_df(101.0, prior_lows=[105.0] * 6,
                              prior_closes=[106.0] * 6, prior_rsi=49.0, rsi_last=48.0)
        assert se._crypto_trend_pullback_4h(no_dip, "ETH_USD", btc_ok).action == "HOLD"
        # Same reclaim after a genuine dip to EMA20 fires.
        dipped = _strategy_df(101.0, prior_lows=[99.5] * 6,
                              prior_closes=[100.2] * 6, prior_rsi=44.0, rsi_last=45.0)
        sig = se._crypto_trend_pullback_4h(dipped, "ETH_USD", btc_ok)
        assert sig.action == "BUY" and 78 <= sig.confidence <= 95

    def test_pullback_extension_cap(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        # Dipped, but close is 5 above EMA20 with ATR 2 (>1 ATR): chasing.
        extended = _strategy_df(105.0, prior_lows=[99.5] * 6,
                                prior_closes=[100.2] * 6)
        assert se._crypto_trend_pullback_4h(extended, "ETH_USD", btc_ok).action == "HOLD"

    def test_breakout_extension_cap(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        near = _strategy_df(100.5, hi30=99.0, atr_val=2.0, rsi_last=60.0)
        near.loc[near.index[-1], "ema50"] = 98.0
        near["ema50"] = 98.0
        assert se._crypto_bull_breakout_4h(near, "ETH_USD", btc_ok).action == "BUY"
        far = _strategy_df(103.0, hi30=99.0, atr_val=2.0, rsi_last=60.0)
        far["ema50"] = 98.0
        assert se._crypto_bull_breakout_4h(far, "ETH_USD", btc_ok).action == "HOLD"

    def test_breakout_missing_volume_no_confirmation(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        df = _strategy_df(100.5, hi30=99.0, atr_val=2.0, rsi_last=60.0, rvol=float("nan"))
        df["ema50"] = 98.0
        assert se._crypto_bull_breakout_4h(df, "ETH_USD", btc_ok).action == "HOLD"


class TestLeverageGuidance:
    def test_suggested_max_leverage_from_stop_distance(self):
        import bot.signal_engine as se
        data = compute_indicators(_ohcv_close([100.0] * 100))
        # Meme max stop 4.5% -> 0.25/0.045 = 5.6x, never a blanket 10-15x.
        rep = se._make_report("DOGE_USD", "BUY", 86, "Bullish", 100.0, 5.0, "t", data=data)
        assert rep.suggested_max_leverage is not None
        assert rep.suggested_max_leverage <= 5.6
        assert "Suggested max leverage" in rep.to_message()
        # Tight stop is capped at 20x.
        rep2 = se._make_report("BTC_USD", "BUY", 86, "Bullish", 100.0, 0.1, "t", data=data)
        assert rep2.suggested_max_leverage == 20.0


class TestTrimFormingBar:
    def test_trim_applies_to_small_frames_too(self):
        import bot.signal_engine as se
        now = pd.Timestamp.now(tz="UTC").floor("4h")
        times = pd.date_range(end=now, periods=30, freq="4h", tz="UTC")
        df = pd.DataFrame({
            "time": times, "open": [100.0] * 30, "high": [101.0] * 30,
            "low": [99.0] * 30, "close": [100.0] * 30, "volume": [100.0] * 30,
        })
        trimmed = se._trim_unclosed_4h_candle(df)
        age = pd.Timestamp.now(tz="UTC") - now
        if pd.Timedelta(0) <= age < pd.Timedelta(hours=4):
            assert len(trimmed) == 29
        else:
            assert len(trimmed) == 30


class TestGraduatedScoringAndSmartMoneyGate:
    def test_two_pullback_setups_score_differently(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        # Strong: RSI at ideal, close near EMA20, high rvol/ADX.
        strong = _strategy_df(100.4, prior_lows=[99.5] * 6,
                              prior_closes=[100.2] * 6, prior_rsi=42.0,
                              rsi_last=44.0, rvol=2.2)
        strong["adx"] = 38.0
        # Weak-but-firing: RSI at band edge, extended ~1 ATR, thin volume.
        weak = _strategy_df(101.9, prior_lows=[99.5] * 6,
                            prior_closes=[100.2] * 6, prior_rsi=44.0,
                            rsi_last=50.0, rvol=0.5)
        weak["adx"] = 16.0
        s_sig = se._crypto_trend_pullback_4h(strong, "ETH_USD", btc_ok)
        w_sig = se._crypto_trend_pullback_4h(weak, "ETH_USD", btc_ok)
        assert s_sig.action == w_sig.action == "BUY"
        assert s_sig.confidence > w_sig.confidence + 3
        assert s_sig.confidence >= 85
        assert 78 <= w_sig.confidence <= 95

    def test_breakout_score_spreads_with_rvol(self):
        import bot.signal_engine as se
        btc_ok = {"close": 90000.0, "ema50": 85000.0, "ema200": 80000.0}
        lo = _strategy_df(100.5, hi30=99.0, atr_val=2.0, rsi_last=60.0, rvol=1.2)
        lo["ema50"] = 98.0; lo["adx"] = 20.0
        hi = _strategy_df(99.4, hi30=99.0, atr_val=2.0, rsi_last=60.0, rvol=2.4)
        hi["ema50"] = 98.0; hi["adx"] = 38.0
        lo_sig = se._crypto_bull_breakout_4h(lo, "ETH_USD", btc_ok)
        hi_sig = se._crypto_bull_breakout_4h(hi, "ETH_USD", btc_ok)
        assert lo_sig.action == hi_sig.action == "BUY"
        assert hi_sig.confidence > lo_sig.confidence

    def test_smart_money_opposition_cannot_bypass_80_bar(self):
        import bot.signal_engine as se
        from bot.binance_engine import BinanceSmartMoneyMetrics
        se._SM_CACHE.clear()
        data = compute_indicators(_ohcv_close([100.0] * 100))
        data["adx"] = 25.0  # trending: pass ADX>=20 gate
        opposed = BinanceSmartMoneyMetrics(
            symbol="BTC_USD", taker_buy_pct=40.0, taker_sell_pct=60.0,
            bias="BEARISH", confidence_modifier=15,
            summary_text="• Taker Volume Delta: 40% Buys",
        )
        with patch("bot.signal_engine._quality_gate") as mock_gate, \
             patch("bot.binance_engine.analyze_binance_smart_money", return_value=opposed):
            mock_gate.return_value = SignalReport(
                symbol="BTCUSD", action="BUY", confidence=86, trend="Bullish",
                entry=99.5, stop_loss=98.0, take_profit=101.0, reason="Pullback",
            )
            report = _analyze_crypto_setup("BTC_USD", data, "bullish", min_confidence=80)
        se._SM_CACHE.clear()
        assert report.action == "WAIT"
        assert report.confidence == 71
        assert "smart-money adjustment" in report.reason

    def test_smart_money_not_fetched_for_wait(self):
        import bot.signal_engine as se
        se._SM_CACHE.clear()
        data = compute_indicators(_ohcv_close([100.0] * 100))
        with patch("bot.signal_engine._quality_gate") as mock_gate, \
             patch("bot.binance_engine.analyze_binance_smart_money") as mock_sm:
            mock_gate.return_value = SignalReport(
                symbol="BTCUSD", action="WAIT", confidence=50, trend="Ranging",
                entry=None, stop_loss=None, take_profit=None, reason="weak",
            )
            report = _analyze_crypto_setup("BTC_USD", data, "neutral", min_confidence=80)
        assert report.action == "WAIT"
        mock_sm.assert_not_called()

    def test_smart_money_cached_per_symbol(self):
        import bot.signal_engine as se
        from bot.binance_engine import BinanceSmartMoneyMetrics
        se._SM_CACHE.clear()
        data = compute_indicators(_ohcv_close([100.0] * 100))
        metrics = BinanceSmartMoneyMetrics(
            symbol="ETH_USD", taker_buy_pct=60.0, taker_sell_pct=40.0,
            bias="BULLISH", confidence_modifier=5, summary_text="• x",
        )
        with patch("bot.binance_engine.analyze_binance_smart_money",
                   return_value=metrics) as mock_sm:
            assert se._get_smart_money("ETH_USD", data) is metrics
            assert se._get_smart_money("ETH_USD", data) is metrics
        assert mock_sm.call_count == 1
        se._SM_CACHE.clear()

    def test_btc_macro_single_flight(self):
        import threading
        import bot.signal_engine as se
        calls = {"n": 0}
        prices = _ohcv_close([100.0 + i * 0.5 for i in range(260)])
        prices["volume"] = [1000.0] * 260
        def fake_fetch(*a, **k):
            calls["n"] += 1
            import time as _t; _t.sleep(0.05)
            return prices.copy()
        old_cache = dict(se._BTC_LEADER_CACHE)
        se._BTC_LEADER_CACHE.update({"ts": 0.0, "data": None})
        try:
            with patch.dict("os.environ", {}, clear=False), \
                 patch("bot.market_data.fetch_live_candles", side_effect=fake_fetch):
                import os
                os.environ.pop("PYTEST_CURRENT_TEST", None)
                results = []
                threads = [threading.Thread(
                    target=lambda: results.append(se._get_btc_macro_state("ETH_USD")))
                    for _ in range(8)]
                [th.start() for th in threads]
                [th.join() for th in threads]
            assert calls["n"] == 1
            assert all(isinstance(r, dict) for r in results)
        finally:
            se._BTC_LEADER_CACHE.update(old_cache)


class TestOneHourInterval:
    def _fresh_1h_df(self, n=300, close=100.0, end=None):
        now = pd.Timestamp.now(tz="UTC").floor("1h")
        end = end if end is not None else now - pd.Timedelta(hours=1)
        times = pd.date_range(end=end, periods=n, freq="1h", tz="UTC")
        return pd.DataFrame({
            "time": times, "open": [close] * n, "high": [close * 1.005] * n,
            "low": [close * 0.995] * n, "close": [close] * n,
            "volume": [10000.0] * n,
        })

    def test_fresh_1h_bars_pass_freshness_gate(self):
        report = analyze_setup("BTC_USD", self._fresh_1h_df(),
                               require_fresh=True, interval="1h")
        assert "Stale" not in report.reason and "Wrong timeframe" not in report.reason

    def test_4h_bars_rejected_as_1h_and_stale_1h_rejected(self):
        report = analyze_setup("BTC_USD", _fresh_4h_df(),
                               require_fresh=True, interval="1h")
        assert report.action == "WAIT" and "Wrong timeframe" in report.reason
        old_end = pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=6)
        report = analyze_setup("BTC_USD", self._fresh_1h_df(end=old_end),
                               require_fresh=True, interval="1h")
        assert report.action == "WAIT" and "Stale data" in report.reason
        assert "1H" in report.reason

    def test_1h_stop_bounds_half_of_4h(self):
        import bot.signal_engine as se
        # Tiny ATR: the % floor binds. 1H floor is half the 4H floor.
        rep4 = se._make_report("BTC_USD", "BUY", 86, "Bullish", 100.0, 0.1, "t")
        rep1 = se._make_report("BTC_USD", "BUY", 86, "Bullish", 100.0, 0.1, "t",
                               interval_hours=1.0)
        assert abs((100.0 - rep4.stop_loss) - 1.2) < 1e-9
        assert abs((100.0 - rep1.stop_loss) - 0.6) < 1e-9


class TestAdxTrendGate:
    """ADX>=20 gate (2020-2026 backtest): no signal in sideways chop."""

    def _run(self, action, adx_value):
        data = compute_indicators(_ohcv_close([100.0] * 100))
        if adx_value is None:
            data = data.drop(columns=["adx"])
        else:
            data["adx"] = adx_value
        entry = 100.0
        sl = entry - 2.0 if action == "BUY" else entry + 2.0
        tp = entry + 4.0 if action == "BUY" else entry - 4.0
        rep = SignalReport("BTCUSD", action, 92, "Bullish", entry, sl, tp, "Setup")
        with patch("bot.signal_engine._quality_gate", return_value=rep), \
             patch("bot.binance_engine.analyze_binance_smart_money", return_value=None):
            return _analyze_crypto_setup("BTC_USD", data, "bullish", min_confidence=80)

    def test_adx_below_20_blocks_buy_and_sell(self):
        for action in ("BUY", "SELL"):
            report = self._run(action, 15.0)
            assert report.action == "WAIT"
            assert "ADX trend gate" in report.reason
            assert report.confidence == 92  # blocked setup score preserved

    def test_adx_at_or_above_20_passes(self):
        for action in ("BUY", "SELL"):
            assert self._run(action, 20.0).action == action
            assert self._run(action, 35.0).action == action

    def test_missing_adx_fails_closed(self):
        report = self._run("BUY", None)
        assert report.action == "WAIT"
        assert "ADX unavailable" in report.reason
