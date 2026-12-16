import datetime
import math
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from bot.autopilot import AutoPilot, run_cron_cycle
from bot.broker import Order
from bot.data import load_price_data
from bot.market_data import _map_interval_to_binance
from bot.news_engine import analyze_headline_sentiment, fetch_latest_news
from bot.paper_engine import (
    PaperStore,
    _load_paper_store,
    check_open_trades,
    close_all_open_trades,
    close_paper_trade,
    get_daily_summary_report,
    open_paper_trade,
    set_leverage,
    set_trade_size,
    set_virtual_balance,
)
from bot.poly_paper_engine import (
    PolyClosedTrade,
    PolyPosition,
    _load_poly_store,
    check_open_poly_trades,
    close_poly_trade,
    get_poly_daily_summary_report,
    get_poly_status_report,
    open_poly_trade,
    reset_poly_wallet,
    set_poly_bet_size,
)
from bot.polymarket_engine import (
    _CANDLE_MOM_CACHE,
    _CRYPTO_SPOT_CACHE,
    _RECENT_SIGNALS_BY_USER,
    _SIGNALS_BY_MARKET_ID,
    PolymarketSignal,
    _get_crypto_spot_bias,
    _resolve_section_key,
    evaluate_kalshi_market,
    get_cached_signal,
    get_live_share_price,
)
from bot.risk import RiskManager
from bot.signal_engine import SignalReport, _quality_gate, compute_indicators, compute_trade_levels, rsi
from bot.symbols import normalize_symbol


