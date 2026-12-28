import unittest
from unittest.mock import patch
import pandas as pd

from bot.autopilot import AutoPilot, autopilot, run_cron_cycle
from bot.session_bot import ALL_WATCHLIST
from bot.signal_engine import SignalReport


class TestAutoPilot(unittest.TestCase):
    def setUp(self):
        self.ap = AutoPilot(min_confidence=80, cooldown_seconds=3600)

    def test_global_autopilot_uses_80_threshold_and_vip_broadcast(self):
        self.assertEqual(autopilot.min_confidence, 80)
        self.assertTrue(autopilot.broadcast_to_vips)

    def test_cooldown_logic(self):
        self.assertFalse(self.ap.is_on_cooldown("EUR_USD", "BUY"))
        self.ap.record_alert("EUR_USD", "BUY", 85, "Breakout")
        self.assertTrue(self.ap.is_on_cooldown("EUR_USD", "BUY"))
        # Cooldown is per symbol: opposite direction is blocked too (no flip-flop).
        self.assertTrue(self.ap.is_on_cooldown("EUR_USD", "SELL"))
        self.assertFalse(self.ap.is_on_cooldown("GBP_USD", "BUY"))

    def test_paused_state(self):
        self.ap.stop()
        self.assertFalse(self.ap.is_active)
        self.assertFalse(self.ap.scan_single_symbol("EUR_USD"))
        self.ap.resume()
        self.assertTrue(self.ap.is_active)

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_ignores_wait_signals(self, mock_fetch, mock_analyze, mock_send):
        mock_fetch.return_value = pd.DataFrame({"close": [1.0] * 100})
        mock_analyze.return_value = SignalReport("EURUSD", "WAIT", 40, "Neutral", None, None, None, "No setup")

        result = self.ap.scan_single_symbol("EUR_USD")
        self.assertFalse(result)
        mock_send.assert_not_called()

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_sends_single_alert_on_buy(self, mock_fetch, mock_analyze, mock_send):
        mock_fetch.return_value = pd.DataFrame({"close": [1.0] * 100})
        mock_send.return_value = True
        mock_analyze.return_value = SignalReport("EURUSD", "BUY", 90, "Bullish", 1.0850, 1.0820, 1.0910, "Breakout")

        result = self.ap.scan_single_symbol("EUR_USD")
        self.assertTrue(result)
        mock_send.assert_called_once()
        sent_text = mock_send.call_args[0][0]
        self.assertIn("AUTO-PILOT SIGNAL DETECTED", sent_text)
        self.assertIn("EURUSD", sent_text)
        self.assertIn("BUY SETUP", sent_text)
        kb = mock_send.call_args[1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(kb[0][0]["callback_data"], "paper_enter:EUR_USD:BUY:90")

        # Second attempt should be blocked by cooldown
        mock_send.reset_mock()
        result2 = self.ap.scan_single_symbol("EUR_USD")
        self.assertFalse(result2)
        mock_send.assert_not_called()

    @patch("bot.autopilot.get_crypto_signal_recipients", return_value=[6686703329, 111222])
    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_broadcasts_live_calls_to_admin_and_crypto_vips(self, mock_fetch, mock_analyze, mock_send, mock_recips):
        ap = AutoPilot(min_confidence=75, cooldown_seconds=3600, broadcast_to_vips=True)
        mock_fetch.return_value = pd.DataFrame({"close": [65000.0] * 100})
        mock_send.return_value = True
        mock_analyze.return_value = SignalReport("BTCUSD", "BUY", 92, "Bullish", 65000.0, 64000.0, 67000.0, "Breakout")

        result = ap.scan_single_symbol("BTC_USD")
        self.assertTrue(result)
        self.assertEqual(mock_send.call_count, 2)
        sent_chat_ids = [c.kwargs["chat_id"] for c in mock_send.call_args_list]
        self.assertEqual(sent_chat_ids, [6686703329, 111222])
        self.assertEqual(mock_send.call_args_list[0].kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "paper_enter:BTC_USD:BUY:92")

    @patch("bot.autopilot.autopilot")
    @patch("bot.access_control.process_due_broadcasts", return_value=["b1"])
    @patch("bot.poly_paper_engine.check_open_poly_trades", return_value=["p1", "p2"])
    @patch("bot.paper_engine.check_open_trades", return_value=["c1"])
    def test_run_cron_cycle_runs_autopilot_and_trade_checks(self, mock_ct, mock_pt, mock_bc, mock_ap):
        from bot.web_security import _LOCAL_LOCKS, _LOCAL_LOCKS_GUARD
        with _LOCAL_LOCKS_GUARD:
            _LOCAL_LOCKS.pop("autopilot:cron_scan_cadence", None)
        mock_ap.run_cycle.return_value = ["BTC_USD"]
        mock_ap.last_cycle_errors = []
        res = run_cron_cycle(run_autopilot=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "success")
        self.assertTrue(res["scan_ran"])
        self.assertEqual(res["symbols_scanned"], len(ALL_WATCHLIST))
        self.assertEqual(res["alerts_triggered"], ["BTC_USD"])
        self.assertEqual(res["paper_trade_alerts"], 1)
        self.assertEqual(res["poly_trade_alerts"], 2)
        self.assertEqual(res["broadcasts_executed"], ["b1"])
        mock_ap.run_cycle.assert_called_once()

        mock_ap.reset_mock()
        res_trades = run_cron_cycle(run_autopilot=False)
        self.assertFalse(res_trades["scan_ran"])
        self.assertEqual(res_trades["scan_errors"], [])
        self.assertEqual(res_trades["symbols_scanned"], 0)
        self.assertEqual(res_trades["alerts_triggered"], [])
        mock_ap.run_cycle.assert_not_called()

    def test_golden_hours_window_wat_logic(self):
        from datetime import datetime, timezone
        ap = AutoPilot(min_confidence=75, schedule_mode="golden_wat")
        # 07:30 UTC = 08:30 WAT (Golden Morning)
        self.assertTrue(ap.is_within_scan_window(datetime(2026, 11, 23, 7, 30, tzinfo=timezone.utc)))
        # 13:30 UTC = 14:30 WAT (US Open chop -> outside)
        self.assertFalse(ap.is_within_scan_window(datetime(2026, 11, 23, 13, 30, tzinfo=timezone.utc)))
        # 15:30 UTC = 16:30 WAT (Afternoon Sweet Spot)
        self.assertTrue(ap.is_within_scan_window(datetime(2026, 11, 23, 15, 30, tzinfo=timezone.utc)))
        # 19:00 UTC = 20:00 WAT (Evening chop -> outside)
        self.assertFalse(ap.is_within_scan_window(datetime(2026, 11, 23, 19, 0, tzinfo=timezone.utc)))

        ap.set_schedule_mode("24/7")
        self.assertTrue(ap.is_within_scan_window(datetime(2026, 11, 23, 19, 0, tzinfo=timezone.utc)))

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_cloud_alert_lock_prevents_duplicate_buzz(self, mock_fetch, mock_analyze, mock_send):
        ap = AutoPilot(min_confidence=75)
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("SOLUSD", "BUY", 92, "Bullish", 100.0, 98.0, 102.0, "SMC Sweep")
        with patch.object(ap, "_claim_cloud_alert_lock", return_value=False):
            sent = ap.scan_single_symbol("SOL_USD")
        self.assertFalse(sent)
        mock_send.assert_not_called()

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_cycle_sends_only_the_highest_confidence_candidate(self, mock_fetch, mock_analyze, mock_send):
        """A market-wide move must not create a basket of correlated alerts."""
        ap = AutoPilot(min_confidence=75, cooldown_seconds=3600, max_alerts_per_cycle=1)
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})

        def reports(symbol, *_args, **_kwargs):
            confidence = {
                "BTC_USD": 92,
                "ETH_USD": 95,
                "SOL_USD": 91,
            }.get(symbol, 40)
            action = "BUY" if confidence >= 75 else "WAIT"
            return SignalReport(symbol, action, confidence, "Bullish", 100.0, 98.0, 102.0, "Test")

        mock_send.return_value = True
        mock_analyze.side_effect = reports
        with patch("bot.autopilot.ALL_WATCHLIST", ["BTC_USD", "ETH_USD", "SOL_USD"]):
            triggered = ap.run_cycle()

        self.assertEqual(triggered, ["ETH_USD"])
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(
            mock_send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
            "paper_enter:ETH_USD:BUY:95",
        )

    @patch("bot.telegram_commands.send_telegram_message")
    def test_autopilot_golden_and_247_commands(self, mock_send):
        from bot.access_control import ADMIN_CHAT_ID
        from bot.telegram_commands import handle_message

        orig_mode = autopilot.schedule_mode
        try:
            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/autopilot golden"})
            self.assertEqual(autopilot.schedule_mode, "golden_wat")
            self.assertIn("Golden Hours Only", mock_send.call_args[0][0])

            handle_message({"chat": {"id": ADMIN_CHAT_ID}, "from": {"id": ADMIN_CHAT_ID}, "text": "/autopilot 24/7"})
            self.assertEqual(autopilot.schedule_mode, "24/7")
            self.assertIn("24/7 All Hours", mock_send.call_args[0][0])
        finally:
            autopilot.schedule_mode = orig_mode

    @patch("api.index.run_cron_cycle", return_value={"ok": True, "status": "success", "symbols_scanned": 25})
    def test_vercel_index_post_cron_without_body_runs_cycle(self, mock_cron):
        import io
        import json
        from api.index import handler

        h = object.__new__(handler)
        h.path = "/api/cron"
        h.headers = {"Content-Length": "0"}
        h.rfile = io.BytesIO(b"")
        h.wfile = io.BytesIO()
        h.send_response = lambda *_args: None
        h.send_header = lambda *_args: None
        h.end_headers = lambda: None

        h.do_POST()
        mock_cron.assert_called_once_with(run_autopilot=True)
        body = json.loads(h.wfile.getvalue().decode("utf-8"))
        self.assertEqual(body["status"], "success")

        mock_cron.reset_mock()
        h.path = "/api/cron?mode=trades"
        h.rfile = io.BytesIO(b"")
        h.wfile = io.BytesIO()
        h.do_POST()
        mock_cron.assert_called_once_with(run_autopilot=False)


    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_failed_send_does_not_burn_cooldown(self, mock_fetch, mock_analyze, mock_send):
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("BTCUSD", "BUY", 90, "Bullish", 100.0, 98.0, 102.0, "Breakout")
        mock_send.side_effect = RuntimeError("telegram down")

        self.assertFalse(self.ap.scan_single_symbol("BTC_USD"))
        self.assertFalse(self.ap.is_on_cooldown("BTC_USD", "BUY"))
        self.assertEqual(self.ap.alert_history, [])
        # Freshness wiring: live price + require_fresh passed through.
        self.assertEqual(mock_analyze.call_args.kwargs.get("live_price"), 100.0)
        self.assertTrue(mock_analyze.call_args.kwargs.get("require_fresh"))

        # Once Telegram recovers the same signal can still go out.
        mock_send.side_effect = None
        mock_send.return_value = True
        self.assertTrue(self.ap.scan_single_symbol("BTC_USD"))
        self.assertTrue(self.ap.is_on_cooldown("BTC_USD", "BUY"))
        sent_text = mock_send.call_args[0][0]
        self.assertIn("setup score", sent_text)
        self.assertIn("not a win probability", sent_text)
        self.assertNotIn("Confidence)", sent_text)
        # Outcome-logging fields stored for later score calibration.
        hist = self.ap.alert_history[-1]
        self.assertEqual(hist["entry"], 100.0)
        self.assertEqual(hist["sl"], 98.0)
        self.assertEqual(hist["tp"], 102.0)
        self.assertIn("ts", hist)

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_flip_flop_blocked_by_symbol_cooldown(self, mock_fetch, mock_analyze, mock_send):
        self.ap.record_alert("BTC_USD", "BUY", 88, "Breakout", entry=100.0, sl=98.0, tp=102.0)
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("BTCUSD", "SELL", 91, "Bearish", 100.0, 102.0, 98.0, "Breakdown")

        self.assertFalse(self.ap.scan_single_symbol("BTC_USD"))
        mock_send.assert_not_called()

    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_same_direction_cap_blocks_fourth_alert_in_4h(self, mock_fetch, mock_analyze, mock_send):
        for sym in ("ETH_USD", "SOL_USD", "XRP_USD"):
            self.ap.record_alert(sym, "BUY", 85, "Breakout", entry=10.0, sl=9.0, tp=12.0)
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("BTCUSD", "BUY", 92, "Bullish", 100.0, 98.0, 102.0, "Breakout")

        self.assertFalse(self.ap.scan_single_symbol("BTC_USD"))
        mock_send.assert_not_called()
        self.assertFalse(self.ap.is_on_cooldown("BTC_USD", "BUY"))

        # Opposite direction is not capped by the BUY basket.
        mock_send.return_value = True
        mock_analyze.return_value = SignalReport("BTCUSD", "SELL", 92, "Bearish", 100.0, 102.0, 98.0, "Breakdown")
        self.assertTrue(self.ap.scan_single_symbol("BTC_USD"))
        mock_send.assert_called_once()

    @patch("bot.news_engine.fetch_latest_news", return_value=[])
    @patch("bot.autopilot.fetch_live_candles", side_effect=RuntimeError("venue down"))
    def test_fetch_failures_recorded_not_silent(self, mock_fetch, mock_news):
        with patch("bot.autopilot.ALL_WATCHLIST", ["BTC_USD", "ETH_USD"]):
            triggered = self.ap.run_cycle()
        self.assertEqual(triggered, [])
        self.assertEqual(len(self.ap.last_cycle_errors), 2)
        self.assertTrue(any("BTC_USD" in e for e in self.ap.last_cycle_errors))
        status = self.ap.get_status_text()
        self.assertIn("Last Scan Errors", status)
        self.assertIn("Setup Score", status)
        self.assertNotIn("Min Confidence", status)


