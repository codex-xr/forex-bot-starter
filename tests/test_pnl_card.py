import io
from unittest.mock import patch
from PIL import Image
import pytest

from bot.access_control import _STORE, ADMIN_CHAT_ID, generate_key, redeem_key
from bot.paper_engine import _load_paper_store, close_paper_trade, open_paper_trade, reset_paper_account
from bot.pnl_card import (
    _BG_BYTES_CACHE,
    _CARD_STORE,
    get_pnl_card_config,
    render_pnl_card_png,
)
from bot.poly_paper_engine import (
    _load_poly_store,
    check_open_poly_trades,
    open_poly_trade,
    reset_poly_wallet,
)
from bot.polymarket_engine import evaluate_kalshi_market
from bot.telegram_commands import handle_callback_query, handle_message


@pytest.fixture(autouse=True)
def clean_pnl_card_test_state(monkeypatch):
    monkeypatch.setattr("bot.poly_paper_engine._load_poly_from_cloud", lambda: None)
    monkeypatch.setattr("bot.poly_paper_engine._save_poly_to_cloud", lambda payload: None)
    monkeypatch.setattr("bot.access_control._load_store", lambda force=False: _STORE)
    monkeypatch.setattr("bot.access_control._save_store", lambda: None)
    monkeypatch.setattr("bot.telegram_commands.telegram_request", lambda *a, **kw: {"ok": True})
    _STORE["keys"].clear()
    _STORE["users"].clear()
    _CARD_STORE.clear()
    _BG_BYTES_CACHE.clear()
    _load_poly_store().users.clear()


