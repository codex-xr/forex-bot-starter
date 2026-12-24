"""Pure risk helpers shared by the paper engines.

These functions do no I/O.  They exist so position sizing / leverage caps are
computed the same way everywhere instead of being re-derived (and silently
floored up) at each call site.
"""
from dataclasses import dataclass
import math


def _positive_finite(value: float) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def sl_distance_pct(entry: float, sl: float) -> float:
    """Stop-loss distance as a fraction of entry (0.04 == 4%). 0.0 if invalid."""
    if not _positive_finite(entry) or not _positive_finite(sl):
        return 0.0
    return abs(entry - sl) / entry


def max_leverage_for_sl(
    entry: float,
    sl: float,
    max_margin_loss_pct: float = 0.5,
    hard_cap: float = 125.0,
) -> int:
    """Largest whole leverage whose stop-loss loss stays within a margin budget.

    ``max_margin_loss_pct`` is a fraction of margin (0.5 == lose at most half
    the margin if the stop is hit, before fees/gaps).  Result is clamped to
    [1, hard_cap].  An invalid/zero stop distance returns 1.
    """
    dist = sl_distance_pct(entry, sl)
    if dist <= 0 or not _positive_finite(max_margin_loss_pct):
        return 1
    cap = math.floor(max_margin_loss_pct / dist)
    return int(max(1, min(int(hard_cap), cap)))


def liquidation_price(
    entry: float,
    leverage: float,
    action: str,
    maintenance_margin_pct: float = 0.005,
) -> float:
    """Approximate isolated-margin liquidation price.

    long:  entry * (1 - 1/lev + maintenance)
    short: entry * (1 + 1/lev - maintenance)
    Returns 0.0 for invalid input.
    """
    if not _positive_finite(entry) or not _positive_finite(leverage) or leverage < 1:
        return 0.0
    side = str(action or "").upper().strip()
    if side in ("BUY", "LONG"):
        px = entry * (1.0 - 1.0 / leverage + maintenance_margin_pct)
    elif side in ("SELL", "SHORT"):
        px = entry * (1.0 + 1.0 / leverage - maintenance_margin_pct)
    else:
        return 0.0
    return max(0.0, px)


def position_size_by_risk(
    balance: float,
    risk_pct: float,
    entry: float,
    sl: float,
) -> dict:
    """Size a position from a risk budget instead of a fixed notional.

    ``risk_pct`` is a fraction of balance willing to lose at the stop
    (0.01 == 1%).  Returns ``risk_amount`` (USD at the stop, before fees),
    ``sl_dist_pct``, ``notional_usd`` and ``units``.  Invalid input yields
    all zeros -- never a floored-up minimum size.
    """
    zero = {"risk_amount": 0.0, "sl_dist_pct": 0.0, "notional_usd": 0.0, "units": 0.0}
    dist = sl_distance_pct(entry, sl)
    if not _positive_finite(balance) or not _positive_finite(risk_pct) or dist <= 0:
        return zero
    risk_amount = balance * risk_pct
    notional = risk_amount / dist
    return {
        "risk_amount": risk_amount,
        "sl_dist_pct": dist,
        "notional_usd": notional,
        "units": notional / entry,
    }


@dataclass(frozen=True)
class RiskManager:
    account_balance: float
    risk_per_trade: float = 0.01
    max_open_trades: int = 1

    def __post_init__(self):
        if not math.isfinite(self.account_balance) or self.account_balance <= 0:
            raise ValueError("account_balance must be positive")
        if not math.isfinite(self.risk_per_trade) or not 0 < self.risk_per_trade <= 0.05:
            raise ValueError("risk_per_trade must be between 0 and 0.05")
        if self.max_open_trades < 1:
            raise ValueError("max_open_trades must be at least 1")

    def position_size(self, stop_loss_pips: float, pip_value_per_unit: float = 0.0001) -> int:
        if not math.isfinite(stop_loss_pips) or stop_loss_pips <= 0:
            raise ValueError("stop_loss_pips must be positive")
        if not math.isfinite(pip_value_per_unit) or pip_value_per_unit <= 0:
            raise ValueError("pip_value_per_unit must be positive")
        risk_amount = self.account_balance * self.risk_per_trade
        # Floor only: never floor UP to 1 unit, which would risk more than
        # the budget on a small account.  0 means "cannot size safely".
        return int(risk_amount / (stop_loss_pips * pip_value_per_unit))

    def can_open_trade(self, open_trades: int) -> bool:
        return open_trades < self.max_open_trades
