import pytest
from unittest.mock import patch, MagicMock

from bot.access_control import (
    _STORE,
    generate_key,
    redeem_key,
    is_user_authorized,
    get_user_access_tier,
)
from bot.polymarket_engine import (
    PolymarketSignal,
    KalshiSignal,
    evaluate_polymarket_market,
    evaluate_kalshi_market,
    scan_polymarket_signals,
    scan_kalshi_signals,
    scan_kalshi_signals_with_report,
    get_cached_signal,
    get_live_share_price,
    fetch_kalshi_quote,
    _detect_category,
    _factor_key,
    _MARKET_CACHE,
    _CANDLE_MOM_CACHE,
    _RECENT_SIGNALS_BY_USER,
    _RECENT_SIGNALS_TS_BY_USER,
    _SIGNALS_BY_MARKET_ID,
    _SIGNALS_TS_BY_MARKET_ID,
    _SERIES_TITLE_CACHE,
)
from bot.poly_paper_engine import (
    _load_poly_store,
    PolyClosedTrade,
    get_poly_settings,
    set_poly_bet_size,
    reset_poly_wallet,
    open_poly_trade,
    close_poly_trade,
    close_all_poly_trades,
    check_open_poly_trades,
    get_poly_status_report,
    get_poly_wallet_report,
    get_poly_daily_summary_report,
    get_poly_weekly_summary_report,
)
from bot.telegram_commands import handle_message, handle_callback_query


@pytest.fixture(autouse=True)
def clean_test_state(monkeypatch):
    monkeypatch.setattr("bot.poly_paper_engine._load_poly_from_cloud", lambda: None)
    monkeypatch.setattr("bot.poly_paper_engine._save_poly_to_cloud", lambda payload: None)
    monkeypatch.setattr("bot.access_control._load_store", lambda force=False: _STORE)
    monkeypatch.setattr("bot.access_control._save_store", lambda: None)
    monkeypatch.setattr("bot.telegram_commands.telegram_request", lambda *a, **kw: {"ok": True})
    _STORE["keys"].clear()
    _STORE["users"].clear()
    _STORE["schedules"].clear()
    store = _load_poly_store()
    store.users.clear()
    _MARKET_CACHE.clear()
    _CANDLE_MOM_CACHE.clear()
    _SERIES_TITLE_CACHE.clear()
    _RECENT_SIGNALS_BY_USER.clear()
    _RECENT_SIGNALS_TS_BY_USER.clear()
    _SIGNALS_BY_MARKET_ID.clear()
    _SIGNALS_TS_BY_MARKET_ID.clear()
    from bot.polymarket_engine import _CRYPTO_SPOT_CACHE
    _CRYPTO_SPOT_CACHE.clear()


SAMPLE_MARKET_RAW = {
    "ticker": "KXBTCD-26DEC1017-T99999.99",
    "event_ticker": "KXBTCD-26DEC1017",
    "title": "Bitcoin price on Dec 10, 2026?",
    "yes_sub_title": "$100,000 or above",
    "strike_type": "greater",
    "status": "active",
    "_event_category": "Crypto",
    "yes_bid_dollars": "0.3750",
    "yes_ask_dollars": "0.3850",
    "no_bid_dollars": "0.6150",
    "no_ask_dollars": "0.6250",
    "yes_bid_size_fp": "120.00",
    "yes_ask_size_fp": "150.00",
    "volume_24h_fp": "185000.00",
    "open_interest_fp": "62000.00",
    "previous_price_dollars": "0.3200",
    "oneHourPriceChange": 0.015,
    "oneDayPriceChange": 0.06,
    "oneWeekPriceChange": 0.11,
}


def _iso_hours_from_now(hours):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


class TestKalshiSignalEngine:
    def test_evaluate_market_includes_confidence_pct_and_targets(self):
        sig = evaluate_kalshi_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None
        assert 70 <= sig.confidence <= 95
        assert sig.action == "BUY YES"
        # Entry is the YES ASK (0.385), not the midpoint (0.380)
        assert sig.entry_price == pytest.approx(0.385)
        assert sig.ask_price == pytest.approx(0.385)
        assert sig.bid_price == pytest.approx(0.375)
        assert sig.spread == pytest.approx(0.01)
        # No invented fair value / edge
        assert sig.fair_price == sig.entry_price
        assert sig.edge_pct == 0.0
        assert sig.tp1 > sig.entry_price
        assert sig.tp2 > sig.tp1
        assert sig.sl < sig.entry_price
        assert sig.tp1_roi_pct > 0
        assert sig.sl_roi_pct < 0
        assert sig.url == "https://kalshi.com/markets/kxbtcd/bitcoin-price-on-dec-10-2026-100-000-or-above/kxbtcd-26dec1017"

        msg = sig.to_message(index=1, bet_size=10.0)
        assert f"Setup score <code>{sig.confidence}/100</code>" in msg
        assert "not a win probability" in msg
        assert "CONFIDENCE" not in msg
        assert "Target Value" not in msg
        assert "Setup Edge" not in msg
        assert "Entry Price (ask):" in msg
        assert "KALSHI SIGNAL" in msg
        assert "TP 1 (Cash-Out):" in msg
        assert "Stop Loss:" in msg

    @patch("bot.polymarket_engine._enrich_candidates_with_candles")
    @patch("bot.polymarket_engine.fetch_raw_kalshi_markets")
    def test_scan_returns_top_5_sorted_by_confidence(self, mock_fetch, mock_candles):
        markets = []
        # Distinct correlation factors (factor cap is max 2 per underlying)
        series_specs = ["KXBTCY", "KXETHY", "KXFED", "KXCPIYOY", "KXINXY",
                        "KXGOLDDIRY", "KXNASDAQ100Y", "KXTRUMPADMINLEAVE"]
        for i, ser in enumerate(series_specs):
            m = dict(SAMPLE_MARKET_RAW)
            m["ticker"] = f"{ser}-26DEC-{i}"
            m["event_ticker"] = f"{ser}-26DEC-{i}"
            m["_series_ticker"] = ser
            m["title"] = f"Will Macro Event #{i} happen by Friday?"
            m["yes_sub_title"] = ""
            m["_event_category"] = "Economics"
            m["volume_24h_fp"] = str(25000.0 * (i + 1))
            markets.append(m)
        mock_fetch.return_value = markets

        msg, picks = scan_kalshi_signals(limit=5, min_confidence=65, user_id=777001, bet_size=10.0)
        assert len(picks) == 5
        assert "TOP 5 PICKS" in msg
        assert "HIGH-EDGE" not in msg
        assert "KALSHI PREDICTION ENGINE" in msg
        # Check descending confidence order
        for idx in range(len(picks) - 1):
            assert picks[idx].confidence >= picks[idx + 1].confidence

        # Verify cached signal lookup by number 1..5
        cached_1 = get_cached_signal(777001, "1")
        assert cached_1 is not None
        assert cached_1.market_id == picks[0].market_id

        # Verify cold-start style market_id:side lookup
        cached_direct = get_cached_signal(777001, f"{picks[0].market_id}:{picks[0].side}")
        assert cached_direct is not None
        assert cached_direct.market_id == picks[0].market_id

    @patch("bot.polymarket_engine._enrich_candidates_with_candles")
    @patch("bot.polymarket_engine.fetch_raw_kalshi_markets")
    def test_football_alias_matches_soccer_without_literal_word(self, mock_fetch, mock_candles):
        mock_fetch.return_value = [{
            "ticker": "KXPREMIERLEAGUE-26DEC12ARSMCI-ARS",
            "event_ticker": "KXPREMIERLEAGUE-26DEC12ARSMCI",
            "_series_ticker": "KXPREMIERLEAGUE",
            "_event_title": "Arsenal vs Manchester City",
            "_event_category": "Sports",
            "title": "Arsenal wins",
            "yes_sub_title": "Arsenal",
            "status": "active",
            "expected_expiration_time": _iso_hours_from_now(12),
            "close_time": _iso_hours_from_now(57),
            "yes_bid_dollars": "0.4100",
            "yes_ask_dollars": "0.4200",
            "yes_bid_size_fp": "500.00",
            "yes_ask_size_fp": "500.00",
            "volume_24h_fp": "120000.00",
            "open_interest_fp": "45000.00",
            # YES hype rising -> true fade buys NO (ask 0.59)
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.04,
            "oneWeekPriceChange": 0.06,
        }]
        msg, picks = scan_kalshi_signals(query="football", limit=5, min_confidence=65, user_id=777002)
        assert len(picks) == 1
        assert picks[0].market_id == "KXPREMIERLEAGUE-26DEC12ARSMCI-ARS"
        assert picks[0].side == "NO"
        assert "Fade: buying NO into rising YES hype" in picks[0].reason