def _make_sample_jpeg_bytes(color=(30, 90, 180)) -> bytes:
    img = Image.new("RGB", (800, 1000), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_crypto_close_attaches_manual_flex_button_never_auto_sends_photo():
    uid = ADMIN_CHAT_ID
    reset_paper_account(10000.0, user_id=uid)
    ok, _, pos = open_paper_trade("BTC_USD", "BUY", 90000.0, 88000.0, 95000.0, size_usd=250.0, leverage=10.0, user_id=uid, confidence=86)
    assert ok and pos is not None

    import pandas as pd
    mock_df = pd.DataFrame([{"open": 93000.0, "high": 93500.0, "low": 92800.0, "close": 93150.0}])

    with patch("bot.telegram_commands.fetch_live_candles", return_value=mock_df), \
         patch("bot.telegram_commands.send_telegram_message") as mock_msg, \
         patch("bot.telegram_commands.send_telegram_photo") as mock_photo:
        handle_message({"chat": {"id": uid}, "from": {"id": uid, "username": "boss"}, "text": "/close BTC"})
        # Must NOT auto-send PnL card photo on close
        mock_photo.assert_not_called()
        assert mock_msg.called
        kb = mock_msg.call_args[1]["reply_markup"]["inline_keyboard"]
        flex_btn = kb[0][0]
        assert flex_btn["text"] == "🔥 Flex PnL"
        assert flex_btn["callback_data"].startswith("flex_c:")
        assert len(flex_btn["callback_data"].encode("utf-8")) <= 64

        # Now user manually taps "🔥 Flex PnL" -> generates crisp 1200x675 PNG!
        handle_callback_query({
            "id": "cb_flex_c",
            "from": {"id": uid, "username": "boss"},
            "message": {"chat": {"id": uid}},
            "data": flex_btn["callback_data"],
        })
        assert mock_photo.call_count == 1
        png_bytes = mock_photo.call_args[0][0]
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        im = Image.open(io.BytesIO(png_bytes))
        assert im.size == (1200, 675)


def test_kalshi_tp1_and_manual_close_attach_flex_button_and_render_poly_card():
    uid = 884401
    p_key, _ = generate_key("30d", access_tier="poly")
    redeem_key(uid, {"username": "kalshi_pro"}, p_key)
    reset_poly_wallet(100.0, user_id=uid)

    # Game date must be in the future: strict maturity checks reject past games.
    from datetime import datetime, timedelta, timezone
    _now = datetime.now(timezone.utc)
    game_day = (_now + timedelta(days=1)).strftime("%y%b%d").upper()
    long_ticker = f"KXNBAGAME-{game_day}NYKCLE-NEWYORKKNICKSLONGTICKERTEST12345"
    sig = evaluate_kalshi_market({
        "ticker": long_ticker,
        "event_ticker": f"KXNBAGAME-{game_day}NYKCLE",
        "_event_title": "New York vs Cleveland",
        "_event_category": "Sports",
        "title": "New York wins",
        "yes_sub_title": "New York",
        "status": "active",
        "expected_expiration_time": (_now + timedelta(days=1)).isoformat(),
        "close_time": (_now + timedelta(days=2)).isoformat(),
        "yes_bid_dollars": "0.4100",
        "yes_ask_dollars": "0.4200",
        "volume_24h_fp": "120000.00",
        "open_interest_fp": "65000.00",
        # True-fade sports logic: BUY NO into rising YES hype.
        "oneHourPriceChange": 0.01,
        "oneDayPriceChange": 0.03,
        "oneWeekPriceChange": 0.05,
    }, check_crypto_live=False)
    assert sig is not None
    ok, _, _ = open_poly_trade(sig, user_id=uid)
    assert ok

    with patch("bot.poly_paper_engine.get_live_share_price", return_value=(sig.tp1 + 0.02, False, None)), \
         patch("bot.poly_paper_engine.send_telegram_message") as mock_tp_msg, \
         patch("bot.telegram_commands.send_telegram_photo") as mock_photo:
        alerts = check_open_poly_trades(user_id=uid)
        assert len(alerts) == 1
        mock_photo.assert_not_called()
        tp_kb = mock_tp_msg.call_args[1]["reply_markup"]["inline_keyboard"]
        flex_cb = tp_kb[0][0]["callback_data"]
        assert tp_kb[0][0]["text"] == "🔥 Flex PnL"
        assert flex_cb.startswith("flex_p:")
        assert len(flex_cb.encode("utf-8")) <= 64

        # Manually tap "🔥 Flex PnL"
        handle_callback_query({
            "id": "cb_flex_p",
            "from": {"id": uid, "username": "kalshi_pro"},
            "message": {"chat": {"id": uid}},
            "data": flex_cb,
        })
        assert mock_photo.call_count == 1
        png_bytes = mock_photo.call_args[0][0]
        im = Image.open(io.BytesIO(png_bytes))
        assert im.size == (1200, 675)


def test_custom_picture_upload_usd_privacy_toggle_and_group_chat_safety():
    uid = 884402
    b_key, _ = generate_key("30d", access_tier="both")
    redeem_key(uid, {"username": "flex_artist"}, b_key)

    # 1. Random photo in a group chat (without awaiting_photo and without /pnlcard caption) is ignored
    with patch("bot.telegram_commands.send_telegram_message") as mock_grp:
        handle_message({
            "chat": {"id": -100999, "type": "supergroup"},
            "from": {"id": uid, "username": "flex_artist"},
            "photo": [{"file_id": "random_grp_pic", "width": 800, "height": 600}],
        })
        mock_grp.assert_not_called()
    assert get_pnl_card_config(uid).bg_file_id == ""

    # 2. Tap "Upload Custom Picture" -> send photo -> saved!
    with patch("bot.telegram_commands.send_telegram_message") as mock_msg:
        handle_callback_query({
            "id": "cb_up",
            "from": {"id": uid, "username": "flex_artist"},
            "message": {"chat": {"id": uid, "type": "private"}},
            "data": "pnlcard:upload",
        })
        assert "Send Your Custom PnL Card Picture" in mock_msg.call_args[0][0]

        handle_message({
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "username": "flex_artist"},
            "photo": [
                {"file_id": "thumb_small", "width": 160, "height": 160},
                {"file_id": "hd_custom_bg_file_id", "width": 1280, "height": 720},
            ],
        })
        assert "Custom Flex PnL Background Picture Saved" in mock_msg.call_args[0][0]

    cfg = get_pnl_card_config(uid)
    assert cfg.bg_file_id == "hd_custom_bg_file_id"

    # 3. Toggle $ Amount OFF and set custom trader handle
    with patch("bot.telegram_commands.send_telegram_message"):
        handle_callback_query({
            "id": "cb_usd",
            "from": {"id": uid, "username": "flex_artist"},
            "message": {"chat": {"id": uid}},
            "data": "pnlcard:toggle_usd",
        })
        handle_message({
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "username": "flex_artist"},
            "text": "/pnlcard name @GoatKing",
        })

    cfg2 = get_pnl_card_config(uid)
    assert cfg2.show_usd is False
    assert cfg2.show_stake is True
    assert cfg2.custom_handle == "@GoatKing"

    # 3b. Toggle Entry Stake OFF independently, and verify Hide Both / Show Both work too
    with patch("bot.telegram_commands.send_telegram_message") as mock_studio_msg:
        handle_callback_query({
            "id": "cb_stk",
            "from": {"id": uid, "username": "flex_artist"},
            "message": {"chat": {"id": uid}},
            "data": "pnlcard:toggle_stake",
        })
        assert "EVIL.FUN PNL CARD STUDIO" in mock_studio_msg.call_args[0][0]
    cfg3 = get_pnl_card_config(uid)
    assert cfg3.show_usd is False
    assert cfg3.show_stake is False

    # 4. Preview card composites the downloaded custom JPEG background cleanly & includes 1-tap Profit/Stake toggles
    sample_jpg = _make_sample_jpeg_bytes((140, 40, 190))
    with patch("bot.telegram_commands.download_telegram_file_bytes", return_value=sample_jpg), \
         patch("bot.telegram_commands.send_telegram_photo") as mock_preview_photo:
        handle_callback_query({
            "id": "cb_prev",
            "from": {"id": uid, "username": "flex_artist"},
            "message": {"chat": {"id": uid}},
            "data": "pnlcard:preview:poly",
        })
        assert mock_preview_photo.call_count == 1
        out_png = mock_preview_photo.call_args[0][0]
        prev_kb = mock_preview_photo.call_args[1]["reply_markup"]["inline_keyboard"]
        assert prev_kb[0][0]["callback_data"] == "pnlcard:q_usd:prev_p"
        assert prev_kb[0][1]["callback_data"] == "pnlcard:q_stk:prev_p"
        im = Image.open(io.BytesIO(out_png))
        assert im.size == (1200, 675)

        # Tapping 1-tap Profit $ button directly under the preview card flips show_usd ON and re-renders immediately
        handle_callback_query({
            "id": "cb_quick_usd",
            "from": {"id": uid, "username": "flex_artist"},
            "message": {"chat": {"id": uid}},
            "data": "pnlcard:q_usd:prev_p",
        })
        assert mock_preview_photo.call_count == 2
        assert get_pnl_card_config(uid).show_usd is True
        assert get_pnl_card_config(uid).show_stake is False


def test_pnl_card_uses_signal_score_wording_not_confidence():
    import pathlib
    src = pathlib.Path("bot/pnl_card.py").read_text()
    assert "CONFIDENCE" not in src
    assert "SIGNAL SCORE {confidence}/100" in src
    png = render_pnl_card_png(
        market_type="poly", title="Example market", side_badge="BUY NO",
        is_bull_side=False, pnl_pct=12.5, pnl_usd=1.25,
        entry_label="52.0¢", exit_label="58.0¢", status_badge="CASHED OUT",
        confidence=82,
    )
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
