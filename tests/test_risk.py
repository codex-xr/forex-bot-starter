import pytest
from bot.risk import RiskManager, liquidation_price, max_leverage_for_sl, position_size_by_risk

def test_position_size_uses_account_risk():
    risk = RiskManager(account_balance=10_000, risk_per_trade=0.01)
    assert risk.position_size(stop_loss_pips=25) == 40_000

def test_rejects_too_much_risk():
    with pytest.raises(ValueError):
        RiskManager(account_balance=10_000, risk_per_trade=0.25)


def test_position_size_never_floors_up_to_one_unit():
    # Risk budget $1, one unit risks $100 -> 0 units, not a forced 1.
    risk = RiskManager(account_balance=100, risk_per_trade=0.01)
    assert risk.position_size(stop_loss_pips=10_000, pip_value_per_unit=0.01) == 0

def test_position_size_by_risk():
    out = position_size_by_risk(balance=10_000, risk_pct=0.01, entry=100.0, sl=95.0)
    assert out["risk_amount"] == 100.0
    assert out["notional_usd"] == 2000.0
    assert out["units"] == 20.0
    assert position_size_by_risk(10_000, 0.01, 100.0, 100.0)["units"] == 0.0

def test_max_leverage_for_sl():
    assert max_leverage_for_sl(100.0, 96.0) == 12   # floor(0.5/0.04)
    assert max_leverage_for_sl(100.0, 50.0) == 1
    assert max_leverage_for_sl(100.0, 99.9) == 125  # hard cap
    assert max_leverage_for_sl(100.0, 100.0) == 1

def test_liquidation_price():
    assert liquidation_price(100.0, 5.0, "BUY") == 80.5
    assert liquidation_price(100.0, 5.0, "SELL") == 119.5
    assert liquidation_price(100.0, 0.5, "BUY") == 0.0
