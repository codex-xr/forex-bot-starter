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
    evaluate_polymarket_market,
    scan_polymarket_signals,
    get_cached_signal,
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


SAMPLE_MARKET_RAW = {
    "id": "550011",
    "question": "Will Bitcoin reach $100,000 this month?",
    "category": "Crypto",
    "outcomes": '["Yes", "No"]',
    "outcomePrices": '["0.38", "0.62"]',
    "volume24hr": 185000.0,
    "liquidityNum": 62000.0,
    "oneDayPriceChange": 0.06,
    "oneWeekPriceChange": 0.11,
    "bestBid": 0.375,
    "bestAsk": 0.385,
    "active": True,
    "closed": False,
    "acceptingOrders": True,
    "slug": "will-bitcoin-reach-100000",
}


class TestPolymarketSignalEngine:
    def test_evaluate_market_includes_confidence_pct_and_targets(self):
        sig = evaluate_polymarket_market(SAMPLE_MARKET_RAW, check_crypto_live=False)
        assert sig is not None
        assert 70 <= sig.confidence <= 95
        assert sig.action in ("BUY YES", "BUY NO")
        assert 0.38 <= sig.entry_price <= 0.82
        assert sig.tp1 > sig.entry_price
        assert sig.tp2 > sig.tp1
        assert sig.sl < sig.entry_price
        assert sig.tp1_roi_pct > 0
        assert sig.sl_roi_pct < 0

        msg = sig.to_message(index=1, bet_size=10.0)
        assert f"{sig.confidence}%</code> CONFIDENCE" in msg
        assert "TP 1 (Cash-Out):" in msg
        assert "Stop Loss:" in msg

    @patch("bot.polymarket_engine.fetch_raw_polymarket_markets")
    def test_scan_returns_top_5_sorted_by_confidence(self, mock_fetch):
        markets = []
        for i in range(8):
            m = dict(SAMPLE_MARKET_RAW)
            m["id"] = str(600000 + i)
            m["question"] = f"Will Event #{i} happen by Friday?"
            m["slug"] = f"will-event-{i}-happen"
            m["volume24hr"] = 25000.0 * (i + 1)
            markets.append(m)
        mock_fetch.return_value = markets

        msg, picks = scan_polymarket_signals(limit=5, min_confidence=65, user_id=777001, bet_size=10.0)
        assert len(picks) == 5
        assert "TOP 5 HIGH-EDGE PICKS" in msg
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

    @patch("bot.polymarket_engine.fetch_raw_polymarket_markets")
    def test_football_alias_matches_soccer_without_literal_word(self, mock_fetch):
        mock_fetch.return_value = [{
            "id": "880011",
            "question": "Will Arsenal win on 2026-11-22?",
            "category": "Sports",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.61", "0.39"]',
            "volume24hr": 120000.0,
            "liquidityNum": 45000.0,
            "oneDayPriceChange": 0.04,
            "oneWeekPriceChange": 0.06,
            "bestBid": 0.605,
            "bestAsk": 0.615,
            "active": True,
            "closed": False,
            "acceptingOrders": True,
            "slug": "epl-ars-match",
        }]
        msg, picks = scan_polymarket_signals(query="football", limit=5, min_confidence=65, user_id=777002)
        assert len(picks) == 1
        assert picks[0].market_id == "880011"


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
        assert pos.bet_size_usd == 20.0
        assert "POLYMARKET PAPER BET OPENED" in open_msg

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
        assert "POLYMARKET END-OF-DAY SUMMARY" in sum_text
        assert "Daily Realized PnL:" in sum_text
        assert f"Conf: <code>{sig.confidence}%</code>" in sum_text
        assert "Top Winning Predictions Today:" in sum_text
        assert "Will Bitcoin reach $100,000" in sum_text
        assert sum_kb is not None

        # Simulate a second trade hitting SL where live price gapped way down to 0.02 -> must exit at pos.sl!
        open_poly_trade(sig, user_id=uid)
        mock_live_price.return_value = (0.02, False, None)
        sl_alerts = check_open_poly_trades(user_id=uid)
        assert len(sl_alerts) == 1
        assert "STOP LOSS HIT" in sl_alerts[0]
        closed_sl = _load_poly_store().get_user_state(uid).closed_trades[-1]
        assert closed_sl.exit_price == sig.sl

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
        assert "Signal Confidence:" in close_msg
        assert "84%" in close_msg

    def test_blocks_dead_submarkets_and_deduplicates_ornn_and_crypto_brackets(self):
        # 1. Dead NBA player prop with $6 24h volume (or None 24h volume + huge lifetime vol) must be rejected
        dead_prop = {
            "id": "990001",
            "question": "Keyonte George: Points O/U 19.5",
            "category": "Sports",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.58", "0.42"]',
            "volume24hr": 6.0,
            "volumeNum": 50000.0,
            "liquidityNum": 5000.0,
            "bestBid": 0.57,
            "bestAsk": 0.59,
            "active": True,
            "closed": False,
            "acceptingOrders": True,
            "slug": "nba-prop-dead",
        }
        assert evaluate_polymarket_market(dead_prop, check_crypto_live=False) is None

        dead_none_24h = dict(dead_prop, id="990002", volume24hr=None)
        assert evaluate_polymarket_market(dead_none_24h, check_crypto_live=False) is None

        # 2. Range bracket "between $60,000 and $62,000" must NOT get bullish bias when BTC is near edge
        from bot.polymarket_engine import _get_crypto_spot_bias, _CRYPTO_SPOT_CACHE
        _CRYPTO_SPOT_CACHE["BTC_USD"] = (10**12, ("bearish", 61662.0, 48.0, 1.4))
        side_rng, _ = _get_crypto_spot_bias("Will the price of Bitcoin be between $60,000 and $62,000 on November 27?")
        assert side_rng is None

        # 3. Topic family deduplication collapses duplicate Ornn contracts & same-day BTC brackets
        ornn1 = dict(SAMPLE_MARKET_RAW, id="991001", question="Will the average Ornn B200 rental price in Dec be above $3?", slug="ornn-b200-dec", outcomePrices='["0.65", "0.35"]')
        ornn2 = dict(SAMPLE_MARKET_RAW, id="991002", question="Will the average Ornn H200 rental price in Jan be above $2?", slug="ornn-h200-jan", outcomePrices='["0.64", "0.36"]', volume24hr=120000.0)
        btc1 = dict(SAMPLE_MARKET_RAW, id="991003", question="Will the price of Bitcoin be between $60,000 and $62,000 on November 27?", slug="btc-60-62-nov27", outcomePrices='["0.55", "0.45"]', volume24hr=160000.0)
        btc2 = dict(SAMPLE_MARKET_RAW, id="991004", question="Will the price of Bitcoin be above $62,000 on November 27?", slug="btc-above-62-nov27", outcomePrices='["0.56", "0.44"]', volume24hr=150000.0)

        with patch("bot.polymarket_engine.fetch_raw_polymarket_markets", return_value=[ornn1, ornn2, btc1, btc2]):
            msg, picks = scan_polymarket_signals(limit=5, min_confidence=65, user_id=777009)
        assert len(picks) == 2
        assert "Market Odds" in msg
        assert "(Setup Score)" in msg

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
        assert "POLYMARKET 7-DAY SUMMARY — PREDICTION TRADES" in text
        assert "Prediction Markets Only (Separate from Crypto)" in text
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