class TestReliabilityFixes(unittest.TestCase):
    def setUp(self):
        from bot.web_security import _LOCAL_LOCKS, _LOCAL_LOCKS_GUARD
        with _LOCAL_LOCKS_GUARD:
            _LOCAL_LOCKS.pop("autopilot:cron_scan_cadence", None)
        self.ap = AutoPilot(min_confidence=80, cooldown_seconds=3600)

    def test_cadence_default_is_300(self):
        import os
        from unittest.mock import patch as _p
        from bot.autopilot import _cron_interval_seconds, DEFAULT_CRON_INTERVAL_SECONDS
        self.assertEqual(DEFAULT_CRON_INTERVAL_SECONDS, 300)
        with _p.dict(os.environ, {}, clear=False):
            os.environ.pop("AUTOPILOT_CRON_INTERVAL_SEC", None)
            self.assertEqual(_cron_interval_seconds(), 300)
            os.environ["AUTOPILOT_CRON_INTERVAL_SEC"] = "garbage"
            self.assertEqual(_cron_interval_seconds(), 300)

    @patch("bot.poly_paper_engine.check_open_poly_trades", return_value=[])
    @patch("bot.paper_engine.check_open_trades", return_value=[])
    @patch("bot.access_control.process_due_broadcasts", return_value=[])
    @patch("bot.autopilot.autopilot")
    def test_crashed_scan_releases_cadence_for_retry(self, mock_ap, mock_bc, mock_pt, mock_ct):
        mock_ap.run_cycle.side_effect = RuntimeError("boom")
        mock_ap.last_cycle_errors = ["stale"]
        res = run_cron_cycle(run_autopilot=True)
        self.assertTrue(res["scan_ran"])
        self.assertEqual(res["symbols_scanned"], 0)
        self.assertIn("boom", res["scan_errors"][0])
        # Next poke retries instead of being cadence-blocked.
        mock_ap.run_cycle.side_effect = None
        mock_ap.run_cycle.return_value = []
        mock_ap.last_cycle_errors = []
        res2 = run_cron_cycle(run_autopilot=True)
        self.assertTrue(res2["scan_ran"])
        # Third poke inside the window is cadence-blocked, no stale errors.
        res3 = run_cron_cycle(run_autopilot=True)
        self.assertFalse(res3["scan_ran"])
        self.assertEqual(res3["scan_errors"], [])
        self.assertEqual(res3["symbols_scanned"], 0)

    def test_claim_lock_short_ttl_and_extend_after_delivery(self):
        from bot.autopilot import CLAIM_LOCK_TTL_SECONDS
        self.assertEqual(CLAIM_LOCK_TTL_SECONDS, 180)
        with patch("bot.autopilot.acquire_redis_lock_token", return_value="tok123") as mock_acq, \
             patch.dict("os.environ", {"UPSTASH_REDIS_REST_URL": "https://x", "UPSTASH_REDIS_REST_TOKEN": "t"}):
            token = self.ap._claim_cloud_alert_lock("BTC_USD", "BUY")
        self.assertEqual(token, "tok123")
        self.assertEqual(mock_acq.call_args.kwargs["ttl_seconds"], 180)
        with patch("bot.autopilot.extend_redis_lock_token", return_value=True) as mock_ext:
            self.ap._extend_cloud_alert_lock("BTC_USD", "tok123")
        self.assertEqual(mock_ext.call_args[0][2], self.ap.cooldown_seconds)
        with patch("bot.autopilot.release_redis_lock_token") as mock_rel:
            self.ap._release_cloud_alert_lock("BTC_USD", "tok123")
        mock_rel.assert_called_once_with("autopilot_lock:BTC_USD", "tok123")

    @patch("bot.autopilot.send_telegram_message", return_value=False)
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_false_delivery_does_not_burn_cooldown_and_retries_primary(self, mock_fetch, mock_analyze, mock_send):
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("BTCUSD", "BUY", 90, "Bullish", 100.0, 98.0, 102.0, "Breakout")
        self.assertFalse(self.ap.scan_single_symbol("BTC_USD"))
        self.assertEqual(mock_send.call_count, 2)  # primary + one retry
        self.assertFalse(self.ap.is_on_cooldown("BTC_USD", "BUY"))
        self.assertEqual(self.ap.alert_history, [])

    @patch("bot.autopilot.get_crypto_signal_recipients", return_value=[111, 222, 333])
    @patch("bot.autopilot.send_telegram_message")
    @patch("bot.autopilot.analyze_setup")
    @patch("bot.autopilot.fetch_live_candles")
    def test_only_true_counts_as_delivered(self, mock_fetch, mock_analyze, mock_send, mock_recips):
        ap = AutoPilot(min_confidence=80, cooldown_seconds=3600, broadcast_to_vips=True)
        mock_fetch.return_value = pd.DataFrame({"close": [100.0] * 100})
        mock_analyze.return_value = SignalReport("BTCUSD", "BUY", 90, "Bullish", 100.0, 98.0, 102.0, "Breakout")
        mock_send.side_effect = lambda msg, chat_id=None, **kw: chat_id == 222
        self.assertTrue(ap.scan_single_symbol("BTC_USD"))
        self.assertTrue(ap.is_on_cooldown("BTC_USD", "BUY"))