class TestSeparatePolymarketPaperWallet:
    def test_default_wallet_starts_at_100_with_10_bet(self):
        settings = get_poly_settings(user_id=9001)
        assert settings["virtual_balance"] == 100.0
        assert settings["bet_size_usd"] == 10.0

    def test_set_bet_size_and_open_close_prediction(self):
        uid = 9002
        ok_bet, _ = set_poly_bet_size(20.0, user_id=uid)
        assert ok_bet is True
        assert get_poly_settings(user_id=uid)["bet_size_usd"] == 20.0

        sig = evaluate_polymarket_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None
        ok_open, open_msg, pos = open_poly_trade(sig, user_id=uid)
        assert ok_open is True
        assert pos is not None
        # Whole contracts only: stake is floored to an integer contract count
        assert pos.bet_size_usd == pytest.approx(19.64, abs=0.02)
        assert pos.bet_size_usd <= 20.0
        assert "KALSHI PAPER BET OPENED" in open_msg

        # Close manually at TP1 price -> verify profit added to $100 wallet
        ok_close, close_msg, closed = close_poly_trade("1", exit_price=sig.tp1, reason="MANUAL_CLOSE", user_id=uid)
        assert ok_close is True
        assert closed is not None
        assert closed.pnl_usd > 0
        new_bal = get_poly_settings(user_id=uid)["virtual_balance"]
        assert new_bal > 100.0

    @patch("bot.poly_paper_engine.send_telegram_message")
    @patch("bot.poly_paper_engine.get_live_share_price")
    def test_24_7_watcher_cashes_out_on_tp1_and_sl(self, mock_live_price, mock_send):
        uid = 9003
        reset_poly_wallet(100.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)

        sig = evaluate_polymarket_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None
        open_poly_trade(sig, user_id=uid)

        # Simulate live share price hitting TP1 while user is offline
        mock_live_price.return_value = (sig.tp1 + 0.02, False, None)
        alerts = check_open_poly_trades(user_id=uid)
        assert len(alerts) == 1
        assert "TP1 HIT" in alerts[0]
        assert get_poly_settings(user_id=uid)["open_positions_count"] == 0
        assert get_poly_settings(user_id=uid)["virtual_balance"] > 100.0

        # Verify daily summary report (/psummary) lists today's closed prediction, confidence, and profit
        sum_text, sum_kb = get_poly_daily_summary_report(user_id=uid)
        assert "KALSHI END-OF-DAY SUMMARY" in sum_text
        assert "Daily Realized PnL:" in sum_text
        assert f"Setup score: <code>{sig.confidence}/100</code>" in sum_text
        assert "Top Winning Predictions Today:" in sum_text
        assert "Bitcoin price on Dec 10, 2026" in sum_text
        assert sum_kb is not None

        # Simulate a second trade hitting SL where live price gapped way down to 0.02
        # -> honest exit at the observed (gapped) price, NOT forgiven at pos.sl
        open_poly_trade(sig, user_id=uid)
        mock_live_price.return_value = (0.02, False, None)
        sl_alerts = check_open_poly_trades(user_id=uid)
        assert len(sl_alerts) == 1
        assert "STOP LOSS HIT" in sl_alerts[0]
        closed_sl = _load_poly_store().get_user_state(uid).closed_trades[-1]
        assert closed_sl.exit_price == pytest.approx(0.02)
        assert closed_sl.exit_price < sig.sl

    @patch("bot.poly_paper_engine.send_telegram_message")
    @patch("bot.poly_paper_engine.get_live_share_price")
    def test_resolved_loss_preserves_zero_exit_price(self, mock_live_price, mock_send):
        uid = 9004
        reset_poly_wallet(100.0, user_id=uid)
        set_poly_bet_size(10.0, user_id=uid)

        sig = evaluate_polymarket_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None
        open_poly_trade(sig, user_id=uid)

        # Resolved loss against YES -> exit price MUST stay 0.00 (full -$10 loss, not breakeven)
        mock_live_price.return_value = (0.00, True, "NO")
        alerts = check_open_poly_trades(user_id=uid)
        assert len(alerts) == 1
        closed_loss = _load_poly_store().get_user_state(uid).closed_trades[-1]
        assert closed_loss.exit_reason == "RESOLVED_LOSS"
        assert closed_loss.exit_price == 0.00
        assert closed_loss.pnl_usd == pytest.approx(-10.0, abs=0.05)
        assert get_poly_settings(user_id=uid)["virtual_balance"] == pytest.approx(90.0, abs=0.05)



