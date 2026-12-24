import os
import json
import datetime
import pytest
import pandas as pd
from unittest.mock import patch, MagicMock

from bot.paper_engine import (
    PaperStore,
    PaperPosition,
    PaperTradeHistory,
    set_virtual_balance,
    set_trade_size,
    set_leverage,
    get_paper_settings,
    open_paper_trade,
    close_paper_trade,
    check_open_trades,
    get_status_report,
    get_daily_summary_report,
    get_weekly_summary_report,
    get_trade_history_report,
    close_all_open_trades,
    reset_trade_history,
    reset_paper_account,
    _load_paper_store,
    _save_paper_store,
    _load_from_cloud,
    _save_to_cloud,
)


@pytest.fixture(autouse=True)
def clean_paper_store(tmp_path, monkeypatch):
    """Resets memory store and isolates local files for each test."""
    test_store = PaperStore()
    monkeypatch.setattr("bot.paper_engine._MEMORY_STORE", test_store)
    test_file = tmp_path / "paper_store.json"
    monkeypatch.setattr("bot.paper_engine._get_local_store_path", lambda: test_file)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "")
    yield


class TestPaperSettings:
    def test_set_virtual_balance(self):
        ok, msg = set_virtual_balance(25000.0)
        assert ok is True
        assert "25,000.00" in msg
        settings = get_paper_settings()
        assert settings["virtual_balance"] == 25000.0

    def test_set_trade_size(self):
        ok, msg = set_trade_size(500.0)
        assert ok is True
        assert "500.00" in msg
        settings = get_paper_settings()
        assert settings["trade_size_usd"] == 500.0

    def test_set_leverage(self):
        ok, msg = set_leverage(10.0)
        assert ok is True
        assert "10x" in msg
        settings = get_paper_settings()
        assert settings["leverage"] == 10.0

    def test_invalid_leverage_rejected(self):
        ok, msg = set_leverage(0.5)
        assert ok is False
        assert "between 1x and 125x" in msg

        ok2, msg2 = set_leverage(150.0)
        assert ok2 is False
        assert "between 1x and 125x" in msg2

    def test_invalid_balance_rejected(self):
        ok, msg = set_virtual_balance(-100.0)
        assert ok is False
        assert "greater than $0" in msg


class TestPaperTradeLifecycle:
    def test_open_leveraged_trade_success(self):
        set_trade_size(1000.0)
        set_leverage(10.0)
        ok, msg, pos = open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        assert ok is True
        assert "10x" in msg
        assert pos["leverage"] == 10.0
        # Units = ($1000 * 10) / $50000 = 0.2 BTC
        assert pos["units"] == 0.2

        # Close at +10% price gain: gross +$1000, minus taker fees on entry
        # ($10,000 notional) and exit ($11,000) at 0.05% = $10.50.
        ok_c, close_msg, hist = close_paper_trade(pos["id"], 55000.0, reason="TP1_HIT")
        assert ok_c is True
        assert hist["pnl_usd"] == pytest.approx(989.50, abs=0.02)
        assert hist["pnl_pct"] == pytest.approx(98.95, abs=0.01)
        assert hist["fees_usd"] == pytest.approx(10.50, abs=0.01)
        assert "paper estimate after fees" in close_msg
    def test_open_buy_trade_success(self):
        set_trade_size(1000.0)
        ok, msg, pos = open_paper_trade("BTC_USD", "BUY", 60000.0, 58000.0, 63000.0)
        assert ok is True
        assert "Paper Trade Entered" in msg
        assert pos["symbol"] == "BTC_USD"
        assert pos["action"] == "BUY"
        assert pos["entry_price"] == 60000.0
        assert pos["sl"] == 58000.0
        assert pos["tp1"] == 63000.0
        assert pos["size_usd"] == 1000.0
        assert round(pos["units"], 6) == round(1000.0 / 60000.0, 6)

    def test_open_sell_trade_success(self):
        set_trade_size(500.0)
        ok, msg, pos = open_paper_trade("ETH_USD", "SELL", 3000.0, 3100.0, 2850.0)
        assert ok is True
        assert pos["action"] == "SELL"
        assert pos["size_usd"] == 500.0

    def test_cannot_open_duplicate_trade_for_same_symbol(self):
        open_paper_trade("SOL_USD", "BUY", 150.0, 140.0, 165.0)
        ok2, msg2, pos2 = open_paper_trade("SOL_USD", "BUY", 150.0, 140.0, 165.0)
        assert ok2 is False
        assert "Active position already exists" in msg2
        assert pos2 is None

    def test_tp1_immediate_close_profit_calculation(self):
        set_virtual_balance(10000.0)
        set_trade_size(1000.0)
        ok, _, pos = open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        assert ok is True

        # Simulate price reaching TP1 (55000)
        ok_close, close_msg, hist = close_paper_trade(pos["id"], 55000.0, reason="TP1_HIT")
        assert ok_close is True
        assert "Take Profit 1 Reached" in close_msg
        assert hist["exit_reason"] == "TP1_HIT"
        # +10% gain on $1,000 = +$100 gross, minus $1.05 entry+exit fees
        assert hist["pnl_usd"] == pytest.approx(98.95, abs=0.02)
        assert hist["fees_usd"] > 0
        settings = get_paper_settings()
        assert settings["virtual_balance"] == pytest.approx(10098.95, abs=0.02)

    def test_sl_immediate_close_loss_calculation(self):
        set_virtual_balance(10000.0)
        set_trade_size(1000.0)
        ok, _, pos = open_paper_trade("BTC_USD", "BUY", 50000.0, 47500.0, 55000.0)
        assert ok is True

        # Simulate price hitting SL (47500)
        ok_close, close_msg, hist = close_paper_trade(pos["id"], 47500.0, reason="SL_HIT")
        assert ok_close is True
        assert "Stop Loss Hit" in close_msg
        assert hist["exit_reason"] == "SL_HIT"
        # -5% loss on $1,000 = -$50 gross, minus ~$0.98 fees
        assert hist["pnl_usd"] == pytest.approx(-50.98, abs=0.02)
        assert hist["pnl_usd"] < -50.0
        settings = get_paper_settings()
        assert settings["virtual_balance"] == pytest.approx(9949.02, abs=0.02)

    def test_close_by_symbol_name(self):
        open_paper_trade("PEPE_USD", "BUY", 0.00001, 0.000009, 0.000012)
        ok, msg, hist = close_paper_trade("PEPE_USD", 0.000012, reason="MANUAL_CLOSE")
        assert ok is True
        assert "Manually Closed" in msg

    def test_open_and_close_with_unnormalized_symbol(self):
        ok, msg, pos = open_paper_trade("FLOKIUSD", "BUY", 0.00015, 0.00014, 0.00017)
        assert ok is True
        assert pos["symbol"] == "FLOKI_USD"
        assert pos["display_symbol"] == "FLOKIUSD"

        # Prevent duplicate with alternate symbol syntax
        dup_ok, dup_msg, _ = open_paper_trade("FLOKI_USD", "BUY", 0.00015, 0.00014, 0.00017)
        assert dup_ok is False
        assert "Active position already exists" in dup_msg

        # Close using shorthand / lowercase alias
        close_ok, close_msg, _ = close_paper_trade("floki", 0.00017, reason="MANUAL_CLOSE")
        assert close_ok is True
        assert "FLOKIUSD" in close_msg

    def test_close_all_open_trades(self):
        open_paper_trade("BTC_USD", "BUY", 60000.0, 58000.0, 65000.0)
        open_paper_trade("ETH_USD", "BUY", 3000.0, 2900.0, 3200.0)
        count, msg = close_all_open_trades()
        assert count == 2
        assert "Closed 2 active positions" in msg
        store = _load_paper_store()
        assert len(store.positions) == 0