class TestDualTimeframe(unittest.TestCase):
    """1H / 4H / CONFLUENCE signal types (owner-approved design)."""

    def setUp(self):
        self.ap = AutoPilot(min_confidence=80)  # default 4h cooldown

    @staticmethod
    def _report(action, conf, entry=100.0):
        if action == "WAIT":
            return SignalReport("BTCUSD", "WAIT", conf, "Neutral", None, None, None, "No setup")
        sl = entry - 2.0 if action == "BUY" else entry + 2.0
        tp = entry + 4.0 if action == "BUY" else entry - 4.0
        return SignalReport("BTCUSD", action, conf, "Bullish", entry, sl, tp, "Setup",
                            tp1=tp, tp2=tp, tp3=tp)

    def _scan(self, ap, by_interval, symbol="BTC_USD"):
        """by_interval: {"1h": (action, conf), "4h": (action, conf)}"""
        def analyze(sym, _df, **kwargs):
            action, conf = by_interval[kwargs["interval"]]
            return self._report(action, conf)
        with patch("bot.autopilot.fetch_live_candles",
                   return_value=pd.DataFrame({"close": [100.0] * 100})), \
             patch("bot.autopilot.analyze_setup", side_effect=analyze), \
             patch("bot.autopilot.send_telegram_message", return_value=True) as mock_send:
            sent = ap.scan_single_symbol(symbol)
        return sent, mock_send

    def test_confluence_label_scores_sizing_and_all_cooldowns(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 84), "4h": ("BUY", 92)})
        self.assertTrue(sent)
        mock_send.assert_called_once()  # one ping, not two
        text = mock_send.call_args[0][0]
        self.assertIn("🔥 1H + 4H CONFLUENCE", text)
        self.assertIn("1H <code>84/100</code>", text)
        self.assertIn("4H <code>92/100</code>", text)
        self.assertIn("full size", text)
        hist = self.ap.alert_history[-1]
        self.assertEqual(hist["timeframe"], "CONFLUENCE")
        self.assertEqual((hist["score_1h"], hist["score_4h"]), (84, 92))
        # Confluence sets every type's cooldown.
        for signal_type in ("1H", "4H", "CONFLUENCE"):
            self.assertTrue(self.ap.is_on_cooldown("BTC_USD", "BUY", signal_type))
        # And a repeat scan sends nothing.
        sent2, mock_send2 = self._scan(self.ap, {"1h": ("BUY", 84), "4h": ("BUY", 92)})
        self.assertFalse(sent2)
        mock_send2.assert_not_called()

    def test_1h_only_label_and_confluence_upgrade_not_blocked(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 92), "4h": ("WAIT", 50)})
        self.assertTrue(sent)
        text = mock_send.call_args[0][0]
        self.assertIn("🕐 1H SIGNAL", text)
        self.assertIn("half size", text)
        self.assertTrue(self.ap.is_on_cooldown("BTC_USD", "BUY", "1H"))
        self.assertFalse(self.ap.is_on_cooldown("BTC_USD", "BUY", "4H"))
        self.assertFalse(self.ap.is_on_cooldown("BTC_USD", "BUY", "CONFLUENCE"))
        # 4H catches up same-direction: confluence upgrade still sends.
        sent2, mock_send2 = self._scan(self.ap, {"1h": ("BUY", 92), "4h": ("BUY", 93)})
        self.assertTrue(sent2)
        self.assertIn("🔥 1H + 4H CONFLUENCE", mock_send2.call_args[0][0])

    def test_4h_only_label(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("WAIT", 40), "4h": ("SELL", 90)})
        self.assertTrue(sent)
        text = mock_send.call_args[0][0]
        self.assertIn("🕓 4H SIGNAL", text)
        self.assertIn("normal size", text)
        self.assertEqual(self.ap.alert_history[-1]["timeframe"], "4H")

    def test_opposite_timeframes_send_4h_single(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 95), "4h": ("SELL", 85)})
        self.assertTrue(sent)
        text = mock_send.call_args[0][0]
        self.assertIn("🕓 4H SIGNAL", text)
        self.assertIn("SELL SETUP", text)

    def test_priority_confluence_beats_higher_scoring_singles(self):
        ap = AutoPilot(min_confidence=80, max_alerts_per_cycle=1)
        table = {
            ("BTC_USD", "1h"): ("WAIT", 40), ("BTC_USD", "4h"): ("BUY", 95),
            ("ETH_USD", "1h"): ("BUY", 82), ("ETH_USD", "4h"): ("BUY", 92),
            ("SOL_USD", "1h"): ("BUY", 97), ("SOL_USD", "4h"): ("WAIT", 40),
        }
        def analyze(sym, _df, **kwargs):
            action, conf = table[(sym, kwargs["interval"])]
            return self._report(action, conf)
        with patch("bot.autopilot.ALL_WATCHLIST", ["BTC_USD", "ETH_USD", "SOL_USD"]), \
             patch("bot.autopilot.fetch_live_candles",
                   return_value=pd.DataFrame({"close": [100.0] * 100})), \
             patch("bot.autopilot.analyze_setup", side_effect=analyze), \
             patch("bot.autopilot.send_telegram_message", return_value=True) as mock_send, \
             patch("bot.news_engine.fetch_latest_news", return_value=[]):
            triggered = ap.run_cycle()
        self.assertEqual(triggered, ["ETH_USD"])
        self.assertIn("CONFLUENCE", mock_send.call_args[0][0])

    def test_cooldown_ttls_and_lock_keys_per_type(self):
        self.assertEqual(self.ap.cooldown_seconds_for("1H"), 3600)
        self.assertEqual(self.ap.cooldown_seconds_for("4H"), 14400)
        self.assertEqual(self.ap.cooldown_seconds_for("CONFLUENCE"), 14400)
        self.assertEqual(AutoPilot._lock_key("BTC_USD", "4H"), "autopilot_lock:BTC_USD")
        self.assertEqual(AutoPilot._lock_key("BTC_USD", "1H"), "autopilot_lock:BTC_USD:1H")
        self.assertEqual(AutoPilot._lock_key("BTC_USD", "CONFLUENCE"),
                         "autopilot_lock:BTC_USD:CONFLUENCE")
        with patch("bot.autopilot.extend_redis_lock_token", return_value=True) as mock_ext:
            self.ap._extend_cloud_alert_lock("BTC_USD", "tok", "1H")
        self.assertEqual(mock_ext.call_args[0], ("autopilot_lock:BTC_USD:1H", "tok", 3600))


