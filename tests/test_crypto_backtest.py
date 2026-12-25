from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from bot.crypto_backtest import backtest_symbol


def _prices(n=260, price=100.0):
    return pd.DataFrame({
        "time": pd.date_range("2026-01-01", periods=n, freq="4h", tz="UTC").astype(str),
        "open": [price] * n,
        "high": [price + 0.5] * n,
        "low": [price - 0.5] * n,
        "close": [price] * n,
    })


def _signal_at(window_len, action="BUY", entry=100.0, sl=98.0, tp=104.0, score=80):
    """analyze_setup double: fires once, when the window reaches window_len bars."""
    fired = {"done": False}

    def fake(symbol, window, min_confidence=75):
        if len(window) == window_len and not fired["done"]:
            fired["done"] = True
            return SimpleNamespace(
                action=action, entry=entry, stop_loss=sl, take_profit=tp,
                tp1=tp, confidence=score, reason="Test setup",
            )
        return SimpleNamespace(
            action="WAIT", entry=None, stop_loss=None, take_profit=None,
            tp1=None, confidence=40, reason="No setup",
        )

    return fake


def test_next_open_entry_with_slippage_and_fees():
    prices = _prices()
    # Signal bar is index 220 (window len 221). Next bar opens at 101, then
    # price runs to the shifted target (entry ~101.05 + 4 = 105.05).
    prices.loc[221, ["open", "high", "low", "close"]] = [101.0, 101.5, 100.5, 101.0]
    prices.loc[222, ["open", "high", "low", "close"]] = [101.0, 106.0, 100.5, 105.0]
    with patch("bot.crypto_backtest.analyze_setup", side_effect=_signal_at(221)):
        res = backtest_symbol("BTC_USD", prices=prices, fee_bps=5, slippage_bps=5)

    assert res["costs_included"] is True
    assert res["total_trades"] == 1
    trade = res["trades"][0]
    assert trade["signal_bar"] == 220
    assert trade["entry_bar"] == 221
    # Entry is next open + adverse slippage, NOT the signal entry/close.
    assert trade["entry"] == pytest.approx(101.0 * 1.0005)
    assert trade["sl"] == pytest.approx(trade["entry"] - 2.0)
    assert trade["tp"] == pytest.approx(trade["entry"] + 4.0)
    assert trade["reason"] == "TP"
    assert trade["result"] == "WIN"
    # ~2R gross (exit slippage shaves a little) minus fees on both sides.
    assert 1.9 < trade["gross_r"] < 2.0
    assert trade["fees_r"] > 0
    assert trade["r"] < trade["gross_r"]
    assert res["net_r"] == pytest.approx(trade["r"])
    assert res["expectancy_r"] == pytest.approx(trade["r"])
    assert res["score_buckets"]["75-84"]["trades"] == 1
    assert len(res["folds"]) == 3
    lo, hi = res["win_rate_ci95_pct"]
    assert 0 <= lo < 100 <= hi or hi == 100.0
    assert res["period_start"] and res["period_end"]


def test_gap_through_stop_exits_at_open_worse_than_minus_1r():
    prices = _prices()
    prices.loc[221, ["open", "high", "low", "close"]] = [100.0, 100.5, 99.5, 100.0]
    # Next bar gaps straight through the ~98.05 stop to 95.
    prices.loc[222, ["open", "high", "low", "close"]] = [95.0, 96.0, 94.0, 95.0]
    with patch("bot.crypto_backtest.analyze_setup", side_effect=_signal_at(221)):
        res = backtest_symbol("BTC_USD", prices=prices)

    trade = res["trades"][0]
    assert trade["reason"] == "SL_GAP"
    assert trade["exit_price"] == pytest.approx(95.0 * 0.9995)
    assert trade["r"] < -1.0  # gap loss is not forgiven back to -1R
    assert res["losses"] == 1
    assert res["max_drawdown_r"] == pytest.approx(-trade["r"])


def test_signal_invalidated_when_next_open_gaps_through_target():
    prices = _prices()
    prices.loc[221, ["open", "high", "low", "close"]] = [105.0, 106.0, 104.0, 105.0]
    with patch("bot.crypto_backtest.analyze_setup", side_effect=_signal_at(221)):
        res = backtest_symbol("BTC_USD", prices=prices)
    assert res["total_trades"] == 0
    assert res["skipped_invalidated"] == 1


def test_max_hold_timeout_exit():
    prices = _prices()
    with patch("bot.crypto_backtest.analyze_setup", side_effect=_signal_at(221)):
        res = backtest_symbol("BTC_USD", prices=prices, max_hold_bars=3)
    trade = res["trades"][0]
    assert trade["reason"] == "TIMEOUT"
    assert trade["bars_held"] == 3
    assert res["censored_trades"] == 0


def test_open_trade_at_end_marked_to_market_and_included():
    prices = _prices(n=230)
    # Signal at bar 225 (window 226), entry 226, data ends at 229 with
    # max_hold far away and price drifting down: still open at the end.
    prices.loc[226:, "close"] = 99.0
    prices.loc[226:, "low"] = 98.6
    with patch("bot.crypto_backtest.analyze_setup", side_effect=_signal_at(226)):
        res = backtest_symbol("BTC_USD", prices=prices, max_hold_bars=30)
    assert res["open_trade_at_end"] is True
    assert res["total_trades"] == 1  # censored trade is NOT dropped
    assert res["censored_trades"] == 1
    trade = res["trades"][0]
    assert trade["reason"] == "OPEN_AT_END_MTM"
    assert trade["censored"] is True
    assert trade["r"] < 0  # marked at 99 vs ~100.05 entry, minus fees
    assert res["net_r"] == pytest.approx(trade["r"])


def test_too_few_candles_errors_clearly():
    res = backtest_symbol("BTC_USD", prices=_prices(n=100))
    assert "error" in res
    assert "220" in res["error"]


def test_default_min_score_matches_live_autopilot():
    import inspect
    assert inspect.signature(backtest_symbol).parameters["min_confidence"].default == 80
