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
    reset_paper_account,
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
        # Confluence cooldown: a prior single-TF send would NOT block the
        # confluence upgrade (by design), so record the confluence itself.
        ap.record_alert("BTC_USD", "BUY", 95, "Already sent", signal_type="CONFLUENCE")

        def reports(sym, *_args, **_kwargs):
            conf = 95 if sym == "BTC_USD" else (92 if sym == "ETH_USD" else 40)  # BUY bar is 90
            act = "BUY" if conf >= 75 else "WAIT"
            return SignalReport(sym, act, conf, "Bullish", 100.0, 95.0, 110.0, "Setup")

        mock_df = pd.DataFrame([{"close": 100.0}] * 100)
        with patch("bot.autopilot.ALL_WATCHLIST", ["BTC_USD", "ETH_USD"]), \
             patch("bot.autopilot.fetch_live_candles", return_value=mock_df), \
             patch("bot.autopilot.analyze_setup", side_effect=reports), \
             patch("bot.autopilot.send_telegram_message", return_value=True) as mock_send:
            triggered = ap.run_cycle()

        assert triggered == ["ETH_USD"]
        mock_send.assert_called_once()

    def test_paper_free_margin_liquidation_cap_and_sl_before_tp1(self):
        uid = "batch2_paper_user"
        reset_paper_account(2000.0, user_id=uid)  # isolate from prior runs' history/daily halt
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

        # Daily loss halt: -$1200 on $2000 equity blocks new opens today.
        blocked_ok, blocked_msg, _ = open_paper_trade("SOL_USD", "BUY", 100.0, 95.0, 110.0, user_id=uid)
        assert blocked_ok is False
        assert "Daily loss limit" in blocked_msg

        # Same-candle simultaneous TP1 + SL resolves conservatively to SL_HIT
        uid = "batch2_paper_user2"
        reset_paper_account(2000.0, user_id=uid)
        set_virtual_balance(2000.0, user_id=uid)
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
        # Live price is the held side's BID (what you could sell at), never midpoint.
        assert res_y is False and p_yes == 0.0
        assert res_n is False and p_no == 0.99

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
        # Unknown intervals raise instead of silently mapping to a wrong timeframe.
        with pytest.raises(ValueError):
            _map_interval_to_binance("45m")

        with pytest.raises(ValueError):
            Order("BTC_USD", "hold", 1, 100.0)
        with pytest.raises(ValueError):
            RiskManager(10000.0, 0.01).position_size(10.0, pip_value_per_unit=0.0)

        # requirements.txt must not start with UTF-8 BOM
        raw_req = Path("requirements.txt").read_bytes()
        assert not raw_req.startswith(b"\xef\xbb\xbf")


def _kalshi_sig(market_id="KXTEST-1", side="YES", entry=0.52, tp1=0.70, sl=0.35):
    return PolymarketSignal(
        market_id=market_id, question="Will it happen?", category="Crypto",
        action=f"BUY {side}", side=side, confidence=80, entry_price=entry,
        fair_price=entry, edge_pct=0.0, tp1=tp1, tp2=0.85, sl=sl,
        tp1_roi_pct=0.0, tp2_roi_pct=0.0, sl_roi_pct=0.0,
        volume_24h=50000, liquidity=25000, reason="Test",
    )