class TestAutoPilotAndPaperFixes:
    def test_run_cycle_skips_cooldown_before_limit_slice(self):
        ap = AutoPilot(min_confidence=75, cooldown_seconds=3600, max_alerts_per_cycle=1)
        ap.record_alert("BTC_USD", "BUY", 95, "Already sent")

        def reports(sym, *_args, **_kwargs):
            conf = 95 if sym == "BTC_USD" else (85 if sym == "ETH_USD" else 40)
            act = "BUY" if conf >= 75 else "WAIT"
            return SignalReport(sym, act, conf, "Bullish", 100.0, 95.0, 110.0, "Setup")

        mock_df = pd.DataFrame([{"close": 100.0}] * 100)
        with patch("bot.autopilot.ALL_WATCHLIST", ["BTC_USD", "ETH_USD"]), \
             patch("bot.autopilot.fetch_live_candles", return_value=mock_df), \
             patch("bot.autopilot.analyze_setup", side_effect=reports), \
             patch("bot.autopilot.send_telegram_message") as mock_send:
            triggered = ap.run_cycle()

        assert triggered == ["ETH_USD"]
        mock_send.assert_called_once()

    def test_paper_free_margin_liquidation_cap_and_sl_before_tp1(self):
        uid = "batch2_paper_user"
        set_virtual_balance(2000.0, user_id=uid)
        set_trade_size(1200.0, user_id=uid)
        set_leverage(10.0, user_id=uid)

        ok1, _, pos1 = open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0, user_id=uid)
        assert ok1 is True
        # Second $1200 trade exceeds free margin ($2000 - $1200 = $800 available)
        ok2, msg2, _ = open_paper_trade("ETH_USD", "BUY", 3000.0, 2800.0, 3400.0, user_id=uid)
        assert ok2 is False
        assert "Insufficient free paper margin" in msg2

        # Leveraged crash below liquidation caps loss at -size_usd and balance >= $0
        c_ok, _, hist = close_paper_trade(pos1["id"], 10000.0, reason="SL_HIT", user_id=uid)
        assert c_ok is True
        assert hist["pnl_usd"] == -1200.0
        assert hist["pnl_pct"] == -100.0
        store = _load_paper_store()
        assert store.get_user_state(uid).settings.virtual_balance == 800.0

        # Same-candle simultaneous TP1 + SL resolves conservatively to SL_HIT
        set_trade_size(500.0, user_id=uid)
        set_leverage(1.0, user_id=uid)
        ok3, _, pos3 = open_paper_trade("SOL_USD", "BUY", 100.0, 95.0, 110.0, user_id=uid)
        assert ok3 is True
        both_hit_df = pd.DataFrame([{"open": 100.0, "high": 115.0, "low": 90.0, "close": 105.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=both_hit_df):
            check_open_trades(user_id=uid)
        store = _load_paper_store()
        assert pos3["id"] not in store.get_user_state(uid).positions
        assert store.get_user_state(uid).history[-1].exit_reason == "SL_HIT"

    def test_paper_summary_strict_exit_date_and_worst_pair_order(self):
        uid = "batch2_sum_user"
        store = _load_paper_store()
        ust = store.get_user_state(uid)
        ust.positions.clear()
        ust.history.clear()
        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0, user_id=uid)
        close_paper_trade("BTC_USD", 48000.0, reason="SL_HIT", user_id=uid)  # -$40 (1x)
        open_paper_trade("ETH_USD", "BUY", 3000.0, 2400.0, 3600.0, user_id=uid)
        close_paper_trade("ETH_USD", 2400.0, reason="SL_HIT", user_id=uid)  # -$200 (worst!)

        summary_today = get_daily_summary_report(user_id=uid)
        underperf_sec = summary_today.split("Underperforming Pairs:")[1]
        assert underperf_sec.index("ETHUSD") < underperf_sec.index("BTCUSD")

        # Past date summary does NOT include today's trades or currently open positions
        open_paper_trade("SOL_USD", "BUY", 100.0, 90.0, 120.0, user_id=uid)
        summary_past = get_daily_summary_report(target_date="2020-01-01", user_id=uid)
        assert "No crypto trades were taken or closed" in summary_past
        assert "SOLUSD" not in summary_past


class TestKalshiAndPolyFixes:
    def test_poly_committed_stakes_and_out_of_range_numeric_close(self):
        uid = 556677
        reset_poly_wallet(25.0, user_id=uid)
        set_poly_bet_size(15.0, user_id=uid)

        sig1 = PolymarketSignal(
            market_id="M_99_TEST", question="Will BTC hit 99k in Dec?", category="Crypto",
            action="BUY YES", side="YES", confidence=80, entry_price=0.50, fair_price=0.60,
            edge_pct=10.0, tp1=0.70, tp2=0.85, sl=0.35, tp1_roi_pct=40.0, tp2_roi_pct=70.0, sl_roi_pct=-30.0,
            volume_24h=50000, liquidity=25000, reason="Test",
        )
        sig2 = PolymarketSignal(
            market_id="M_OTHER", question="Will ETH hit 5k?", category="Crypto",
            action="BUY YES", side="YES", confidence=80, entry_price=0.50, fair_price=0.60,
            edge_pct=10.0, tp1=0.70, tp2=0.85, sl=0.35, tp1_roi_pct=40.0, tp2_roi_pct=70.0, sl_roi_pct=-30.0,
            volume_24h=50000, liquidity=25000, reason="Test",
        )
        assert open_poly_trade(sig1, user_id=uid)[0] is True
        # Second $15 stake exceeds free balance ($25 - $15 = $10)
        ok2, msg2, _ = open_poly_trade(sig2, user_id=uid)
        assert ok2 is False
        assert "Insufficient Available Prediction Balance" in msg2

        # "/pclose 99" must NOT substring-match "99k" inside sig1 question!
        ok_c, msg_c, _ = close_poly_trade("99", user_id=uid)
        assert ok_c is False
        assert "not found" in msg_c

        # Resolved settlement succeeds even when curr_price is None
        with patch("bot.poly_paper_engine.get_live_share_price", return_value=(None, True, "YES")), \
             patch("bot.poly_paper_engine.send_telegram_message"):
            alerts = check_open_poly_trades(user_id=uid)
        assert len(alerts) == 1
        assert "FULL $1.00 WIN" in alerts[0]

    def test_live_share_price_boundaries_range_brackets_and_cache(self):
        # 1. Valid 0.00-0.01 boundary quote must not flip NO to 1.00 or fail closed check
        boundary_mkt = {
            "ticker": "KXBTC-BOUND",
            "status": "active",
            "yes_bid_dollars": "0.0000",
            "yes_ask_dollars": "0.0100",
            "no_bid_dollars": "0.9900",
            "no_ask_dollars": "1.0000",
            "last_price_dollars": "0.0000",
        }
        with patch("bot.polymarket_engine.fetch_market_by_id", return_value=boundary_mkt):
            p_yes, res_y, _ = get_live_share_price("KXBTC-BOUND", "YES")
            p_no, res_n, _ = get_live_share_price("KXBTC-BOUND", "NO")
        assert res_y is False and p_yes == 0.005
        assert res_n is False and p_no == 0.995

        # 2. Closed/amended without binary result returns None instead of auto-SL at 0
        awaiting_mkt = {"ticker": "KXWAIT", "status": "closed", "result": "", "last_price_dollars": "0.0000"}
        with patch("bot.polymarket_engine.fetch_market_by_id", return_value=awaiting_mkt):
            assert get_live_share_price("KXWAIT", "YES") == (None, False, None)

        # 3. Kalshi range title "$53,700 to 53,799.99" without leading $ on upper bound
        _CRYPTO_SPOT_CACHE["BTC_USD"] = (10**12, ("bullish", 53750.0, 55.0, 1.3))
        rng_side, _ = _get_crypto_spot_bias("Bitcoin price on Dec 16? $53,700 to 53,799.99", strike_type="between")
        assert rng_side is None  # Near edges (<1.2% margin), recognized as range instead of one-sided target!

        # 4. Word-boundary crypto detection ignores "whether" / "resolve"
        assert _get_crypto_spot_bias("Will Trump say whether he supports reform?")[0] is None
        assert _resolve_section_key("weather") == "weather"
        assert _resolve_section_key("ufc") == "mma"

        # 5. Expired signal rejected even when preferred_side passed
        exp_sig = PolymarketSignal(
            market_id="KX_EXPIRED", question="Expired test?", category="Crypto",
            action="BUY YES", side="YES", confidence=85, entry_price=0.55, fair_price=0.65,
            edge_pct=10.0, tp1=0.72, tp2=0.85, sl=0.42, tp1_roi_pct=30.0, tp2_roi_pct=54.0, sl_roi_pct=-23.0,
            volume_24h=50000, liquidity=20000, reason="Test", close_ts=time.time() - 60,
        )
        _SIGNALS_BY_MARKET_ID["KX_EXPIRED"] = exp_sig
        with patch("bot.polymarket_engine.fetch_market_by_id", return_value=None):
            assert get_cached_signal(12345, "KX_EXPIRED:YES") is None


class TestSignalNewsDataInfraFixes:
    def test_signal_report_and_rsi_and_quality_gate(self):
        # RSI sub-penny pure rally doesn't NaN or break on tiny prices
        tiny = pd.Series([1e-8 * (1.01 ** i) for i in range(40)])
        r = rsi(tiny)
        assert float(r.iloc[-1]) == 100.0

        # WAIT confidence never exceeds min_confidence
        df = pd.DataFrame({
            "open": [100.0] * 80, "high": [101.0] * 80, "low": [99.0] * 80,
            "close": [100.0] * 80, "volume": [100.0] * 80,
        })
        ind = compute_indicators(df)
        wait_rep = _quality_gate([], "neutral", ind, "BTC_USD", min_confidence=70)
        assert wait_rep.action == "WAIT"
        assert wait_rep.confidence < 70

        # compute_trade_levels with "WAIT" doesn't coerce to SELL
        assert compute_trade_levels("BTC_USD", "WAIT", df).action == "WAIT"

        # SignalReport.to_message escapes symbol and shows exact R:R
        rep = SignalReport("BTC<USD>", "BUY", 85, "Bullish", 100.0, 95.0, 110.0, "Test", tp1=110.0, tp2=115.0, tp3=120.0)
        msg = rep.to_message()
        assert "BTC&lt;USD&gt;" in msg
        assert "TP 1 (1:2.0)" in msg

    def test_news_keywords_and_interval_and_packaging(self):
        _, _, _, targets = analyze_headline_sentiment("Many people near the White House shared a link")
        assert "PEOPLE_USD" not in targets
        assert "NEAR_USD" not in targets
        assert "LINK_USD" not in targets

        assert normalize_symbol("$BTCUSDT") == "BTC_USD"
        assert normalize_symbol("SOL/USDT") == "SOL_USD"
        assert _map_interval_to_binance("45m") != "5m"

        with pytest.raises(ValueError):
            Order("BTC_USD", "hold", 1, 100.0)
        with pytest.raises(ValueError):
            RiskManager(10000.0, 0.01).position_size(10.0, pip_value_per_unit=0.0)

        # requirements.txt must not start with UTF-8 BOM
        raw_req = Path("requirements.txt").read_bytes()
        assert not raw_req.startswith(b"\xef\xbb\xbf")