class TestCheckOpenTrades:
    def test_check_open_trades_triggers_tp1_long(self):
        open_paper_trade("BTC_USD", "BUY", 60000.0, 58000.0, 65000.0)

        # Mock live candle returning high reaching TP1 (65100)
        df_mock = pd.DataFrame([{
            "time": pd.to_datetime(datetime.datetime.now(datetime.timezone.utc)),
            "open": 64000.0,
            "high": 65200.0,
            "low": 63900.0,
            "close": 65100.0,
            "volume": 100.0,
        }])

        with patch("bot.paper_engine.fetch_live_candles", return_value=df_mock):
            alerts = check_open_trades()
            assert len(alerts) == 1
            assert "Take Profit 1 Reached" in alerts[0]

        store = _load_paper_store()
        assert len(store.positions) == 0
        assert len(store.history) == 1
        assert store.history[0].exit_reason == "TP1_HIT"

    def test_check_open_trades_triggers_sl_long(self):
        open_paper_trade("BTC_USD", "BUY", 60000.0, 58000.0, 65000.0)

        # Mock live candle returning low hitting SL (57800)
        df_mock = pd.DataFrame([{
            "time": pd.to_datetime(datetime.datetime.now(datetime.timezone.utc)),
            "open": 59000.0,
            "high": 59200.0,
            "low": 57800.0,
            "close": 57900.0,
            "volume": 100.0,
        }])

        with patch("bot.paper_engine.fetch_live_candles", return_value=df_mock):
            alerts = check_open_trades()
            assert len(alerts) == 1
            assert "Stop Loss Hit" in alerts[0]

        store = _load_paper_store()
        assert len(store.positions) == 0
        assert len(store.history) == 1
        assert store.history[0].exit_reason == "SL_HIT"


class TestReports:
    def test_status_report_empty(self):
        text, keyboard = get_status_report()
        assert "PAPER TRADING LIVE DASHBOARD" in text
        assert "No active paper trades" in text
        assert keyboard is None

    def test_status_report_with_open_positions(self):
        open_paper_trade("SOL_USD", "BUY", 150.0, 140.0, 170.0)
        text, keyboard = get_status_report()
        assert "SOL" in text
        assert "Active Positions:" in text
        assert "<code>1</code>" in text
        assert keyboard is not None
        assert "Close SOL" in str(keyboard)

    def test_daily_summary_report_best_and_worst_pairs(self):
        # Setup closed trades
        set_trade_size(1000.0)
        # Winner 1: BTC +$100
        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        close_paper_trade("BTC_USD", 55000.0, reason="TP1_HIT")

        # Winner 2: SOL +$150
        open_paper_trade("SOL_USD", "BUY", 100.0, 90.0, 115.0)
        close_paper_trade("SOL_USD", 115.0, reason="TP1_HIT")

        # Loser: ETH -$50
        open_paper_trade("ETH_USD", "BUY", 3000.0, 2850.0, 3300.0)
        close_paper_trade("ETH_USD", 2850.0, reason="SL_HIT")

        # Also open an ongoing trade that is still running (DOGE)
        open_paper_trade("DOGE_USD", "BUY", 0.20, 0.18, 0.25)

        summary = get_daily_summary_report()
        assert "END-OF-DAY PERFORMANCE SUMMARY" in summary
        assert "Win Rate:" in summary
        assert "66.7%" in summary or "2</b> Wins / <b>1</b> Losses" in summary
        assert "Closed Trades Today (3):" in summary
        assert "Taken:" in summary
        assert "Ongoing Trades Still On (1):" in summary
        assert "DOGEUSD" in summary
        assert "ONGOING" in summary
        assert "PnL So Far:" in summary
        assert "Top Performing Pairs:" in summary
        assert "SOL" in summary
        assert "BTC" in summary
        assert "Underperforming Pairs:" in summary
        assert "ETH" in summary

    def test_trade_history_report(self):
        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        close_paper_trade("BTC_USD", 55000.0, reason="TP1_HIT")

        hist_report = get_trade_history_report()
        assert "Recent Paper Trade History" in hist_report
        assert "BTC" in hist_report
        assert "+$98.95" in hist_report


class TestCloudPersistence:
    @patch("bot.paper_engine.requests.get")
    def test_load_from_cloud_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        dummy_data = {
            "settings": {"virtual_balance": 15000.0, "trade_size_usd": 750.0},
            "positions": {},
            "history": [],
        }
        mock_resp.json.return_value = {"result": json.dumps(dummy_data)}
        mock_get.return_value = mock_resp

        with patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL": "https://fake.upstash.io", "UPSTASH_REDIS_REST_TOKEN": "secret"}):
            store = _load_from_cloud()
            assert store is not None
            assert store.settings.virtual_balance == 15000.0
            assert store.settings.trade_size_usd == 750.0

    @patch("bot.paper_engine.requests.post")
    def test_save_to_cloud_success(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        store = PaperStore()
        store.settings.virtual_balance = 12500.0

        with patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL": "https://fake.upstash.io", "UPSTASH_REDIS_REST_TOKEN": "secret"}):
            ok = _save_to_cloud(store)
            assert ok is True
            assert mock_post.called


class TestResetFunctions:
    def test_reset_trade_history(self):
        # Open and close a trade to populate history
        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        close_paper_trade("BTC_USD", 55000.0, reason="TP1_HIT")
        # Open an ongoing trade
        open_paper_trade("ETH_USD", "BUY", 3000.0, 2800.0, 3300.0)

        store = _load_paper_store()
        assert len(store.history) == 1
        assert len(store.positions) == 1

        ok, msg = reset_trade_history()
        assert ok is True
        assert "Trade History" in msg
        assert "PnL Reset" in msg

        store = _load_paper_store()
        assert len(store.history) == 0
        assert len(store.positions) == 1  # Active positions remain intact

    def test_reset_paper_account(self):
        # Populate open positions and history
        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0)
        close_paper_trade("BTC_USD", 55000.0, reason="TP1_HIT")
        open_paper_trade("ETH_USD", "BUY", 3000.0, 2800.0, 3300.0)

        ok, msg = reset_paper_account(starting_balance=25000.0)
        assert ok is True
        assert "Paper Trading Account Fully Reset" in msg
        assert "$25,000.00" in msg

        store = _load_paper_store()
        assert len(store.positions) == 0
        assert len(store.history) == 0
        assert store.settings.virtual_balance == 25000.0