class TestKalshiHonestFills:
    def test_integer_contracts_ask_entry_fee_and_bid_exit(self):
        uid = 880011
        reset_poly_wallet(100.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)
        quote = {"yes_bid": 0.51, "yes_ask": 0.53, "no_bid": 0.47, "no_ask": 0.49,
                 "spread": 0.02, "ticker": "KXTEST-1"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote):
            ok, msg, pos = open_poly_trade(_kalshi_sig(), user_id=uid)
        assert ok is True
        assert pos.entry_price == 0.53          # ask, not midpoint/card price
        assert pos.shares == 18                 # floor(10 / 0.53), whole contracts
        assert pos.bet_size_usd == 9.54
        assert "Setup score" in msg and "80/100" in msg
        assert "Confidence" not in msg
        # Watcher exits at the BID (0.72) when bid >= TP, net of est. fees.
        quote2 = {"yes_bid": 0.72, "yes_ask": 0.74, "no_bid": 0.26, "no_ask": 0.28,
                  "spread": 0.02, "ticker": "KXTEST-1"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote2), \
             patch("bot.poly_paper_engine.get_live_share_price", return_value=(0.73, False, None)), \
             patch("bot.poly_paper_engine.send_telegram_message"):
            alerts = check_open_poly_trades(user_id=uid)
        assert len(alerts) == 1
        assert "paper estimate after fees" in alerts[0]
        closed = _load_poly_store().get_user_state(uid).closed_trades[-1]
        assert closed.exit_price == 0.72
        assert closed.fees_usd == pytest.approx(0.58, abs=0.01)  # entry .32 + exit .26
        assert closed.pnl_usd == pytest.approx(18 * 0.19 - 0.58, abs=0.01)

    def test_gap_through_sl_exits_at_observed_bid(self):
        uid = 880012
        reset_poly_wallet(100.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)
        quote = {"yes_bid": 0.48, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.52,
                 "spread": 0.02, "ticker": "KXTEST-GAP"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote):
            ok, _, pos = open_poly_trade(_kalshi_sig("KXTEST-GAP", entry=0.50), user_id=uid)
        assert ok is True and pos.shares == 20
        crashed = {"yes_bid": 0.10, "yes_ask": 0.13, "no_bid": 0.87, "no_ask": 0.90,
                   "spread": 0.03, "ticker": "KXTEST-GAP"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=crashed), \
             patch("bot.poly_paper_engine.get_live_share_price", return_value=(0.12, False, None)), \
             patch("bot.poly_paper_engine.send_telegram_message"):
            check_open_poly_trades(user_id=uid)
        closed = _load_poly_store().get_user_state(uid).closed_trades[-1]
        assert closed.exit_reason == "SL_HIT"
        assert closed.exit_price == 0.10   # observed bid, NOT the exact 0.35 SL
        assert closed.pnl_usd < -7.0

    def test_opposite_side_geometry_move_and_spread_rejected(self):
        uid = 880013
        reset_poly_wallet(100.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)
        quote = {"yes_bid": 0.48, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.52,
                 "spread": 0.02, "ticker": "KXTEST-OPP"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote):
            assert open_poly_trade(_kalshi_sig("KXTEST-OPP", entry=0.50), user_id=uid)[0] is True
            ok, msg, _ = open_poly_trade(_kalshi_sig("KXTEST-OPP", side="NO", entry=0.50), user_id=uid)
            assert ok is False and "opposite side" in msg
        # Geometry: SL above entry can never open.
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote):
            ok, msg, _ = open_poly_trade(_kalshi_sig("KXTEST-GEO", entry=0.50, sl=0.60), user_id=uid)
            assert ok is False and "Invalid trade levels" in msg
        # Ask moved >3c from the card.
        moved = dict(quote, yes_bid=0.58, yes_ask=0.60)
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=moved):
            ok, msg, _ = open_poly_trade(_kalshi_sig("KXTEST-MOVE", entry=0.50), user_id=uid)
            assert ok is False and "Price moved" in msg
        # Spread >5c.
        wide = dict(quote, yes_bid=0.44, yes_ask=0.50, spread=0.06)
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=wide):
            ok, msg, _ = open_poly_trade(_kalshi_sig("KXTEST-WIDE", entry=0.50), user_id=uid)
            assert ok is False and "Spread too wide" in msg

    def test_poly_max_positions(self):
        uid = 880014
        reset_poly_wallet(1000.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)
        quote = {"yes_bid": 0.48, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.52,
                 "spread": 0.02, "ticker": "X"}
        with patch("bot.poly_paper_engine.fetch_kalshi_quote", return_value=quote):
            for i in range(10):
                ok, _, _ = open_poly_trade(_kalshi_sig(f"KXTEST-MAX{i}", entry=0.50), user_id=uid)
                assert ok is True
            ok, msg, _ = open_poly_trade(_kalshi_sig("KXTEST-MAX10", entry=0.50), user_id=uid)
            assert ok is False and "Position limit" in msg