class TestBuyBar90(TestDualTimeframe):
    """BUY>=90 / SELL>=80 AutoPilot bar (2020-2026 backtest)."""

    def test_buy_85_rejected_sell_85_accepted(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("WAIT", 40), "4h": ("BUY", 85)})
        self.assertFalse(sent); mock_send.assert_not_called()
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 85), "4h": ("WAIT", 40)})
        self.assertFalse(sent); mock_send.assert_not_called()
        sent, mock_send = self._scan(self.ap, {"1h": ("WAIT", 40), "4h": ("SELL", 85)})
        self.assertTrue(sent)
        self.assertIn("SELL ≥80/100", mock_send.call_args[0][0])
        self.assertIn("ADX ≥20", mock_send.call_args[0][0])

    def test_buy_92_accepted(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("WAIT", 40), "4h": ("BUY", 92)})
        self.assertTrue(sent)
        self.assertIn("BUY ≥90/100", mock_send.call_args[0][0])

    def test_confluence_buy_needs_4h_90_no_1h_fallback(self):
        # 1H leg may be in the 80s if 4H leg >= 90.
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 84), "4h": ("BUY", 92)})
        self.assertTrue(sent)
        self.assertIn("CONFLUENCE", mock_send.call_args[0][0])
        # 4H leg under 90: no confluence and no 1H-only bypass, even
        # with a 92 on 1H.
        ap2 = AutoPilot(min_confidence=80)
        sent, mock_send = self._scan(ap2, {"1h": ("BUY", 92), "4h": ("BUY", 88)})
        self.assertFalse(sent); mock_send.assert_not_called()

    def test_opposite_buy_85_sell_85_sends_sell(self):
        sent, mock_send = self._scan(self.ap, {"1h": ("BUY", 85), "4h": ("SELL", 85)})
        self.assertTrue(sent)
        self.assertIn("SELL SETUP", mock_send.call_args[0][0])