class TestMultiUserIsolation:
    def test_multi_user_isolation_history(self):
        user_a = "111000"
        user_b = "222000"

        # User A opens and closes a trade
        ok, _, pos_a = open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0, user_id=user_a)
        assert ok is True
        ok_c, _, hist_a = close_paper_trade(pos_a["id"], 55000.0, reason="TP1_HIT", user_id=user_a)
        assert ok_c is True

        # User A should see their closed trade
        report_a = get_trade_history_report(user_id=user_a)
        assert "BTCUSD" in report_a
        assert "TP1_HIT" in report_a

        # User B should see a completely blank slate
        report_b = get_trade_history_report(user_id=user_b)
        assert "No paper trade history recorded yet" in report_b
        assert "BTCUSD" not in report_b

    def test_multi_user_isolation_positions(self):
        user_a = "111000"
        user_b = "222000"

        # User A opens a position on SOL
        ok_a, _, pos_a = open_paper_trade("SOL_USD", "BUY", 150.0, 140.0, 165.0, user_id=user_a)
        assert ok_a is True

        # User B opens the same symbol SOL with their own settings - should NOT be blocked
        ok_b, _, pos_b = open_paper_trade("SOL_USD", "BUY", 150.0, 140.0, 165.0, user_id=user_b)
        assert ok_b is True
        assert pos_a["id"] != pos_b["id"]

        # User A's status report shows only User A's trade
        status_a, _ = get_status_report(user_id=user_a)
        assert "SOLUSD" in status_a
        assert "Active Positions:" in status_a
        assert "<code>1</code>" in status_a

        # User B closes their trade
        close_ok, _, _ = close_paper_trade(pos_b["id"], 165.0, reason="TP1_HIT", user_id=user_b)
        assert close_ok is True

        # User A's position is still open and unaffected
        status_a_after, _ = get_status_report(user_id=user_a)
        assert "Active Positions:" in status_a_after
        assert "<code>1</code>" in status_a_after

        # User B cannot close User A's position
        fail_close, fail_msg, _ = close_paper_trade(pos_a["id"], 165.0, user_id=user_b)
        assert fail_close is False
        assert "No open position found" in fail_msg

    def test_multi_user_isolation_balance_and_settings(self):
        user_a = "111000"
        user_b = "222000"

        set_virtual_balance(50000.0, user_id=user_a)
        set_leverage(25.0, user_id=user_a)
        set_trade_size(500.0, user_id=user_a)

        set_virtual_balance(500.0, user_id=user_b)
        set_leverage(5.0, user_id=user_b)
        set_trade_size(50.0, user_id=user_b)

        settings_a = get_paper_settings(user_id=user_a)
        settings_b = get_paper_settings(user_id=user_b)

        assert settings_a["virtual_balance"] == 50000.0
        assert settings_a["leverage"] == 25.0
        assert settings_a["trade_size_usd"] == 500.0

        assert settings_b["virtual_balance"] == 500.0
        assert settings_b["leverage"] == 5.0
        assert settings_b["trade_size_usd"] == 50.0

    def test_multi_user_reset_history_isolation(self):
        user_a = "111000"
        user_b = "222000"

        open_paper_trade("BTC_USD", "BUY", 50000.0, 48000.0, 55000.0, user_id=user_a)
        close_paper_trade("BTC_USD", 55000.0, reason="TP1_HIT", user_id=user_a)

        open_paper_trade("ETH_USD", "BUY", 3000.0, 2800.0, 3300.0, user_id=user_b)
        close_paper_trade("ETH_USD", 3300.0, reason="TP1_HIT", user_id=user_b)

        # Reset history only for User A
        reset_trade_history(user_id=user_a)

        report_a = get_trade_history_report(user_id=user_a)
        report_b = get_trade_history_report(user_id=user_b)

        assert "No paper trade history recorded yet" in report_a
        assert "ETHUSD" in report_b

    def test_legacy_data_migration(self, monkeypatch):
        admin_chat = "6686703329"
        monkeypatch.setenv("TELEGRAM_CHAT_ID", admin_chat)

        legacy_data = {
            "settings": {
                "virtual_balance": 12500.0,
                "trade_size_usd": 1500.0,
                "leverage": 20.0,
            },
            "positions": {
                "pos_123": {
                    "id": "pos_123",
                    "symbol": "BTC_USD",
                    "display_symbol": "BTC/USD",
                    "action": "BUY",
                    "entry_price": 50000.0,
                    "entry_time": "2025-01-01 12:00:00 UTC",
                    "entry_ts": 1735732800.0,
                    "tp1": 55000.0,
                    "sl": 48000.0,
                    "size_usd": 1500.0,
                    "units": 0.6,
                    "leverage": 20.0,
                    "status": "OPEN",
                }
            },
            "history": [
                {
                    "id": "pos_100",
                    "symbol": "ETH_USD",
                    "display_symbol": "ETH/USD",
                    "action": "BUY",
                    "entry_price": 3000.0,
                    "exit_price": 3300.0,
                    "entry_time": "2025-01-01 10:00:00 UTC",
                    "exit_time": "2025-01-01 11:00:00 UTC",
                    "exit_ts": 1735729200.0,
                    "exit_reason": "TP1_HIT",
                    "pnl_usd": 200.0,
                    "pnl_pct": 13.33,
                    "size_usd": 1500.0,
                    "duration_seconds": 3600.0,
                    "date_str": "2025-01-01",
                    "leverage": 20.0,
                }
            ],
        }

        store = PaperStore.from_dict(legacy_data)

        # Admin should have the legacy data assigned to them
        assert admin_chat in store.users
        admin_state = store.users[admin_chat]
        assert admin_state.settings.virtual_balance == 12500.0
        assert "pos_123" in admin_state.positions
        assert len(admin_state.history) == 1
        assert admin_state.history[0].symbol == "ETH_USD"

        # Any new user accessing gets their own isolated fresh state
        new_user = "987654321"
        new_state = store.get_user_state(new_user)
        assert len(new_state.positions) == 0
        assert len(new_state.history) == 0
        assert new_state.settings.virtual_balance == 10000.0