class TestThreeTierAccessControlAndMenus:
    def test_crypto_key_blocks_poly_and_vice_versa(self):
        # 1. Generate Crypto-only key
        c_key, _ = generate_key("30d", access_tier="crypto")
        redeem_key(1001, {"username": "crypto_sub"}, c_key)

        assert get_user_access_tier(1001) == "crypto"
        assert is_user_authorized(1001, required_tier="crypto")[0] is True
        assert is_user_authorized(1001, required_tier="poly")[0] is False

        # 2. Generate Prediction-only key
        p_key, _ = generate_key("30d", access_tier="poly")
        assert "VIP-POLY-" in p_key
        redeem_key(1002, {"username": "poly_sub"}, p_key)

        assert get_user_access_tier(1002) == "poly"
        assert is_user_authorized(1002, required_tier="poly")[0] is True
        assert is_user_authorized(1002, required_tier="crypto")[0] is False

        # 3. Generate Bundle (Both) key
        b_key, _ = generate_key("30d", access_tier="both")
        assert "VIP-BOTH-" in b_key
        redeem_key(1003, {"username": "bundle_sub"}, b_key)

        assert get_user_access_tier(1003) == "both"
        assert is_user_authorized(1003, required_tier="crypto")[0] is True
        assert is_user_authorized(1003, required_tier="poly")[0] is True

    def test_redeeming_second_tier_key_auto_upgrades_to_both(self):
        c_key, _ = generate_key("30d", access_tier="crypto")
        p_key, _ = generate_key("30d", access_tier="poly")

        redeem_key(2001, {"username": "upgrader"}, c_key)
        assert get_user_access_tier(2001) == "crypto"

        # Now user buys and redeems a Prediction key -> automatically becomes 'both'!
        redeem_key(2001, {"username": "upgrader"}, p_key)
        assert get_user_access_tier(2001) == "both"
        assert is_user_authorized(2001, required_tier="crypto")[0] is True
        assert is_user_authorized(2001, required_tier="poly")[0] is True

    @patch("bot.telegram_commands.send_telegram_message")
    def test_menu_command_shows_two_options_and_enforces_tier(self, mock_send):
        c_key, _ = generate_key("30d", access_tier="crypto")
        redeem_key(3001, {"username": "crypto_only_user"}, c_key)

        # Calling /menu shows both Crypto Menu and Prediction Menu buttons
        handle_message({"chat": {"id": 3001}, "from": {"id": 3001, "username": "crypto_only_user"}, "text": "/menu"})
        sent_text = mock_send.call_args[0][0]
        sent_kb = mock_send.call_args[1]["reply_markup"]["inline_keyboard"]
        assert "Crypto & Memecoin Menu" in sent_text
        assert "Prediction Market Menu" in sent_text
        assert sent_kb[0][0]["text"] == "📈 Crypto Menu"
        assert sent_kb[0][1]["text"] == "🔮 Prediction Menu"

        # Clicking Prediction Menu as a Crypto-only user is blocked!
        mock_send.reset_mock()
        handle_callback_query({
            "id": "cb1",
            "from": {"id": 3001, "username": "crypto_only_user"},
            "message": {"chat": {"id": 3001}},
            "data": "menu_poly",
        })
        locked_msg = mock_send.call_args[0][0]
        assert "Prediction Market Signals Locked" in locked_msg

    def test_close_poly_trade_displays_signal_confidence(self):
        from bot.polymarket_engine import PolymarketSignal
        from bot.poly_paper_engine import open_poly_trade, close_poly_trade

        sig = PolymarketSignal(
            market_id="m_conf_1",
            question="Will BTC break ATH?",
            category="Crypto",
            action="BUY YES",
            side="YES",
            confidence=84,
            entry_price=0.55,
            fair_price=0.68,
            edge_pct=13.0,
            tp1=0.72,
            tp2=0.85,
            sl=0.42,
            tp1_roi_pct=30.9,
            tp2_roi_pct=54.5,
            sl_roi_pct=-23.6,
            volume_24h=50000.0,
            liquidity=25000.0,
            reason="Strong volume",
        )
        ok, _, _ = open_poly_trade(sig, user_id=9090)
        assert ok is True
        ok_c, close_msg, _ = close_poly_trade("m_conf_1_YES", exit_price=0.72, reason="TP1_HIT", user_id=9090)
        assert ok_c is True
        assert "Setup score:" in close_msg
        assert "84/100" in close_msg

    def test_blocks_parlays_dead_books_long_dated_and_deduplicates_sports_and_btc(self):
        # 1. Dead/zero-liquidity book & multi-leg KXMVECROSS parlay must be rejected
        dead_prop = {
            "ticker": "KXNBAPTS-26DEC07-G19",
            "title": "Keyonte George: 20+ points",
            "status": "active",
            "yes_bid_dollars": "0.5700",
            "yes_ask_dollars": "0.5900",
            "volume_24h_fp": "6.00",
            "open_interest_fp": "5000.00",
        }
        assert evaluate_kalshi_market(dead_prop, check_crypto_live=False) is None

        parlay = dict(SAMPLE_MARKET_RAW, ticker="KXMVECROSSCATEGORY-S2026ABC-123")
        assert evaluate_kalshi_market(parlay, check_crypto_live=False) is None

        # Ultra-long-dated 2045 contract rejected by prop-firm horizon guard
        long_dated = dict(SAMPLE_MARKET_RAW, ticker="KXNEXTPM-45JAN01-ABC", close_time="2045-01-01T15:00:00Z")
        assert evaluate_kalshi_market(long_dated, check_crypto_live=False) is None

        # 2. Range bracket ("between" strike_type) must NOT get biased directional push when spot near edge
        from bot.polymarket_engine import _get_crypto_spot_bias, _CRYPTO_SPOT_CACHE
        _CRYPTO_SPOT_CACHE["BTC_USD"] = (10**12, ("bearish", 61662.0, 48.0, 1.4))
        side_rng, _ = _get_crypto_spot_bias("BTC price on Dec 10? ($60,000 to $62,000)", strike_type="between")
        assert side_rng is None

        # 3. Correlated sports game props (same DALSEA game) & same-day BTC brackets deduplicate cleanly
        # Sports fades: YES hype rising, NO ask in band, known near maturity
        nfl1 = dict(SAMPLE_MARKET_RAW, ticker="KXNFLTOTAL-26DEC07DALSEA-55", event_ticker="KXNFLTOTAL-26DEC07DALSEA", title="Over 54.5 points", yes_sub_title="Over 54.5", _event_category="Sports", strike_type="", expected_expiration_time=_iso_hours_from_now(12), close_time=_iso_hours_from_now(57), yes_bid_dollars="0.41", yes_ask_dollars="0.42", oneHourPriceChange=0.015, oneDayPriceChange=0.06, oneWeekPriceChange=0.11, volume_24h_fp="120000.0")
        nfl2 = dict(SAMPLE_MARKET_RAW, ticker="KXNFLSPREAD-26DEC07DALSEA-SEA7", event_ticker="KXNFLSPREAD-26DEC07DALSEA", title="Seattle wins by over 6.5 points", yes_sub_title="Seattle by 6.5+", _event_category="Sports", strike_type="", expected_expiration_time=_iso_hours_from_now(12), close_time=_iso_hours_from_now(57), yes_bid_dollars="0.43", yes_ask_dollars="0.44", oneHourPriceChange=0.015, oneDayPriceChange=0.06, oneWeekPriceChange=0.11, volume_24h_fp="95000.0")
        btc1 = dict(SAMPLE_MARKET_RAW, ticker="KXBTCD-26DEC0717-T60000", event_ticker="KXBTCD-26DEC0717", title="Bitcoin price on Dec 7, 2026?", yes_sub_title="$60,000 or above", yes_bid_dollars="0.55", yes_ask_dollars="0.56", volume_24h_fp="160000.0")
        btc2 = dict(SAMPLE_MARKET_RAW, ticker="KXBTCD-26DEC0717-T62000", event_ticker="KXBTCD-26DEC0717", title="Bitcoin price on Dec 7, 2026?", yes_sub_title="$62,000 or above", yes_bid_dollars="0.56", yes_ask_dollars="0.57", volume_24h_fp="150000.0")

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[nfl1, nfl2, btc1, btc2]):
            msg, picks = scan_kalshi_signals(limit=5, min_confidence=65, user_id=777009)
        assert len(picks) == 2
        assert "implied odds" in msg
        assert "not a win probability" in msg

    def test_kalshi_settlement_and_legacy_numeric_fallback(self):
        # Kalshi settled finalized market resolves accurately even when bid/ask resets to 0.00/1.00
        settled_resp = MagicMock()
        settled_resp.status_code = 200
        settled_resp.json.return_value = {
            "market": {
                "ticker": "KXBTCD-26DEC0717-T62000",
                "status": "finalized",
                "result": "no",
                "yes_bid_dollars": "0.0000",
                "yes_ask_dollars": "1.0000",
            }
        }
        with patch("bot.polymarket_engine.requests.get", return_value=settled_resp) as mock_get:
            p_yes, res_y, win_y = get_live_share_price("KXBTCD-26DEC0717-T62000", "YES")
            assert p_yes == 0.0 and res_y is True and win_y == "NO"
            assert "kalshi.com" in mock_get.call_args[0][0]

        # Older numeric Polymarket bet still resolves cleanly via legacy fallback
        legacy_resp = MagicMock()
        legacy_resp.status_code = 200
        legacy_resp.json.return_value = {
            "id": "550011",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.99", "0.01"]',
            "closed": True,
        }
        with patch("bot.polymarket_engine.requests.get", return_value=legacy_resp) as mock_get2:
            p_leg, res_leg, win_leg = get_live_share_price("550011", "YES")
            assert res_leg is True and win_leg == "YES" and p_leg == 0.99
            assert "gamma-api.polymarket.com" in mock_get2.call_args[0][0]

    def test_poly_weekly_summary_report_and_tier_routing(self):
        from bot.telegram_commands import get_poly_menu_keyboard

        uid = 9095
        reset_poly_wallet(100.0, user_id=uid)
        store = _load_poly_store()
        ustate = store.get_user_state(uid)
        ustate.closed_trades = [
            PolyClosedTrade(
                pos_id="old_8d", market_id="m0", question="Old market 8 days ago?", side="YES",
                entry_price=0.50, exit_price=1.00, bet_size_usd=500.0, shares=1000.0,
                pnl_usd=500.0, pnl_pct=100.0, exit_reason="RESOLVED_WIN",
                entry_time="2026-11-27 10:00 UTC", exit_time="2026-11-27 14:00 UTC",
                exit_date="2026-11-27", confidence=80,
            ),
            PolyClosedTrade(
                pos_id="d7_win", market_id="m1", question="Boundary Day 7 Winner?", side="YES",
                entry_price=0.50, exit_price=1.00, bet_size_usd=25.0, shares=50.0,
                pnl_usd=25.0, pnl_pct=100.0, exit_reason="RESOLVED_WIN",
                entry_time="2026-11-28 09:00 UTC", exit_time="2026-11-28 15:00 UTC",
                exit_date="2026-11-28", confidence=86,
            ),
            PolyClosedTrade(
                pos_id="d4_loss", market_id="m2", question="Midweek Loss Bet?", side="NO",
                entry_price=0.60, exit_price=0.40, bet_size_usd=30.0, shares=50.0,
                pnl_usd=-10.0, pnl_pct=-33.3, exit_reason="SL_HIT",
                entry_time="2026-11-30 11:00 UTC", exit_time="2026-11-30 18:00 UTC",
                exit_date="2026-11-30", confidence=78,
            ),
            PolyClosedTrade(
                pos_id="d0_win", market_id="m3", question="Today Winner Market?", side="YES",
                entry_price=0.55, exit_price=0.70, bet_size_usd=55.0, shares=100.0,
                pnl_usd=15.0, pnl_pct=27.3, exit_reason="TP1_HIT",
                entry_time="2026-12-04 08:00 UTC", exit_time="2026-12-04 12:00 UTC",
                exit_date="2026-12-04", confidence=84,
            ),
        ]

        text, kb = get_poly_weekly_summary_report(days=7, target_date="2026-12-04", user_id=uid)
        assert "KALSHI 7-DAY SUMMARY — PREDICTION TRADES" in text
        assert "Kalshi Prediction Markets Only (Separate from Crypto)" in text
        assert "2026-11-28 → 2026-12-04 (UTC)" in text
        assert "+$30.00" in text
        assert "Old market 8 days ago" not in text
        assert "500.00" not in text
        assert "Total Staked:" in text
        assert "YES vs NO Split:" in text
        assert "How Bets Settled:" in text
        assert "Prediction Day-by-Day PnL (Last 7 Days):" in text

        kb_callbacks = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
        assert "/psummary" in kb_callbacks
        assert "/pweekly" in kb_callbacks

        poly_menu_cbs = [btn["callback_data"] for row in get_poly_menu_keyboard()["inline_keyboard"] for btn in row]
        assert "/pweekly" in poly_menu_cbs

        # Provision poly-only tier user and verify /pweekly, /pred7d AND /weekly route to Polymarket 7-day summary (no Crypto switch button)
        poly_key, _ = generate_key("30d", access_tier="poly")
        redeem_ok, _ = redeem_key(uid, {"username": "poly_weekly_user"}, poly_key)
        assert redeem_ok is True
        assert get_user_access_tier(uid) == "poly"

        with patch("bot.poly_paper_engine.check_open_poly_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send:
            handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "poly_weekly_user"}, "text": "/pweekly"})
            assert "PREDICTION TRADES" in mock_send.call_args[0][0]
            poly_only_cbs = [btn["callback_data"] for row in mock_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
            assert "/weekly" not in poly_only_cbs
            mock_send.reset_mock()

            handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "poly_weekly_user"}, "text": "/pred7d"})
            assert "PREDICTION TRADES" in mock_send.call_args[0][0]
            mock_send.reset_mock()

            handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "poly_weekly_user"}, "text": "/weekly"})
            assert "PREDICTION TRADES" in mock_send.call_args[0][0]
            mock_send.reset_mock()

            handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "poly_weekly_user"}, "text": "/psummary 7d"})
            assert "PREDICTION TRADES" in mock_send.call_args[0][0]

        # Bundle/admin user sees Crypto cross-switch button on /pweekly
        from bot.access_control import ADMIN_CHAT_ID
        with patch("bot.poly_paper_engine.check_open_poly_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_admin_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/pweekly"})
            admin_poly_cbs = [btn["callback_data"] for row in mock_admin_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
            assert "/weekly" in admin_poly_cbs

        # Verify /kalshi scan button respects Telegram 64-byte callback_data limit even for huge tickers
        long_ticker = "KXNFLRECYDS-26DEC07DALSEA-SEAJSMITHNJIGBAEXTRAVERYVERYLONG12345"
        long_sig = KalshiSignal(
            market_id=long_ticker,
            question="Long ticker contract test?",
            category="Sports",
            action="BUY YES",
            side="YES",
            confidence=82,
            entry_price=0.58,
            fair_price=0.66,
            edge_pct=8.0,
            tp1=0.72,
            tp2=0.84,
            sl=0.45,
            tp1_roi_pct=24.1,
            tp2_roi_pct=44.8,
            sl_roi_pct=-22.4,
            volume_24h=50000.0,
            liquidity=25000.0,
            reason="Test",
            slug=long_ticker,
            event_title="Long Event",
        )
        with patch("bot.poly_paper_engine.check_open_poly_trades"), \
             patch("bot.polymarket_engine.scan_kalshi_signals_with_report",
                   return_value=("scan_msg", [long_sig],
                                 {"complete": True, "strict_count": 1, "returned_count": 1, "note": ""})), \
             patch("bot.telegram_commands.send_telegram_message") as mock_kalshi_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/kalshi"})
            k_kb = mock_kalshi_send.call_args_list[-1][1]["reply_markup"]["inline_keyboard"]
            assert len(k_kb[0][0]["callback_data"].encode("utf-8")) <= 64
            assert k_kb[0][0]["callback_data"] == "poly_enter:1"


class TestKalshiSignalTrapGuards:
    def test_rejects_flat_consensus_dead_zone_and_wide_spread(self):
        # Zero-momentum 55c favorite must NOT receive free points in default scans
        flat_leader = {
            "ticker": "KXCPI-26DEC-T0.2",
            "title": "CPI above 0.2%?",
            "_event_category": "Economics",
            "status": "active",
            "yes_bid_dollars": "0.5450",
            "yes_ask_dollars": "0.5550",
            "volume_24h_fp": "85000.00",
            "open_interest_fp": "25000.00",
            "oneHourPriceChange": 0.0,
            "oneDayPriceChange": 0.0,
            "oneWeekPriceChange": 0.0,
        }
        assert evaluate_kalshi_market(flat_leader, check_crypto_live=False) is None

        # Wide 5c spread rejected in strict mode even with momentum
        wide_book = dict(flat_leader, yes_bid_dollars="0.5250", yes_ask_dollars="0.5750", oneDayPriceChange=0.04)
        assert evaluate_kalshi_market(wide_book, check_crypto_live=False) is None

        # Tight 1c spread + real momentum leader passes cleanly
        good_leader = dict(flat_leader, oneDayPriceChange=0.03, oneWeekPriceChange=0.04)
        sig = evaluate_kalshi_market(good_leader, check_crypto_live=False)
        assert sig is not None and sig.side == "YES" and sig.confidence >= 70

    def test_blocks_sports_yes_retail_trap_allows_sports_no(self):
        # TRUE FADE: YES hype rising (0.58/0.59, +5c 24h) -> automated pick is
        # BUY NO at ask 0.42, never BUY YES. Explicit YES override still allowed.
        sports_yes = {
            "ticker": "KXNFLGAME-26DEC14KCBUF-KC",
            "event_ticker": "KXNFLGAME-26DEC14KCBUF",
            "_series_ticker": "KXNFLGAME",
            "_event_category": "Sports",
            "title": "Kansas City wins",
            "yes_sub_title": "Kansas City",
            "status": "active",
            "expected_expiration_time": _iso_hours_from_now(12),
            "close_time": _iso_hours_from_now(57),
            "yes_bid_dollars": "0.5800",
            "yes_ask_dollars": "0.5900",
            "yes_bid_size_fp": "500.00",
            "yes_ask_size_fp": "500.00",
            "volume_24h_fp": "120000.00",
            "open_interest_fp": "40000.00",
            "oneHourPriceChange": 0.015,
            "oneDayPriceChange": 0.05,
            "oneWeekPriceChange": 0.07,
        }
        sig_fade = evaluate_kalshi_market(sports_yes, check_crypto_live=False)
        assert sig_fade is not None and sig_fade.side == "NO"
        assert sig_fade.entry_price == pytest.approx(0.42)  # NO ask = 1 - yes_bid
        assert "Fade: buying NO into rising YES hype" in sig_fade.reason
        sig_yes_pref = evaluate_kalshi_market(sports_yes, check_crypto_live=False, preferred_side="YES")
        assert sig_yes_pref is not None and sig_yes_pref.side == "YES"

        # YES already collapsing (NO momentum chasing) is NOT a fade -> rejected
        sports_collapsed = dict(
            sports_yes,
            yes_bid_dollars="0.4100",
            yes_ask_dollars="0.4200",
            oneHourPriceChange=-0.015,
            oneDayPriceChange=-0.05,
            oneWeekPriceChange=-0.07,
        )
        assert evaluate_kalshi_market(sports_collapsed, check_crypto_live=False) is None

        # No momentum data at all -> no guessing, no fade
        sports_no_mom = {
            k: v for k, v in sports_yes.items()
            if k not in ("oneHourPriceChange", "oneDayPriceChange", "oneWeekPriceChange")
        }
        assert evaluate_kalshi_market(sports_no_mom, check_crypto_live=False) is None

        # Unknown maturity -> sports pick rejected
        sports_no_maturity = {
            k: v for k, v in sports_yes.items()
            if k not in ("expected_expiration_time", "close_time")
        }
        assert evaluate_kalshi_market(sports_no_maturity, check_crypto_live=False) is None

    def test_entertainment_novelty_excluded_by_default(self):
        rt_market = {
            "ticker": "KXRT-TOY-94",
            "title": "Toy Story 5 Rotten Tomatoes score above 94?",
            "status": "active",
            "yes_bid_dollars": "0.4500",
            "yes_ask_dollars": "0.4600",
            "volume_24h_fp": "45000.00",
            "open_interest_fp": "18000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.04,
            "oneWeekPriceChange": 0.05,
        }
        assert evaluate_kalshi_market(rt_market, check_crypto_live=False) is None
        sig_explicit = evaluate_kalshi_market(rt_market, check_crypto_live=False, allow_novelty=True)
        assert sig_explicit is not None and sig_explicit.category == "Entertainment"

    @patch("bot.poly_paper_engine.send_telegram_message")
    @patch("bot.poly_paper_engine.get_live_share_price")
    def test_macro_pre_close_exit_protects_before_announcement(self, mock_live_price, mock_send):
        import time as _time
        from datetime import datetime, timedelta, timezone
        from bot.polymarket_engine import PolymarketSignal

        soon_iso = (datetime.now(timezone.utc) + timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
        macro_raw = {
            "ticker": "KXCPI-26DEC-T0.2",
            "title": "Will CPI rise more than 0.2%?",
            "_event_category": "Economics",
            "close_time": soon_iso,
            "status": "active",
            "yes_bid_dollars": "0.5500",
            "yes_ask_dollars": "0.5600",
            "volume_24h_fp": "95000.00",
            "open_interest_fp": "30000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.03,
            "oneWeekPriceChange": 0.05,
        }
        sig = evaluate_kalshi_market(macro_raw, check_crypto_live=False)
        assert sig is not None
        assert sig.close_ts > _time.time()

        ok, _, pos = open_poly_trade(sig, user_id=777020)
        assert ok and pos is not None and pos.close_ts == sig.close_ts

        # Simulate market still open just inside 2h pre-release window -> PRE_CLOSE_EXIT closes cleanly
        mock_live_price.return_value = (0.585, False, None)
        alerts = check_open_poly_trades(user_id=777020)
        assert len(alerts) == 1
        assert "PRE-RELEASE EXIT" in alerts[0]
        from bot.poly_paper_engine import _load_poly_store
        state = _load_poly_store(force=True).get_user_state("777020")
        assert len(state.positions) == 0
        assert state.closed_trades[-1].exit_reason == "PRE_CLOSE_EXIT"

    def test_kalshi_canonical_event_urls_and_series_enrichment(self, monkeypatch):
        from bot.polymarket_engine import _kalshi_slugify

        assert _kalshi_slugify("S&P 500 range") == "sp-500-range"
        assert _kalshi_slugify("Men's College Basketball Game") == "mens-college-basketball-game"

        nfl_base = {
            "ticker": "KXNFLGAME-26DEC20ATLWAS-ATL",
            "event_ticker": "KXNFLGAME-26DEC20ATLWAS",
            "_series_ticker": "KXNFLGAME",
            "title": "Atlanta wins",
            "yes_sub_title": "Atlanta",
            "_event_title": "Atlanta vs Washington",
            "_event_category": "Sports",
            "status": "active",
            "expected_expiration_time": _iso_hours_from_now(12),
            "close_time": _iso_hours_from_now(57),
            "yes_bid_dollars": "0.4100",
            "yes_ask_dollars": "0.4200",
            "yes_bid_size_fp": "500.00",
            "yes_ask_size_fp": "500.00",
            "volume_24h_fp": "370628.00",
            "open_interest_fp": "374138.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.03,
            "oneWeekPriceChange": 0.04,
        }

        # Without _series_title, uses event_title slug and lowercase event_ticker (never -ATL suffix)
        sig_ev = evaluate_kalshi_market(nfl_base, check_crypto_live=False)
        assert sig_ev is not None
        assert sig_ev.url == "https://kalshi.com/markets/kxnflgame/atlanta-vs-washington/kxnflgame-26dec20atlwas"

        # With _series_title, uses canonical Kalshi series slug
        sig_ser = evaluate_kalshi_market({**nfl_base, "_series_title": "NFL Game"}, check_crypto_live=False)
        assert sig_ser is not None
        assert sig_ser.url == "https://kalshi.com/markets/kxnflgame/nfl-game/kxnflgame-26dec20atlwas"

        # Legacy numeric Polymarket bets preserve polymarket.com links
        legacy_sig = PolymarketSignal(
            market_id="550011",
            question="Will Fed cut rates?",
            category="Economics & Macro",
            action="BUY YES",
            side="YES",
            confidence=80,
            entry_price=0.60,
            fair_price=0.66,
            edge_pct=6.0,
            tp1=0.75,
            tp2=0.88,
            sl=0.46,
            tp1_roi_pct=25.0,
            tp2_roi_pct=46.7,
            sl_roi_pct=-23.3,
            volume_24h=100000.0,
            liquidity=50000.0,
            reason="Test",
            slug="fed-cut-rates",
        )
        assert legacy_sig.url == "https://polymarket.com/event/fed-cut-rates"

        # Cached pre-deploy payload (without new fields, with old slug=market_id) still repairs URL cleanly
        old_cached = PolymarketSignal(
            market_id="KXNFLGAME-26DEC20ATLWAS-ATL",
            question="Atlanta wins",
            category="Sports",
            action="BUY NO",
            side="NO",
            confidence=73,
            entry_price=0.695,
            fair_price=0.735,
            edge_pct=4.0,
            tp1=0.867,
            tp2=0.970,
            sl=0.545,
            tp1_roi_pct=24.7,
            tp2_roi_pct=39.6,
            sl_roi_pct=-21.6,
            volume_24h=370628.0,
            liquidity=374138.0,
            reason="Test",
            slug="KXNFLGAME-26DEC20ATLWAS-ATL",
            event_title="Atlanta vs Washington",
        )
        assert old_cached.url == "https://kalshi.com/markets/kxnflgame/atlanta-vs-washington/kxnflgame-26dec20atlwas"

        # scan_kalshi_signals enriches series_title concurrently and keeps distinct matchups separate
        nfl_game_2 = {
            **nfl_base,
            "ticker": "KXNFLGAME-26DEC26CININD-CIN",
            "event_ticker": "KXNFLGAME-26DEC26CININD",
            "title": "Cincinnati wins",
            "yes_sub_title": "Cincinnati",
            "_event_title": "Cincinnati vs Indianapolis",
        }
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        series_resp = MagicMock()
        series_resp.status_code = 200
        series_resp.json.return_value = {"series": {"ticker": "KXNFLGAME", "title": "NFL Game"}}

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[nfl_base, nfl_game_2]), \
             patch("bot.polymarket_engine.requests.get", return_value=series_resp):
            _msg, picks = scan_kalshi_signals(limit=5, min_confidence=65, user_id=777099, bet_size=10.0)
            assert len(picks) == 2
            assert {p.url for p in picks} == {
                "https://kalshi.com/markets/kxnflgame/nfl-game/kxnflgame-26dec20atlwas",
                "https://kalshi.com/markets/kxnflgame/nfl-game/kxnflgame-26dec26cinind",
            }

    def test_scan_10_slots_5_sports_plus_5_diversified(self):
        # 7 strict-quality sports fades across distinct leagues (factor cap 2/league)
        # + 7 strict-quality non-Sports across categories. No relaxed filler:
        # every fixture passes strict volume/OI/spread/momentum on its own.
        sports_markets = []
        league_specs = [
            ("KXNFLGAME", "BUF", "NE"), ("KXNBAGAME", "LAL", "BOS"),
            ("KXNHLGAME", "TOR", "WSH"), ("KXNCAAFGAME", "ALA", "UGA"),
            ("KXEUROLEAGUEGAME", "RMA", "BAR"), ("KXNCAAMBGAME", "DUK", "UNC"),
            ("KXNCAAWBGAME", "CON", "SCA"),
        ]
        for idx, (ser, t1, t2) in enumerate(league_specs):
            sports_markets.append({
                **SAMPLE_MARKET_RAW,
                "ticker": f"{ser}-26DEC2{idx}{t1}{t2}-{t1}",
                "event_ticker": f"{ser}-26DEC2{idx}{t1}{t2}",
                "_series_ticker": ser,
                "_event_category": "Sports",
                "_event_title": f"{t1} vs {t2}",
                "title": f"{t1} wins",
                "yes_sub_title": t1,
                "strike_type": "",
                "expected_expiration_time": _iso_hours_from_now(12),
                "close_time": _iso_hours_from_now(57),
                "yes_bid_dollars": "0.4100",
                "yes_ask_dollars": "0.4200",
                "yes_bid_size_fp": "500.0",
                "yes_ask_size_fp": "500.0",
                "volume_24h_fp": str(250000.0 - idx * 10000.0),
                "open_interest_fp": "120000.0",
                # YES hype rising -> fade BUY NO at ask 0.59
                "oneHourPriceChange": 0.015,
                "oneDayPriceChange": 0.05,
                "oneWeekPriceChange": 0.08,
            })

        diverse_specs = [
            ("KXBTCY-27JAN01-T90000", "KXBTCY-27JAN01", "Bitcoin price at the end of 2026", "$90,000 or above", "Crypto", 180000.0),
            ("KXETHY-27JAN01-T3500", "KXETHY-27JAN01", "Ethereum price at the end of 2026", "$3,500 or above", "Crypto", 160000.0),
            ("KXFEDDECISION-27JAN-C25", "KXFEDDECISION-27JAN", "Fed decision in Jan 2027?", "Cut 25bps", "Economics", 90000.0),
            ("KXGDP-27JAN28-05", "KXGDP-27JAN28", "US real GDP growth in Q4 2026?", "Above 0.5%", "Economics", 75000.0),
            ("KXSENATE-26NOV-REP", "KXSENATE-26NOV", "Control of U.S. Senate?", "Republican Party", "Politics", 120000.0),
            ("KXINXY-27JAN01-B7000", "KXINXY-27JAN01", "S&P 500 close price?", "Above 7000", "Financials", 80000.0),
            ("KXLLM1-27JAN-GPT", "KXLLM1-27JAN", "Top AI model on Dec 31?", "OpenAI", "Science and Technology", 65000.0),
        ]
        diverse_markets = []
        for tick, ev, ev_t, sub, cat, vol in diverse_specs:
            diverse_markets.append({
                "ticker": tick,
                "event_ticker": ev,
                "_series_ticker": tick.split("-", 1)[0],
                "_event_title": ev_t,
                "_event_category": cat,
                "title": f"Will {sub} happen in {ev_t}?",
                "yes_sub_title": sub,
                "status": "active",
                "yes_bid_dollars": "0.5600",
                "yes_ask_dollars": "0.5750",
                "yes_bid_size_fp": "100.0",
                "yes_ask_size_fp": "100.0",
                "volume_24h_fp": str(vol),
                "open_interest_fp": "50000.0",
                "oneHourPriceChange": 0.01,
                "oneDayPriceChange": 0.03,
                "oneWeekPriceChange": 0.05,
            })

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=sports_markets + diverse_markets):
            msg, picks, report = scan_kalshi_signals_with_report(
                query="", limit=10, min_confidence=65, user_id=777088, bet_size=10.0)

        assert len(picks) == 10
        assert report["complete"] is True
        assert report["returned_count"] == 10
        assert report["strict_count"] >= 10
        assert sum(1 for p in picks if p.category == "Sports") == 5
        assert all(p.category == "Sports" and p.side == "NO" for p in picks[:5])
        non_sports = picks[5:]
        assert len(non_sports) == 5
        non_sports_cats = [p.category for p in non_sports]
        assert len(set(non_sports_cats)) >= 4
        # Factor cap: no underlying appears more than twice
        from collections import Counter
        assert max(Counter(_factor_key(p) for p in picks).values()) <= 2
        assert "TOP 10 PICKS (5 Sports + 5 Diversified)" in msg
        assert "Search on Goat Funded:" in msg

    def test_goat_funded_naming_strips_markdown_and_filters_micro_series(self):
        gdp_raw = {
            "ticker": "KXGDP-27JAN28-05",
            "event_ticker": "KXGDP-27JAN28",
            "_event_title": "US real GDP growth in Q4 2026?",
            "_event_category": "Economics",
            "title": "Will **real GDP** increase by >0.5% in Q4 2026?",
            "yes_sub_title": "Above 0.5%",
            "strike_type": "greater",
            "status": "active",
            "yes_bid_dollars": "0.5600",
            "yes_ask_dollars": "0.5700",
            "volume_24h_fp": "45000.00",
            "open_interest_fp": "22000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.03,
            "oneWeekPriceChange": 0.04,
        }
        sig = evaluate_kalshi_market(gdp_raw, check_crypto_live=False)
        assert sig is not None
        assert sig.event_title == "US real GDP growth in Q4 2026?"
        assert sig.option_label == "Above 0.5%"
        rendered = sig.to_message(index=1, bet_size=10.0)
        assert "**" not in rendered
        assert "Search on Goat Funded:" in rendered
        assert "US real GDP growth in Q4 2026?" in rendered
        assert "<b>Option:</b> <code>Above 0.5%</code>" in rendered

        micro_15m = dict(SAMPLE_MARKET_RAW, ticker="KXBTC15M-26DEC16-T90000", event_ticker="KXBTC15M-26DEC16")
        weather_hi = dict(SAMPLE_MARKET_RAW, ticker="KXHIGHNY-26DEC17-T45", event_ticker="KXHIGHNY-26DEC17", title="High temp in NYC above 45?", _event_category="Climate and Weather")
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[micro_15m, weather_hi, gdp_raw]):
            _, default_picks = scan_kalshi_signals(query="", limit=10, min_confidence=65, user_id=777089)
        assert [p.market_id for p in default_picks] == ["KXGDP-27JAN28-05"]

        # Custom query does NOT bypass the Goat whitelist by default
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[weather_hi]):
            weather_msg, weather_picks = scan_kalshi_signals(query="weather", limit=10, min_confidence=65, user_id=777090)
        assert weather_picks == []

        # Explicit unverified search returns it, labelled not Goat-verified
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[weather_hi]):
            unverified_msg, unverified_picks, unverified_report = scan_kalshi_signals_with_report(
                query="weather", limit=10, min_confidence=65, user_id=777091, allow_unverified=True)
        assert [p.market_id for p in unverified_picks] == ["KXHIGHNY-26DEC17-T45"]
        assert unverified_picks[0].goat_verified is False
        assert "NOT GOAT-VERIFIED" in unverified_msg
        assert "Search on Goat Funded:" not in unverified_msg
        assert unverified_report["goat_verified"] is False

    def test_poly_handler_requests_10_picks_and_pairs_buttons(self):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.telegram_commands import handle_message
        fake_picks = []
        for i in range(1, 11):
            sig = evaluate_kalshi_market(dict(SAMPLE_MARKET_RAW, ticker=f"KXCPI-26DEC-{i}", event_ticker=f"KXCPI-26DEC-{i}"), check_crypto_live=False)
            fake_picks.append(sig)
        with patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.polymarket_engine.scan_kalshi_signals_with_report",
                   return_value=("🔮 Mock 10 Picks", fake_picks,
                                 {"complete": True, "strict_count": 10, "returned_count": 10, "note": ""})) as mock_scan:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/poly"})
            assert mock_scan.call_args[1]["limit"] == 10
            kb = mock_send.call_args_list[-1][1]["reply_markup"]["inline_keyboard"]
            # First 5 rows are 2 bet buttons each (10 total)
            assert sum(len(row) for row in kb[:5]) == 10
            assert all(len(row) == 2 for row in kb[:5])

    def test_live_feed_enforces_strict_108_goat_funded_series_whitelist(self):
        # Live Kalshi API rows (_live_kalshi_feed=True) outside Goat Funded's 108 series must be rejected
        non_gf_hourly_btc = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXBTCD-26DEC2117-T45999.99",
            "event_ticker": "KXBTCD-26DEC2117",
            "_series_ticker": "KXBTCD",
            "_live_kalshi_feed": True,
        }
        non_gf_halftime = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXPERFORMSUPERBOWL-27-ALI",
            "event_ticker": "KXPERFORMSUPERBOWL-27",
            "_series_ticker": "KXPERFORMSUPERBOWL",
            "_event_category": "Entertainment",
            "_live_kalshi_feed": True,
        }
        gf_verified_sb = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXSB-27-SF",
            "event_ticker": "KXSB-27",
            "_series_ticker": "KXSB",
            "_event_title": "Pro Football Champion",
            "_event_category": "Sports",
            "title": "Will San Francisco win Pro Football Champion?",
            "yes_sub_title": "San Francisco",
            "strike_type": "",
            "close_time": "2029-02-13T15:00:00Z",
            "yes_bid_dollars": "0.3150",
            "yes_ask_dollars": "0.3250",
            "oneHourPriceChange": -0.015,
            "oneDayPriceChange": -0.04,
            "oneWeekPriceChange": -0.06,
            "_live_kalshi_feed": True,
        }
        gf_verified_btc_mon = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXBTCMINMON-BTC-26DEC31-4000000",
            "event_ticker": "KXBTCMINMON-BTC-26DEC31",
            "_series_ticker": "KXBTCMINMON",
            "_event_title": "How low will BTC get in December?",
            "_event_category": "Crypto",
            "title": "How low will BTC get in December?",
            "yes_sub_title": "Below $40,000.00",
            "_live_kalshi_feed": True,
        }

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[
                 non_gf_hourly_btc, non_gf_halftime, gf_verified_sb, gf_verified_btc_mon
             ]):
            _, picks = scan_kalshi_signals(query="", limit=10, min_confidence=65, user_id=777095)

        returned_ids = {p.market_id for p in picks}
        assert "KXBTCD-26DEC2117-T45999.99" not in returned_ids
        assert "KXPERFORMSUPERBOWL-27-ALI" not in returned_ids
        # KXSB is whitelisted but a long-dated sports future: it cannot fill
        # the 1-day sports quota, and YES is falling so it is not a fade either.
        assert "KXSB-27-SF" not in returned_ids
        assert returned_ids == {"KXBTCMINMON-BTC-26DEC31-4000000"}

    def test_prioritizes_1day_maturity_and_blocks_multiday_unsynced_or_stale_games(self):
        from datetime import datetime, timedelta, timezone

        now_utc = datetime.now(timezone.utc)
        iso = lambda dt: dt.isoformat().replace("+00:00", "Z")

        # 1. Tonight's NBA game: expected_expiration_time in +9h, even though Kalshi pads close_time to +54h -> ACCEPTED & #1!
        tonight_nba = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXNBAGAME-26DEC21NYKCLE-NYK",
            "event_ticker": "KXNBAGAME-26DEC21NYKCLE",
            "_series_ticker": "KXNBAGAME",
            "_event_title": "New York vs Cleveland",
            "_event_category": "Sports",
            "title": "New York wins",
            "yes_sub_title": "New York",
            "strike_type": "",
            "expected_expiration_time": iso(now_utc + timedelta(hours=9)),
            "close_time": iso(now_utc + timedelta(hours=54)),
            "yes_bid_dollars": "0.4100",
            "yes_ask_dollars": "0.4200",
            "yes_bid_size_fp": "500.00",
            "yes_ask_size_fp": "500.00",
            "volume_24h_fp": "120000.00",
            "open_interest_fp": "65000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.03,
            "oneWeekPriceChange": 0.04,
            "_live_kalshi_feed": True,
        }

        # 2. 5-day-ahead NFL game (+110h expected_expiration_time) -> BLOCKED on live Goat Funded feed
        future_5d_nfl = {
            **tonight_nba,
            "ticker": "KXNFLGAME-26DEC26HOUPHI-HOU",
            "event_ticker": "KXNFLGAME-26DEC26HOUPHI",
            "_series_ticker": "KXNFLGAME",
            "_event_title": "Houston vs Philadelphia",
            "expected_expiration_time": iso(now_utc + timedelta(hours=110)),
            "close_time": iso(now_utc + timedelta(hours=155)),
        }

        # 3. Already-finished game (-10h expected_expiration_time, +35h delayed close_time) -> REJECTED
        stale_finished_game = {
            **tonight_nba,
            "ticker": "KXSWISSLEAGUEGAME-26DEC19FCBFCZ-FCB",
            "event_ticker": "KXSWISSLEAGUEGAME-26DEC19FCBFCZ",
            "_series_ticker": "KXSWISSLEAGUEGAME",
            "_event_title": "Basel vs Zurich",
            "expected_expiration_time": iso(now_utc - timedelta(hours=10)),
            "close_time": iso(now_utc + timedelta(hours=35)),
        }

        # 3b. Already-started in-play game (+2.2h expected_expiration_time -> kickoff already passed & hidden on Goat Funded) -> REJECTED
        in_play_started_nhl = {
            **tonight_nba,
            "ticker": "KXNHLGAME-26DEC21WSHTOR-TOR",
            "event_ticker": "KXNHLGAME-26DEC21WSHTOR",
            "_series_ticker": "KXNHLGAME",
            "_event_title": "Washington vs Toronto",
            "expected_expiration_time": iso(now_utc + timedelta(hours=2, minutes=15)),
            "close_time": iso(now_utc + timedelta(hours=47, minutes=15)),
        }

        # 4. 25-day verified Sports division future with higher volume/momentum -> must rank BEHIND tonight's 1-day game
        division_future_25d = {
            **tonight_nba,
            "ticker": "KXNFLAFCWEST-26-DEN",
            "event_ticker": "KXNFLAFCWEST-26",
            "_series_ticker": "KXNFLAFCWEST",
            "_event_title": "AFC West Division Winner",
            "title": "Will Denver win the AFC West?",
            "yes_sub_title": "Denver",
            "expected_expiration_time": iso(now_utc + timedelta(days=25)),
            "close_time": iso(now_utc + timedelta(days=40)),
            "volume_24h_fp": "450000.00",
            "oneDayPriceChange": 0.07,
            "oneWeekPriceChange": 0.10,
        }

        # 5. Short-term (10d) vs 1-year (375d) S&P 500 Non-Sports: 10d MUST rank ahead of 375d
        sp500_10d = {
            **SAMPLE_MARKET_RAW,
            "ticker": "KXINXY-26DEC31H1600-B6900",
            "event_ticker": "KXINXY-26DEC31H1600",
            "_series_ticker": "KXINXY",
            "_event_title": "S&P close price end of 2026?",
            "_event_category": "Financials",
            "title": "S&P close price end of 2026?",
            "yes_sub_title": "6,800 to 6,999.99",
            "expected_expiration_time": iso(now_utc + timedelta(days=10)),
            "close_time": iso(now_utc + timedelta(days=10)),
            "yes_bid_dollars": "0.5500",
            "yes_ask_dollars": "0.5600",
            "volume_24h_fp": "45000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.025,
            "oneWeekPriceChange": 0.04,
            "_live_kalshi_feed": True,
        }
        sp500_375d = {
            **sp500_10d,
            "ticker": "KXINXY-27DEC31H1600-B7500",
            "event_ticker": "KXINXY-27DEC31H1600",
            "_event_title": "S&P 2027 year end price range",
            "expected_expiration_time": iso(now_utc + timedelta(days=375)),
            "close_time": iso(now_utc + timedelta(days=375)),
            "volume_24h_fp": "45000.00",
            "oneDayPriceChange": 0.02,
            "oneWeekPriceChange": 0.03,
        }

        # 6. Cheap 25c NO longshot trap (yes=0.75, Sports only allows NO=0.25 < 38c floor) -> REJECTED even in relaxed scan
        cheap_25c_longshot = {
            **division_future_25d,
            "ticker": "KXPREMIERLEAGUE-26-ARS",
            "event_ticker": "KXPREMIERLEAGUE-26",
            "_series_ticker": "KXPREMIERLEAGUE",
            "_event_title": "English Premier League Winner",
            "yes_bid_dollars": "0.7450",
            "yes_ask_dollars": "0.7550",
        }

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=[
                 future_5d_nfl, stale_finished_game, in_play_started_nhl, division_future_25d,
                 tonight_nba, sp500_375d, sp500_10d, cheap_25c_longshot,
             ]):
            msg, picks = scan_kalshi_signals(query="", limit=10, min_confidence=70, user_id=777096)

        pick_ids = [p.market_id for p in picks]
        assert "KXNFLGAME-26DEC26HOUPHI-HOU" not in pick_ids
        assert "KXSWISSLEAGUEGAME-26DEC19FCBFCZ-FCB" not in pick_ids
        assert "KXNHLGAME-26DEC21WSHTOR-TOR" not in pick_ids
        assert "KXPREMIERLEAGUE-26-ARS" not in pick_ids
        # 1-day NBA fade is the sports pick; 25-day division future is excluded
        # entirely (sports futures cannot fill the 1-day sports quota)
        assert pick_ids[0] == "KXNBAGAME-26DEC21NYKCLE-NYK"
        assert "KXNFLAFCWEST-26-DEN" not in pick_ids
        # Higher-quality 10-day S&P 500 ranks ahead of weaker 375-day S&P 500
        # (setup score primary; maturity is only a tiebreak)
        assert pick_ids.index("KXINXY-26DEC31H1600-B6900") < pick_ids.index("KXINXY-27DEC31H1600-B7500")
        assert "1-Day Fast Pick" in msg
        assert "🏀 NBA · Mon, Dec 21" in msg

    def test_poly_monthly_summary_report_volume_contracts_and_tier_routing(self):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.poly_paper_engine import get_poly_monthly_summary_report
        from bot.telegram_commands import get_poly_menu_keyboard

        uid = 9098
        reset_poly_wallet(100.0, user_id=uid)
        store = _load_poly_store()
        ustate = store.get_user_state(uid)
        ustate.closed_trades = [
            # 36 days old -> excluded from 30-day rolling window ending 2026-12-21
            PolyClosedTrade(
                pos_id="old_36d", market_id="m_old", question="Old Election 36d Ago?", side="YES",
                entry_price=0.50, exit_price=1.00, bet_size_usd=900.0, shares=1800.0,
                pnl_usd=900.0, pnl_pct=100.0, exit_reason="RESOLVED_WIN",
                entry_time="2026-11-15 10:00 UTC", exit_time="2026-11-15 14:00 UTC",
                exit_date="2026-11-15", confidence=80,
            ),
            # Nov 26 win: buy=$20, shares=40 @ 0.50 -> exit @ 0.80 ($32 exit) -> tx_vol=$52, pnl=+$12
            PolyClosedTrade(
                pos_id="nov_win", market_id="m_nov", question="Nov 26 NBA Game?", side="NO",
                entry_price=0.50, exit_price=0.80, bet_size_usd=20.0, shares=40.0,
                pnl_usd=12.0, pnl_pct=60.0, exit_reason="TP1_HIT",
                entry_time="2026-11-26 18:00 UTC", exit_time="2026-11-26 22:00 UTC",
                exit_date="2026-11-26", confidence=85,
            ),
            # Dec 09 loss: buy=$25, shares=50 @ 0.50 -> exit @ 0.30 ($15 exit) -> tx_vol=$40, pnl=-$10
            PolyClosedTrade(
                pos_id="dec_loss", market_id="m_dec1", question="Dec 9 NHL Matchup?", side="NO",
                entry_price=0.50, exit_price=0.30, bet_size_usd=25.0, shares=50.0,
                pnl_usd=-10.0, pnl_pct=-40.0, exit_reason="SL_HIT",
                entry_time="2026-12-09 19:00 UTC", exit_time="2026-12-09 23:00 UTC",
                exit_date="2026-12-09", confidence=76,
            ),
            # Dec 21 win: buy=$30, shares=50 @ 0.60 -> exit @ 1.00 ($50 exit) -> tx_vol=$80, pnl=+$20
            PolyClosedTrade(
                pos_id="dec_win", market_id="m_dec2", question="Dec 21 NBA Matchup?", side="NO",
                entry_price=0.60, exit_price=1.00, bet_size_usd=30.0, shares=50.0,
                pnl_usd=20.0, pnl_pct=66.7, exit_reason="RESOLVED_WIN",
                entry_time="2026-12-21 19:00 UTC", exit_time="2026-12-21 22:00 UTC",
                exit_date="2026-12-21", confidence=88,
            ),
        ]

        # 1. Rolling 30-day report (2026-11-22 -> 2026-12-21):
        # Net PnL = +12 - 10 + 20 = +$22.00 | Gross Profit = +$32.00 | Gross Loss = -$10.00
        # Staked = 20 + 25 + 30 = $75.00 | Tx Volume = 52 + 40 + 80 = $172.00 | Contracts = 140.0
        text, kb = get_poly_monthly_summary_report(days=30, target_date="2026-12-21", user_id=uid)
        assert "KALSHI MONTHLY (30-DAY) SUMMARY — PREDICTION VOLUME &amp; PNL" in text
        assert "Separate from Crypto" in text
        assert "2026-11-22 → 2026-12-21 (UTC)" in text
        assert "900.00" not in text
        assert "+$22.00" in text
        assert "+$32.00" in text
        assert "-$10.00" in text
        assert "$172.00" in text
        assert "$75.00" in text
        assert "140</code> contracts" in text
        assert "Prediction Week-by-Week Volume &amp; PnL:" in text

        # 2. Calendar month 2026-12 excludes Nov 26 bet -> Net PnL = +$10.00, Tx Vol = $120.00, Contracts = 100.0
        dec_text, _ = get_poly_monthly_summary_report(target_date="2026-12", user_id=uid)
        assert "DECEMBER 2026" in dec_text
        assert "+$10.00" in dec_text
        assert "$120.00" in dec_text
        assert "100</code> contracts" in dec_text

        poly_menu_cbs = [btn["callback_data"] for row in get_poly_menu_keyboard()["inline_keyboard"] for btn in row]
        assert "/pmonthly" in poly_menu_cbs

        # Poly-only subscriber typing /pmonthly, /kmonthly, OR /monthly gets Kalshi Monthly report without Crypto cross-switch
        poly_key, _ = generate_key("30d", access_tier="poly")
        redeem_key(uid, {"username": "poly_monthly_user"}, poly_key)
        with patch("bot.poly_paper_engine.check_open_poly_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send:
            for cmd_in in ("/pmonthly", "/kmonthly", "/psummary 30d", "/monthly"):
                handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "poly_monthly_user"}, "text": cmd_in})
                assert "PREDICTION VOLUME &amp; PNL" in mock_send.call_args[0][0]
                cbs = [btn["callback_data"] for row in mock_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
                assert "/monthly" not in cbs
                mock_send.reset_mock()

        # Admin/Bundle user gets Crypto Monthly cross-switch button on /pmonthly
        with patch("bot.poly_paper_engine.check_open_poly_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_admin_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/pmonthly"})
            admin_cbs = [btn["callback_data"] for row in mock_admin_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
            assert "/monthly" in admin_cbs









class TestHonestKalshiAuditFixes:
    """Audit 2026-12-24: honest pricing, strict-only scans, true fades, fresh cache."""

    def _strict_market(self, ticker, series, title="Will it happen?", category="Economics", **over):
        m = {
            "ticker": ticker,
            "event_ticker": ticker.rsplit("-", 1)[0],
            "_series_ticker": series,
            "_event_title": title,
            "_event_category": category,
            "title": title,
            "yes_sub_title": "",
            "status": "active",
            "yes_bid_dollars": "0.5500",
            "yes_ask_dollars": "0.5600",
            "yes_bid_size_fp": "500.0",
            "yes_ask_size_fp": "500.0",
            "volume_24h_fp": "90000.00",
            "open_interest_fp": "50000.00",
            "oneHourPriceChange": 0.01,
            "oneDayPriceChange": 0.03,
            "oneWeekPriceChange": 0.05,
        }
        m.update(over)
        return m

    def test_ask_side_depth_volume_and_quote_age_guards(self):
        base = self._strict_market("KXFED-27JAN-C25", "KXFED", title="Fed cut?")
        assert evaluate_kalshi_market(base, check_crypto_live=False) is not None

        # Ask-side depth under 10 contracts on the tradeable side -> rejected
        thin_ask = dict(base, yes_ask_size_fp="3.0", yes_bid_size_fp="900.0")
        sig = evaluate_kalshi_market(thin_ask, check_crypto_live=False)
        assert sig is None or sig.side != "YES"

        # volume_24h == 0 must not fall through to lifetime volume
        zero_24h = dict(base, volume_24h_fp="0", volume_fp="9999999")
        assert evaluate_kalshi_market(zero_24h, check_crypto_live=False) is None
        lifetime_only = {k: v for k, v in base.items() if k != "volume_24h_fp"}
        lifetime_only["volume_fp"] = "9999999"
        assert evaluate_kalshi_market(lifetime_only, check_crypto_live=False) is None

        # Stale quote timestamp -> rejected; fresh quote -> accepted
        stale = dict(base, quote_time=_iso_hours_from_now(-1))
        assert evaluate_kalshi_market(stale, check_crypto_live=False) is None
        fresh = dict(base, quote_time=_iso_hours_from_now(0))
        assert evaluate_kalshi_market(fresh, check_crypto_live=False) is not None

        # allow_relaxed is ignored: wide spread / low volume stay rejected
        wide = dict(base, yes_bid_dollars="0.5200", yes_ask_dollars="0.5750")
        assert evaluate_kalshi_market(wide, check_crypto_live=False, allow_relaxed=True) is None
        low_vol = dict(base, volume_24h_fp="500")
        assert evaluate_kalshi_market(low_vol, check_crypto_live=False, allow_relaxed=True) is None

        # preferred_side does not bypass spread or expiry checks
        assert evaluate_kalshi_market(wide, check_crypto_live=False, preferred_side="YES") is None
        expiring = dict(base, expected_expiration_time=_iso_hours_from_now(0.25),
                        close_time=_iso_hours_from_now(0.25))
        assert evaluate_kalshi_market(expiring, check_crypto_live=False, preferred_side="YES") is None

    def test_strict_only_scan_returns_fewer_picks_with_report(self):
        strict1 = self._strict_market("KXFED-27JAN-C25", "KXFED", title="Fed cut?")
        strict2 = self._strict_market("KXCPIYOY-27JAN-T3", "KXCPIYOY", title="CPI above 3%?")
        relaxed_only = self._strict_market(
            "KXGDP-27JAN-05", "KXGDP", title="GDP growth?",
            volume_24h_fp="400", open_interest_fp="400")
        novelty = self._strict_market(
            "KXOSCARPIC-27MAR-HAM", "KXOSCARPIC", title="Best Picture Oscar winner?",
            category="Entertainment")
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets",
                   return_value=[strict1, strict2, relaxed_only, novelty]):
            msg, picks, report = scan_kalshi_signals_with_report(
                query="", limit=10, min_confidence=65, user_id=777201)
        assert len(picks) == 2  # fewer than 10 is fine; no silent relaxation
        assert report["strict_count"] == 2
        assert report["returned_count"] == 2
        assert report["complete"] is True
        assert "not relaxed" in report["note"]
        assert "not relaxed" in msg

    def test_partial_scan_report_surfaces_failed_series(self):
        strict1 = self._strict_market("KXFED-27JAN-C25", "KXFED", title="Fed cut?")

        def fake_fetch(limit=100, query="", allow_unverified=False, report=None):
            if report is not None:
                report["failed_series"] = ["KXNBAGAME"]
                report["complete"] = False
            return [strict1]

        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", side_effect=fake_fetch):
            msg, picks, report = scan_kalshi_signals_with_report(
                query="", limit=10, min_confidence=65, user_id=777202)
        assert len(picks) == 1
        assert report["complete"] is False
        assert report["failed_series"] == ["KXNBAGAME"]
        assert "KXNBAGAME" in report["failed"]
        assert "Partial scan" in report["note"]
        assert "Partial scan" in msg

    def test_fetch_failure_recorded_and_cursor_pagination(self):
        from bot.polymarket_engine import _fetch_kalshi_series_events

        fail_resp = MagicMock(status_code=500)
        fail_resp.json.return_value = {}
        report = {"complete": True, "failed_series": [], "failed_categories": []}
        with patch("bot.polymarket_engine.requests.get", return_value=fail_resp):
            out = _fetch_kalshi_series_events("KXNBAGAME", limit=50, report=report)
        assert out == []
        assert report["complete"] is False
        assert report["failed_series"] == ["KXNBAGAME"]

        def page(ticker, cursor):
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "cursor": cursor,
                "events": [{
                    "title": "Game", "category": "Sports", "series_ticker": "KXNBAGAME",
                    "markets": [{"ticker": ticker, "event_ticker": "KXNBAGAME-1"}],
                }],
            }
            return resp

        report2 = {"complete": True, "failed_series": [], "failed_categories": []}
        with patch("bot.polymarket_engine.requests.get",
                   side_effect=[page("KXNBAGAME-1-A", "cur2"), page("KXNBAGAME-1-B", "")]) as mock_get:
            out = _fetch_kalshi_series_events("KXNBAGAME", limit=50, report=report2)
        assert [m["ticker"] for m in out] == ["KXNBAGAME-1-A", "KXNBAGAME-1-B"]
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[1][1]["params"]["cursor"] == "cur2"
        assert report2["complete"] is True

    def test_stale_cache_rejected_and_no_global_fallback_for_named_user(self):
        import time as _time
        sig = evaluate_kalshi_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None and sig.signal_ts > 0

        # Fresh global list serves user_id=None, but NEVER a named user
        _RECENT_SIGNALS_BY_USER["global"] = [sig]
        assert get_cached_signal(None, "1").market_id == sig.market_id
        assert get_cached_signal(424242, "1") is None

        # Named user's own fresh list works; after 15 min it is stale
        _RECENT_SIGNALS_BY_USER["424242"] = [sig]
        assert get_cached_signal(424242, "1").market_id == sig.market_id
        from dataclasses import replace as _replace
        stale_sig = _replace(sig, signal_ts=_time.time() - 901)
        _RECENT_SIGNALS_BY_USER["424242"] = [stale_sig]
        _SIGNALS_TS_BY_MARKET_ID[sig.market_id] = _time.time() - 901
        assert get_cached_signal(424242, "1") is None

        # Missing timestamp is treated as stale
        legacy_sig = _replace(sig, signal_ts=0.0)
        _RECENT_SIGNALS_BY_USER["424242"] = [legacy_sig]
        _SIGNALS_TS_BY_MARKET_ID.pop(sig.market_id, None)
        assert get_cached_signal(424242, "1") is None

    def test_factor_cap_limits_same_underlying(self):
        markets = [
            self._strict_market(f"KXBTCY-27JAN-T{i}", "KXBTCY",
                                title=f"Bitcoin above ${90 + i}k?", category="Crypto",
                                event_ticker=f"KXBTCY-27JAN{i}")
            for i in range(5)
        ]
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets", return_value=markets):
            _msg, picks, report = scan_kalshi_signals_with_report(
                query="", limit=10, min_confidence=65, user_id=777203)
        assert report["strict_count"] == 5
        assert len(picks) == 2  # max 2 per correlation factor (CRYPTO:BTC)
        assert {_factor_key(p) for p in picks} == {"CRYPTO:BTC"}

    def test_category_word_boundaries(self):
        assert _detect_category("Whether the solution works?", {}) != "Crypto"
        assert _detect_category("Will ETH rise this week?", {}) == "Crypto"
        assert _detect_category("Will SOL flip resistance?", {}) == "Crypto"
        assert _detect_category("A solvent bank wins approval", {}) != "Crypto"

    def test_fetch_kalshi_quote_and_live_price_is_bid(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"market": {
            "ticker": "KXFED-27JAN-C25", "status": "active", "result": "",
            "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4400",
            "no_bid_dollars": "0.5500", "no_ask_dollars": "0.5900",
            "yes_bid_size_fp": "100", "yes_ask_size_fp": "80",
        }}
        with patch("bot.polymarket_engine.requests.get", return_value=resp):
            quote = fetch_kalshi_quote("KXFED-27JAN-C25")
            assert quote is not None
            assert quote["yes_bid"] == pytest.approx(0.40)
            assert quote["yes_ask"] == pytest.approx(0.44)
            assert quote["no_bid"] == pytest.approx(0.55)
            assert quote["no_ask"] == pytest.approx(0.59)
            assert quote["spread"] == pytest.approx(0.04)
            assert quote["ticker"] == "KXFED-27JAN-C25"
            # Held-side exit price is the BID, not the midpoint (0.42 / 0.57)
            assert get_live_share_price("KXFED-27JAN-C25", "YES")[0] == pytest.approx(0.40)
            assert get_live_share_price("KXFED-27JAN-C25", "NO")[0] == pytest.approx(0.55)

    def test_ranking_quality_before_maturity(self):
        # Long-dated but much stronger setup outranks short-dated weaker one
        strong_long = self._strict_market(
            "KXFED-27DEC-C25", "KXFED", title="Fed cut by Dec?",
            expected_expiration_time=_iso_hours_from_now(24 * 300),
            close_time=_iso_hours_from_now(24 * 300),
            volume_24h_fp="400000", oneDayPriceChange=0.06, oneWeekPriceChange=0.09)
        weak_short = self._strict_market(
            "KXCPIYOY-27JAN-T3", "KXCPIYOY", title="CPI above 3%?",
            expected_expiration_time=_iso_hours_from_now(24),
            close_time=_iso_hours_from_now(24),
            volume_24h_fp="20000", oneDayPriceChange=0.016, oneWeekPriceChange=0.026)
        with patch("bot.polymarket_engine._enrich_candidates_with_candles"), \
             patch("bot.polymarket_engine.fetch_raw_kalshi_markets",
                   return_value=[weak_short, strong_long]):
            _msg, picks = scan_kalshi_signals(limit=5, min_confidence=65, user_id=777204)
        assert [p.market_id for p in picks] == ["KXFED-27DEC-C25", "KXCPIYOY-27JAN-T3"]
        assert picks[0].confidence > picks[1].confidence

    def test_fade_rejected_when_no_ask_already_expensive(self):
        # YES already at 0.70 after rising: NO ask 0.30 is below the 38c floor
        sports = self._strict_market(
            "KXNFLGAME-26DEC14KCBUF-KC", "KXNFLGAME", title="Kansas City wins",
            category="Sports",
            expected_expiration_time=_iso_hours_from_now(12),
            close_time=_iso_hours_from_now(57),
            yes_bid_dollars="0.7000", yes_ask_dollars="0.7100",
            oneDayPriceChange=0.08, oneWeekPriceChange=0.10)
        sports["yes_sub_title"] = "Kansas City"
        assert evaluate_kalshi_market(sports, check_crypto_live=False) is None