class TestPendingLimitOrders:
    def test_open_pending_limit_order(self):
        user = "test_limit_user"
        ok, msg, pos = open_paper_trade(
            "BTC_USD", "BUY", 49000.0, 47000.0, 51000.0,
            user_id=user, order_type="LIMIT", current_price=50000.0,
        )
        assert ok is True
        assert pos["status"] == "PENDING_LIMIT"
        assert "Pending Limit Order" in msg

        status_text, kb = get_status_report(user_id=user)
        assert "PENDING BUY LIMIT" in status_text
        assert "Pending Fill" in status_text
        assert "Cancel BTCUSD" in str(kb)

    def test_pending_limit_fills_on_pullback(self):
        user = "test_fill_user"
        ok, _, pos = open_paper_trade(
            "SOL_USD", "BUY", 145.0, 135.0, 155.0,
            user_id=user, order_type="LIMIT", current_price=150.0,
        )
        assert ok is True
        assert pos["status"] == "PENDING_LIMIT"

        # Simulate candle pulling back into the limit price
        mock_df = pd.DataFrame([{
            "open": 150.0,
            "high": 151.0,
            "low": 144.5,  # Touched limit!
            "close": 146.0,
        }])

        with patch("bot.paper_engine.fetch_live_candles", return_value=mock_df):
            alerts = check_open_trades(user_id=user)

        assert any("LIMIT ORDER FILLED" in a for a in alerts)
        store = _load_paper_store()
        updated_pos = store.get_user_state(user_id=user).positions[pos["id"]]
        assert updated_pos.status == "OPEN"

    def test_pending_limit_cancels_if_tp1_hit_first(self):
        user = "test_cancel_user"
        ok, _, pos = open_paper_trade(
            "ETH_USD", "BUY", 2900.0, 2700.0, 3200.0,
            user_id=user, order_type="LIMIT", current_price=3000.0,
        )
        assert ok is True
        assert pos["status"] == "PENDING_LIMIT"

        # Price flies straight to TP1 without ever dipping to 2900
        mock_df = pd.DataFrame([{
            "open": 3000.0,
            "high": 3210.0,  # Hit TP1!
            "low": 2980.0,   # Never reached limit 2900
            "close": 3205.0,
        }])

        with patch("bot.paper_engine.fetch_live_candles", return_value=mock_df):
            alerts = check_open_trades(user_id=user)

        assert any("PENDING LIMIT CANCELLED" in a for a in alerts)
        store = _load_paper_store()
        assert pos["id"] not in store.get_user_state(user_id=user).positions

    def test_manual_cancel_pending_limit(self):
        user = "test_manual_cancel"
        ok, _, pos = open_paper_trade(
            "DOGE_USD", "BUY", 0.18, 0.16, 0.20,
            user_id=user, order_type="LIMIT", current_price=0.20,
        )
        assert ok is True
        assert pos["status"] == "PENDING_LIMIT"

        bal_before = get_paper_settings(user_id=user)["virtual_balance"]
        c_ok, c_msg, _ = close_paper_trade(pos["id"], 0.19, user_id=user)
        assert c_ok is True
        assert "Cancelled pending limit order" in c_msg
        bal_after = get_paper_settings(user_id=user)["virtual_balance"]
        assert bal_before == bal_after

    def test_callback_paper_enter_executes_without_error(self):
        from bot.telegram_commands import handle_callback_query
        cb_query = {
            "id": "cb_1",
            "from": {"id": 999111},
            "message": {"chat": {"id": 999111}},
            "data": "paper_enter:AVAX_USD:BUY",
        }
        mock_df = pd.DataFrame([{
            "open": 25.0,
            "high": 26.0,
            "low": 24.0,
            "close": 25.5,
        }] * 100)

        with patch("bot.telegram_commands.fetch_live_candles", return_value=mock_df), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.telegram_commands.telegram_request"), \
             patch("bot.telegram_commands.is_user_authorized", return_value=(True, "active")):
            handle_callback_query(cb_query)

        assert mock_send.called
        call_msg = mock_send.call_args[0][0]
        assert "❌ Failed" not in call_msg
        assert "AVAX" in call_msg
        assert "Paper Trade Entered" in call_msg

    def test_callback_paper_enter_blocks_unauthorized_user(self):
        from bot.access_control import _STORE, generate_key, redeem_key
        from bot.telegram_commands import handle_callback_query, handle_message

        _STORE["keys"].clear()
        _STORE["users"].clear()

        # Unregistered visitor cannot execute paper_enter:
        with patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.telegram_commands.telegram_request"):
            handle_callback_query({
                "id": "cb_unauth",
                "from": {"id": 444555, "username": "unauth_visitor"},
                "message": {"chat": {"id": 444555}},
                "data": "paper_enter:BTC_USD:BUY",
            })
        assert "Access Restricted" in mock_send.call_args[0][0]

        # Poly-only VIP cannot execute paper_close:
        p_key, _ = generate_key("30d", access_tier="poly")
        redeem_key(444556, {"username": "poly_only"}, p_key)
        with patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.telegram_commands.telegram_request"):
            handle_callback_query({
                "id": "cb_poly",
                "from": {"id": 444556, "username": "poly_only"},
                "message": {"chat": {"id": 444556}},
                "data": "paper_close:POS1",
            })
        assert "Crypto & Memecoin Signals Locked" in mock_send.call_args[0][0]

        # Command with @BotUsername suffix is stripped properly
        c_key, _ = generate_key("30d", access_tier="crypto")
        redeem_key(444557, {"username": "group_user"}, c_key)
        with patch("bot.telegram_commands.send_telegram_message") as mock_send:
            handle_message({
                "chat": {"id": 444557},
                "from": {"id": 444557, "username": "group_user"},
                "text": "/time@MyCryptoBot",
            })
        assert "Recommended Daily Scan Times" in mock_send.call_args[0][0]

    def test_offline_multi_candle_tp1_hit_caught(self):
        import time
        user = "offline_user"
        ok, _, pos = open_paper_trade("SOL_USD", "BUY", 100.0, 98.0, 102.0, user_id=user)
        assert ok is True

        # Backdate entry_ts by 45 minutes so 3 candles happened while user was offline
        store = _load_paper_store()
        now_ts = time.time()
        entry_ts = now_ts - 2700
        store.get_user_state(user).positions[pos["id"]].entry_ts = entry_ts
        _save_paper_store(store)

        t0 = pd.to_datetime(entry_ts, unit="s", utc=True).floor("15min")
        # Candle 1: normal, Candle 2: hits TP1 (102.5) while user is offline, Candle 3 (latest): pulls back to 99.0!
        mock_df = pd.DataFrame([
            {"time": t0, "open": 100.0, "high": 100.8, "low": 99.5, "close": 100.5},
            {"time": t0 + pd.Timedelta(minutes=15), "open": 100.5, "high": 102.6, "low": 100.2, "close": 101.0},
            {"time": t0 + pd.Timedelta(minutes=30), "open": 101.0, "high": 101.0, "low": 98.8, "close": 99.0},
        ])

        with patch("bot.paper_engine.fetch_live_candles", return_value=mock_df):
            alerts = check_open_trades(user_id=user)

        assert any("Take Profit 1 Reached" in a for a in alerts)
        store = _load_paper_store()
        assert pos["id"] not in store.get_user_state(user).positions
        assert store.get_user_state(user).history[-1].exit_reason == "TP1_HIT"

    def test_pre_entry_wick_on_opening_candle_never_triggers_false_sl(self):
        import time
        user = "wick_guard_user"
        # Enter SELL at 79,700 with SL at 80,500
        ok, _, pos = open_paper_trade("BTC_USD", "SELL", 79700.0, 80500.0, 78900.0, user_id=user)
        assert ok is True

        # Simulate trade is 5 minutes old (300s > 120s) inside the same 15m candle that started 6 minutes ago
        store = _load_paper_store()
        now_ts = time.time()
        entry_ts = now_ts - 300
        store.get_user_state(user).positions[pos["id"]].entry_ts = entry_ts
        _save_paper_store(store)

        candle_start = pd.to_datetime(entry_ts - 60, unit="s", utc=True).floor("15min")
        # The candle opened at 80,600 BEFORE the user entered at 79,700, and is currently at 79,650
        mock_df = pd.DataFrame([
            {"time": candle_start, "open": 80600.0, "high": 80650.0, "low": 79600.0, "close": 79650.0},
        ])

        with patch("bot.paper_engine.fetch_live_candles", return_value=mock_df):
            alerts = check_open_trades(user_id=user)

        # Pre-entry high (80,650) must NOT trigger a false SL_HIT!
        assert len(alerts) == 0
        store = _load_paper_store()
        assert pos["id"] in store.get_user_state(user).positions

    def test_summary_and_status_include_setup_score(self):
        from bot.telegram_commands import handle_callback_query
        from bot.paper_engine import _LATEST_PRICE_CACHE
        _LATEST_PRICE_CACHE.clear()
        user = "conf_doc_user"

        live_df = pd.DataFrame([{"open": 150.0, "high": 152.0, "low": 149.0, "close": 151.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=live_df):
            # Ongoing position shows setup score (not a probability) in /status and /summary
            ok, enter_msg, pos = open_paper_trade(
                "SOL_USD", "BUY", 150.0, 145.0, 155.0, user_id=user, confidence=86
            )
            assert ok is True
            assert "Setup score:</b> <code>86/100</code>" in enter_msg

            status_text, _ = get_status_report(user_id=user)
            assert "86/100" in status_text

            sum_open = get_daily_summary_report(user_id=user)
            assert "Ongoing Trades Still On" in sum_open
            assert "Setup score: <code>86/100</code>" in sum_open

            # Closed trade preserves setup score in /summary and /history
            c_ok, close_msg, hist = close_paper_trade(pos["id"], 155.0, reason="TP1_HIT", user_id=user)
            assert c_ok is True
            assert hist["confidence"] == 86
            assert "86/100" in close_msg

            sum_closed = get_daily_summary_report(user_id=user)
            assert "Closed Trades Today" in sum_closed
            assert "Setup score: <code>86/100</code>" in sum_closed
            hist_report = get_trade_history_report(user_id=user)
            assert "86/100" in hist_report
            assert "→" in hist_report
            assert "$\\rightarrow$" not in hist_report
            assert "/f1" not in get_status_report(user_id=user)[0]

        # Callback button embeds original confidence even if setup shifted
        mock_df = pd.DataFrame([{"open": 25.0, "high": 26.0, "low": 24.0, "close": 25.5}] * 100)
        with patch("bot.telegram_commands.fetch_live_candles", return_value=mock_df), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send, \
             patch("bot.telegram_commands.telegram_request"), \
             patch("bot.telegram_commands.is_user_authorized", return_value=(True, "active")):
            handle_callback_query({
                "id": "cb_conf",
                "from": {"id": 888333},
                "message": {"chat": {"id": 888333}},
                "data": "paper_enter:AVAX_USD:BUY:84",
            })
        assert "84/100</code>" in mock_send.call_args[0][0]

    def test_late_entry_anti_chase_guard_and_force_bypass(self):
        from bot.autopilot import _SIGNAL_SNAPSHOTS, record_signal_snapshot
        from bot.telegram_commands import handle_callback_query

        _SIGNAL_SNAPSHOTS.clear()
        record_signal_snapshot("LINK_USD", "BUY", entry=10.0, tp1=10.2, sl=9.8, confidence=86)
        chased_df = pd.DataFrame([{"open": 10.12, "high": 10.15, "low": 10.10, "close": 10.12}] * 100)
        try:
            with patch("bot.telegram_commands.fetch_live_candles", return_value=chased_df), \
                 patch("bot.telegram_commands.send_telegram_message") as mock_send, \
                 patch("bot.telegram_commands.telegram_request"), \
                 patch("bot.telegram_commands.is_user_authorized", return_value=(True, "active")):
                handle_callback_query({
                    "id": "cb_late",
                    "from": {"id": 777444},
                    "message": {"chat": {"id": 777444}},
                    "data": "paper_enter:LINK_USD:BUY:86",
                })
            warn_text = mock_send.call_args[0][0]
            warn_kb = mock_send.call_args[1]["reply_markup"]["inline_keyboard"]
            assert "Late Entry Warning" in warn_text
            assert warn_kb[0][0]["callback_data"] == "paper_force:LINK_USD:BUY:86"

            # Explicit Force bypasses warning and enters
            mock_send.reset_mock()
            with patch("bot.telegram_commands.fetch_live_candles", return_value=chased_df), \
                 patch("bot.telegram_commands.send_telegram_message") as mock_send2, \
                 patch("bot.telegram_commands.telegram_request"), \
                 patch("bot.telegram_commands.is_user_authorized", return_value=(True, "active")):
                handle_callback_query({
                    "id": "cb_force",
                    "from": {"id": 777444},
                    "message": {"chat": {"id": 777444}},
                    "data": "paper_force:LINK_USD:BUY:86",
                })
            assert "Paper Trade Entered" in mock_send2.call_args[0][0]
        finally:
            _SIGNAL_SNAPSHOTS.clear()

    def test_cloud_wipe_protection_when_initial_cloud_load_fails(self, monkeypatch):
        import bot.paper_engine as pe
        import requests

        orig_failed, orig_has = pe._CLOUD_LOAD_FAILED, pe._HAS_CLOUD_STATE
        monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
        monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")
        try:
            pe._CLOUD_LOAD_FAILED = False
            pe._HAS_CLOUD_STATE = False
            with patch("bot.paper_engine.requests.get", side_effect=requests.exceptions.Timeout("down")), \
                 patch("bot.paper_engine.requests.post") as mock_post:
                assert pe._load_from_cloud() is None
                assert pe._CLOUD_LOAD_FAILED is True
                pe._save_paper_store(pe.PaperStore())
                mock_post.assert_not_called()
        finally:
            pe._CLOUD_LOAD_FAILED = orig_failed
            pe._HAS_CLOUD_STATE = orig_has

    def test_time_command_includes_wat_golden_windows(self):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.telegram_commands import handle_message

        with patch("bot.telegram_commands.send_telegram_message") as mock_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/time"})
        txt = mock_send.call_args[0][0]
        assert "WAT" in txt
        assert "08:01" in txt
        assert "16:01" in txt

    def test_sub_penny_memecoin_preserves_distinct_entry_tp1_sl_and_pnl(self):
        user = "mog_precision_user"
        set_trade_size(10.0, user_id=user)
        set_leverage(25.0, user_id=user)
        entry_p = 0.000000084
        sl_p = 0.000000087
        tp1_p = 0.000000078
        ok, open_msg, pos = open_paper_trade(
            "MOG_USD", "SELL", entry_p, sl_p, tp1_p, user_id=user
        )
        assert ok is True
        # SL is ~3.57% away, so 25x is capped to 13x (stop loss <= ~50% margin)
        assert pos["leverage"] == 13.0
        assert "Leverage capped" in open_msg
        assert pos is not None
        assert pos["entry_price"] == entry_p
        assert pos["tp1"] == tp1_p
        assert pos["sl"] == sl_p
        assert pos["tp1"] != pos["entry_price"]
        assert "0.000000084000" in open_msg

        ok_c, _, closed = close_paper_trade(pos["id"], exit_price=tp1_p, reason="TP1_HIT", user_id=user)
        assert ok_c is True
        assert closed is not None
        assert closed["exit_price"] == tp1_p
        assert closed["pnl_usd"] == pytest.approx(9.16, abs=0.05)  # capped leverage, net of fees

    def test_weekly_summary_report_and_telegram_commands(self):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.telegram_commands import get_crypto_menu_keyboard, handle_message

        user = "weekly_crypto_user"
        store = _load_paper_store()
        ustate = store.get_user_state(user)
        ustate.history = [
            PaperTradeHistory(
                id="w_old", symbol="XRP_USD", display_symbol="XRP", action="BUY",
                entry_price=0.5, exit_price=0.9, entry_time="2026-11-27 10:00 UTC",
                exit_time="2026-11-27 14:00 UTC", exit_ts=1795788000.0,
                exit_reason="TP1_HIT", pnl_usd=999.0, pnl_pct=80.0, size_usd=100.0,
                duration_seconds=14400, date_str="2026-11-27", user_id=user, confidence=85,
            ),
            PaperTradeHistory(
                id="w_d7", symbol="BTC_USD", display_symbol="BTC", action="BUY",
                entry_price=90000.0, exit_price=92000.0, entry_time="2026-11-28 08:00 UTC",
                exit_time="2026-11-28 11:00 UTC", exit_ts=1795863600.0,
                exit_reason="TP1_HIT", pnl_usd=100.0, pnl_pct=20.0, size_usd=100.0,
                duration_seconds=10800, date_str="2026-11-28", user_id=user, confidence=88,
            ),
            PaperTradeHistory(
                id="w_d3", symbol="ETH_USD", display_symbol="ETH", action="SELL",
                entry_price=3000.0, exit_price=3060.0, entry_time="2026-12-01 09:00 UTC",
                exit_time="2026-12-01 10:00 UTC", exit_ts=1796119200.0,
                exit_reason="SL_HIT", pnl_usd=-20.0, pnl_pct=-10.0, size_usd=100.0,
                duration_seconds=3600, date_str="2026-12-01", user_id=user, confidence=81,
            ),
            PaperTradeHistory(
                id="w_today", symbol="SOL_USD", display_symbol="SOL", action="BUY",
                entry_price=200.0, exit_price=210.0, entry_time="2026-12-04 07:00 UTC",
                exit_time="2026-12-04 09:00 UTC", exit_ts=1796374800.0,
                exit_reason="TP1_HIT", pnl_usd=50.0, pnl_pct=25.0, size_usd=100.0,
                duration_seconds=7200, date_str="2026-12-04", user_id=user, confidence=90,
            ),
        ]
        _save_paper_store(store)

        report = get_weekly_summary_report(days=7, target_date="2026-12-04", user_id=user)
        assert "CRYPTO &amp; MEMECOIN — 7-DAY PERFORMANCE SUMMARY" in report
        assert "2026-11-28 → 2026-12-04 (UTC)" in report
        assert "+$130.00" in report
        assert "999" not in report
        assert "Long vs Short:" in report
        assert "Day-by-Day PnL (Last 7 Days):" in report
        assert "BTC" in report
        assert "SOL" in report
        assert "ETH" in report

        # Crypto menu includes 7-day button
        kb_flat = [btn["callback_data"] for row in get_crypto_menu_keyboard()["inline_keyboard"] for btn in row]
        assert "/weekly" in kb_flat

        # Admin /weekly and /summary 7d handlers dispatch weekly report with Prediction cross-switch
        with patch("bot.paper_engine.check_open_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/weekly"})
            assert "CRYPTO &amp; MEMECOIN — 7-DAY PERFORMANCE SUMMARY" in mock_send.call_args[0][0]
            admin_cbs = [btn["callback_data"] for row in mock_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
            assert "/pweekly" in admin_cbs
            mock_send.reset_mock()
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/summary 7d"})
            assert "CRYPTO &amp; MEMECOIN — 7-DAY PERFORMANCE SUMMARY" in mock_send.call_args[0][0]

    def test_monthly_summary_report_volume_pnl_and_calendar_month(self):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.paper_engine import get_monthly_summary_report
        from bot.telegram_commands import get_crypto_menu_keyboard, handle_message

        user = "monthly_crypto_user"
        store = _load_paper_store()
        ustate = store.get_user_state(user)
        ustate.history = [
            # 35 days old -> excluded from 30-day rolling window ending 2026-12-21
            PaperTradeHistory(
                id="m_old_35d", symbol="DOGE_USD", display_symbol="DOGE", action="BUY",
                entry_price=0.20, exit_price=0.40, entry_time="2026-11-16 10:00 UTC",
                exit_time="2026-11-16 12:00 UTC", exit_ts=1794830400.0,
                exit_reason="TP1_HIT", pnl_usd=7777.0, pnl_pct=100.0, size_usd=500.0,
                duration_seconds=7200, date_str="2026-11-16", leverage=5.0, user_id=user, confidence=82,
            ),
            # Inside 30-day window (Nov 25): $200 margin @ 5x = $1,000 entry notional; +10% exit -> $1,100 exit notional -> $2,100 turnover, +$100 PnL
            PaperTradeHistory(
                id="m_nov25", symbol="BTC_USD", display_symbol="BTC", action="BUY",
                entry_price=90000.0, exit_price=99000.0, entry_time="2026-11-25 08:00 UTC",
                exit_time="2026-11-25 14:00 UTC", exit_ts=1795615200.0,
                exit_reason="TP1_HIT", pnl_usd=100.0, pnl_pct=50.0, size_usd=200.0,
                duration_seconds=21600, date_str="2026-11-25", leverage=5.0, user_id=user, confidence=88,
            ),
            # Dec 10 loser: $100 margin @ 10x = $1,000 entry notional; -4% exit (2880/3000) -> $960 exit notional -> $1,960 turnover, -$40 PnL
            PaperTradeHistory(
                id="m_dec10", symbol="ETH_USD", display_symbol="ETH", action="BUY",
                entry_price=3000.0, exit_price=2880.0, entry_time="2026-12-10 09:00 UTC",
                exit_time="2026-12-10 11:00 UTC", exit_ts=1796900400.0,
                exit_reason="SL_HIT", pnl_usd=-40.0, pnl_pct=-40.0, size_usd=100.0,
                duration_seconds=7200, date_str="2026-12-10", leverage=10.0, user_id=user, confidence=79,
            ),
            # Dec 21 winner: $150 margin @ 2x = $300 entry notional; +20% exit (240/200) -> $360 exit notional -> $660 turnover, +$60 PnL
            PaperTradeHistory(
                id="m_dec21", symbol="SOL_USD", display_symbol="SOL", action="BUY",
                entry_price=200.0, exit_price=240.0, entry_time="2026-12-21 07:00 UTC",
                exit_time="2026-12-21 10:00 UTC", exit_ts=1797847200.0,
                exit_reason="TP1_HIT", pnl_usd=60.0, pnl_pct=40.0, size_usd=150.0,
                duration_seconds=10800, date_str="2026-12-21", leverage=2.0, user_id=user, confidence=91,
            ),
        ]
        _save_paper_store(store)

        # 1. Rolling 30-day summary (2026-11-22 -> 2026-12-21):
        # Net PnL = +100 - 40 + 60 = +$120.00 | Gross Profit = +$160.00 | Gross Loss = -$40.00
        # 1-Way Notional = 1000 + 1000 + 300 = $2,300.00 | 2-Way Turnover = 2100 + 1960 + 660 = $4,720.00
        rep_30d = get_monthly_summary_report(days=30, target_date="2026-12-21", user_id=user)
        assert "CRYPTO &amp; MEMECOIN — MONTHLY (30-DAY) VOLUME &amp; PNL SUMMARY" in rep_30d
        assert "Separate from Predictions" in rep_30d
        assert "2026-11-22 → 2026-12-21 (UTC)" in rep_30d
        assert "7,777" not in rep_30d
        assert "+$120.00" in rep_30d
        assert "+$160.00" in rep_30d
        assert "-$40.00" in rep_30d
        assert "$4,720.00" in rep_30d
        assert "$2,300.00" in rep_30d
        assert "Monthly Week-by-Week Volume &amp; PnL:" in rep_30d

        # 2. Specific calendar month (2026-12) excludes Nov 25 trade -> Net PnL = -40 + 60 = +$20.00, Turnover = 1960 + 660 = $2,620.00
        rep_dec = get_monthly_summary_report(target_date="2026-12", user_id=user)
        assert "DECEMBER 2026" in rep_dec
        assert "+$20.00" in rep_dec
        assert "$2,620.00" in rep_dec

        kb_flat = [btn["callback_data"] for row in get_crypto_menu_keyboard()["inline_keyboard"] for btn in row]
        assert "/monthly" in kb_flat

        with patch("bot.paper_engine.check_open_trades"), \
             patch("bot.telegram_commands.send_telegram_message") as mock_send:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/monthly"})
            assert "VOLUME &amp; PNL SUMMARY" in mock_send.call_args[0][0]
            admin_cbs = [btn["callback_data"] for row in mock_send.call_args[1]["reply_markup"]["inline_keyboard"] for btn in row]
            assert "/pmonthly" in admin_cbs
            mock_send.reset_mock()
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/summary 30d"})
            assert "VOLUME &amp; PNL SUMMARY" in mock_send.call_args[0][0]








class TestHonestPaperRules:
    def test_geometry_rejected_both_directions(self):
        ok, msg, pos = open_paper_trade("BTC_USD", "BUY", 100.0, 105.0, 120.0, user_id="geo1")
        assert ok is False and pos is None and "Invalid trade levels" in msg
        ok, msg, _ = open_paper_trade("BTC_USD", "BUY", 100.0, 95.0, 99.0, user_id="geo1")
        assert ok is False
        ok, msg, _ = open_paper_trade("ETH_USD", "SELL", 100.0, 95.0, 90.0, user_id="geo1")
        assert ok is False and "Invalid trade levels" in msg
        ok, _, _ = open_paper_trade("ETH_USD", "SELL", 100.0, 105.0, 90.0, user_id="geo1")
        assert ok is True

    def test_market_fills_at_current_price_and_rejects_past_tp(self):
        ok, _, pos = open_paper_trade(
            "SOL_USD", "BUY", 100.0, 95.0, 110.0, user_id="fill1", current_price=102.0
        )
        assert ok is True
        assert pos["entry_price"] == 102.0  # live price, not stale signal price
        ok2, msg2, _ = open_paper_trade(
            "ETH_USD", "BUY", 100.0, 95.0, 110.0, user_id="fill1", current_price=111.0
        )
        assert ok2 is False and "Invalid trade levels" in msg2

    def test_leverage_cap_and_liquidation_before_tp(self):
        set_trade_size(1000.0, user_id="liq1")
        ok, msg, pos = open_paper_trade(
            "BTC_USD", "BUY", 100.0, 90.0, 120.0, leverage=125.0, user_id="liq1"
        )
        assert ok is True
        assert pos["leverage"] == 5.0  # floor(0.5 / 10% SL distance)
        assert pos["liquidation_price"] == pytest.approx(80.5)
        assert "Leverage capped" in msg
        # Candle wicks through liquidation AND TP: liquidation wins, margin gone.
        df = pd.DataFrame([{"open": 100.0, "high": 125.0, "low": 79.0, "close": 110.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=df):
            alerts = check_open_trades(user_id="liq1")
        assert any("Liquidated" in a for a in alerts)
        hist = _load_paper_store().get_user_state("liq1").history[-1]
        assert hist.exit_reason == "LIQUIDATION"
        assert hist.pnl_usd == -1000.0

    def test_gap_through_sl_exits_at_open_not_exact_sl(self):
        open_paper_trade("SOL_USD", "BUY", 100.0, 95.0, 110.0, user_id="gap1")
        df = pd.DataFrame([{"open": 90.0, "high": 96.0, "low": 89.0, "close": 92.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=df):
            check_open_trades(user_id="gap1")
        hist = _load_paper_store().get_user_state("gap1").history[-1]
        assert hist.exit_reason == "SL_HIT"
        assert hist.exit_price == 90.0  # gapped open, worse than the 95 SL
        assert hist.pnl_usd < -100.0  # -10% on $1000, plus fees

    def test_funding_charged_for_time_held(self):
        import time as _time
        ok, _, pos = open_paper_trade("BTC_USD", "BUY", 100.0, 95.0, 110.0, user_id="fund1")
        store = _load_paper_store()
        store.get_user_state("fund1").positions[pos["id"]].entry_ts = _time.time() - 16 * 3600
        _save_paper_store(store)
        ok_c, _, hist = close_paper_trade(pos["id"], 100.0, user_id="fund1")
        assert ok_c is True
        # fees $0.50+$0.50, funding 2 x 0.01% x $1000 = $0.20
        assert hist["funding_usd"] == pytest.approx(0.20, abs=0.01)
        assert hist["pnl_usd"] == pytest.approx(-1.20, abs=0.02)

    def test_pending_limit_expiry_frees_margin(self):
        import time as _time
        ok, _, pos = open_paper_trade(
            "BTC_USD", "BUY", 90.0, 85.0, 100.0, user_id="exp1",
            order_type="LIMIT", current_price=95.0,
        )
        assert ok is True and pos["status"] == "PENDING_LIMIT"
        store = _load_paper_store()
        p = store.get_user_state("exp1").positions[pos["id"]]
        p.created_ts = _time.time() - 25 * 3600
        p.entry_ts = p.created_ts
        _save_paper_store(store)
        df = pd.DataFrame([{"open": 95.0, "high": 96.0, "low": 94.0, "close": 95.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=df):
            alerts = check_open_trades(user_id="exp1")
        assert any("EXPIRED" in a for a in alerts)
        assert pos["id"] not in _load_paper_store().get_user_state("exp1").positions

    def test_pending_fill_needs_trade_through_and_tp_waits_a_candle(self):
        ok, _, pos = open_paper_trade(
            "SOL_USD", "BUY", 145.0, 135.0, 155.0, user_id="thru1",
            order_type="LIMIT", current_price=150.0,
        )
        assert ok is True
        # Touching the limit exactly is not a fill.
        touch = pd.DataFrame([{"open": 150.0, "high": 151.0, "low": 145.0, "close": 146.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=touch):
            alerts = check_open_trades(user_id="thru1")
        assert not any("FILLED" in a for a in alerts)
        assert _load_paper_store().get_user_state("thru1").positions[pos["id"]].status == "PENDING_LIMIT"
        # Trade-through + TP in the same candle: fills, but TP not credited yet.
        both = pd.DataFrame([{"open": 150.0, "high": 160.0, "low": 144.9, "close": 150.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=both):
            alerts = check_open_trades(user_id="thru1")
        assert any("FILLED" in a for a in alerts)
        assert pos["id"] in _load_paper_store().get_user_state("thru1").positions
        # Next candle at TP closes it.
        tp = pd.DataFrame([{"open": 152.0, "high": 156.0, "low": 151.0, "close": 155.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=tp):
            check_open_trades(user_id="thru1")
        hist = _load_paper_store().get_user_state("thru1").history[-1]
        assert hist.exit_reason == "TP1_HIT"

    def test_pending_same_candle_sl_after_fill_is_honoured(self):
        ok, _, pos = open_paper_trade(
            "SOL_USD", "BUY", 145.0, 135.0, 155.0, user_id="thru2",
            order_type="LIMIT", current_price=150.0,
        )
        crash = pd.DataFrame([{"open": 150.0, "high": 151.0, "low": 130.0, "close": 132.0}])
        with patch("bot.paper_engine.fetch_live_candles", return_value=crash):
            check_open_trades(user_id="thru2")
        hist = _load_paper_store().get_user_state("thru2").history[-1]
        assert hist.exit_reason == "SL_HIT"
        assert hist.exit_price == 135.0

    def test_max_positions_and_save_failure_rollback(self):
        set_trade_size(10.0, user_id="max1")
        syms = ["BTC_USD", "ETH_USD", "SOL_USD", "XRP_USD", "DOGE_USD",
                "ADA_USD", "AVAX_USD", "LINK_USD", "DOT_USD", "LTC_USD"]
        for sym in syms:
            ok, _, _ = open_paper_trade(sym, "BUY", 100.0, 95.0, 110.0, user_id="max1")
            assert ok is True, sym
        ok, msg, _ = open_paper_trade("NEAR_USD", "BUY", 100.0, 95.0, 110.0, user_id="max1")
        assert ok is False and "Position limit" in msg

        with patch("bot.paper_engine._save_paper_store", return_value=False):
            ok, msg, pos = open_paper_trade("BTC_USD", "BUY", 100.0, 95.0, 110.0, user_id="savefail1")
        assert ok is False and pos is None
        assert len(_load_paper_store().get_user_state("savefail1").positions) == 0
