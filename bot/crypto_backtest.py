"""Honest historical screen for the crypto signal engine.

Methodology (deliberately conservative, disclosed in the output):
- Signal is evaluated on a closed candle; entry fills at the NEXT candle's
  open, adjusted adversely by slippage. Signals whose next open has already
  gapped through the original stop/target are skipped as invalidated.
- Stop/target are shifted to preserve their distances from the signal entry.
- Exits are gap-aware: a bar opening beyond the stop exits at that open
  (worse than the stop), not at the stop. Same-bar stop+target = stop first.
- Fees are charged on entry and exit, expressed in R. Funding/borrow and
  spread beyond the slippage allowance are NOT modelled.
- Trades are force-closed after ``max_hold_bars`` (TIMEOUT) and a trade still
  open at the end of the data is marked to market and INCLUDED in stats.
- Live-only inputs (news, futures positioning, BTC veto at current values)
  are disabled via BACKTEST_MODE because they are unavailable historically.

This is a historical screen, not proof of future performance. Setup score is
a ranking score, not a win probability; score buckets below exist so the
score can eventually be calibrated against outcomes.
"""

import math
import os
import time

import pandas as pd

from bot.market_data import fetch_live_candles
from bot.signal_engine import analyze_setup
from bot.symbols import DISPLAY_NAMES

# Traded watchlist: majors + alts + memecoins actually scanned live.
try:
    CRYPTO_PAIRS = list(DISPLAY_NAMES.keys())
except Exception:  # pragma: no cover - symbols module is local
    CRYPTO_PAIRS = ["BTC_USD", "ETH_USD", "SOL_USD", "XRP_USD", "DOGE_USD", "ADA_USD"]

WARMUP_BARS = 220  # EMA200 warmup before the first signal bar
_SCORE_BUCKETS = ("<65", "65-74", "75-84", "85+")


def _bucket_label(score) -> str:
    try:
        val = float(score)
    except (TypeError, ValueError):
        return "<65"
    if val < 65:
        return "<65"
    if val < 75:
        return "65-74"
    if val < 85:
        return "75-84"
    return "85+"


def _wilson_ci(wins: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a win rate, returned as percentages."""
    if total <= 0:
        return (0.0, 0.0)
    p = wins / total
    denom = 1.0 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    margin = (z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))) / denom
    return (max(0.0, (centre - margin) * 100), min(100.0, (centre + margin) * 100))


def _period_bounds(prices: pd.DataFrame) -> tuple[str | None, str | None]:
    for col in ("time", "timestamp", "datetime", "date"):
        if col in prices.columns and len(prices):
            return str(prices[col].iloc[0]), str(prices[col].iloc[-1])
    if isinstance(prices.index, pd.DatetimeIndex) and len(prices):
        return str(prices.index[0]), str(prices.index[-1])
    return None, None


def backtest_symbol(
    symbol: str,
    min_confidence: int = 80,
    interval: str = "4h",
    prices: pd.DataFrame | None = None,
    fee_bps: float = 5.0,
    slippage_bps: float = 5.0,
    max_hold_bars: int = 30,
) -> dict:
    """Backtest one symbol. ``min_confidence`` is the minimum setup score /100
    (default 80 to match live AutoPilot). Pass ``prices`` to avoid fetching."""
    if prices is None:
        try:
            prices = fetch_live_candles(symbol, interval=interval, outputsize=500)
        except Exception as e:
            return {"symbol": symbol, "error": str(e)}

    if prices is None or len(prices) < WARMUP_BARS + 2:
        got = 0 if prices is None else len(prices)
        return {
            "symbol": symbol,
            "error": (
                f"Not enough candles: need at least {WARMUP_BARS + 2} "
                f"({WARMUP_BARS} EMA200 warmup + signal/entry bars), got {got}"
            ),
        }
    missing = [c for c in ("open", "high", "low", "close") if c not in prices.columns]
    if missing:
        return {"symbol": symbol, "error": f"Missing candle columns: {', '.join(missing)}"}

    prices = prices.reset_index(drop=True).copy()
    fee_rate = max(0.0, float(fee_bps)) / 10_000.0
    slip_rate = max(0.0, float(slippage_bps)) / 10_000.0
    max_hold = max(1, int(max_hold_bars))
    n = len(prices)

    trades: list[dict] = []
    skipped_invalidated = 0
    current: dict | None = None

    def close_trade(exit_price: float, reason: str, exit_bar: int, censored: bool = False) -> None:
        entry = current["entry"]
        risk = current["risk"]
        if current["action"] == "BUY":
            pnl = exit_price - entry
        else:
            pnl = entry - exit_price
        gross_r = pnl / risk
        fees_r = fee_rate * (entry + exit_price) / risk
        r = gross_r - fees_r
        result = "WIN" if r > 1e-9 else ("LOSS" if r < -1e-9 else "BREAKEVEN")
        trades.append({
            "symbol": symbol,
            "action": current["action"],
            "result": result,
            "r": r,
            "gross_r": gross_r,
            "fees_r": fees_r,
            "reason": reason,
            "censored": censored,
            "signal_bar": current["signal_bar"],
            "entry_bar": current["entry_bar"],
            "exit_bar": exit_bar,
            "bars_held": exit_bar - current["entry_bar"] + 1,
            "entry": entry,
            "sl": current["sl"],
            "tp": current["tp"],
            "exit_price": exit_price,
            "confidence": current["confidence"],
            "strategy": current["strategy"],
        })

    old_backtest_mode = os.environ.get("BACKTEST_MODE")
    os.environ["BACKTEST_MODE"] = "1"
    try:
        for i in range(WARMUP_BARS, n):
            bar = prices.iloc[i]
            o, h, lo, c = (float(bar["open"]), float(bar["high"]),
                           float(bar["low"]), float(bar["close"]))

            if current is not None and i >= current["entry_bar"]:
                side = current["action"]
                sl, tp = current["sl"], current["tp"]
                exit_price = None
                reason = None
                if side == "BUY":
                    if o <= sl:
                        exit_price, reason = o * (1 - slip_rate), "SL_GAP"
                    elif o >= tp:
                        exit_price, reason = o * (1 - slip_rate), "TP_GAP"
                    elif lo <= sl:  # stop first if both touched
                        exit_price, reason = sl * (1 - slip_rate), "SL"
                    elif h >= tp:
                        exit_price, reason = tp * (1 - slip_rate), "TP"
                else:
                    if o >= sl:
                        exit_price, reason = o * (1 + slip_rate), "SL_GAP"
                    elif o <= tp:
                        exit_price, reason = o * (1 + slip_rate), "TP_GAP"
                    elif h >= sl:
                        exit_price, reason = sl * (1 + slip_rate), "SL"
                    elif lo <= tp:
                        exit_price, reason = tp * (1 + slip_rate), "TP"
                if exit_price is None and (i - current["entry_bar"] + 1) >= max_hold:
                    exit_price = c * (1 - slip_rate) if side == "BUY" else c * (1 + slip_rate)
                    reason = "TIMEOUT"
                if exit_price is not None:
                    close_trade(exit_price, reason, i)
                    current = None
                continue

            if i >= n - 1:
                break  # no next candle to enter on
            window = prices.iloc[: i + 1].copy()
            report = analyze_setup(symbol, window, min_confidence=min_confidence)
            action = getattr(report, "action", None)
            sig_entry = getattr(report, "entry", None)
            sig_sl = getattr(report, "stop_loss", None)
            sig_tp = getattr(report, "tp1", None) or getattr(report, "take_profit", None)
            if action not in ("BUY", "SELL") or not sig_entry or not sig_sl or not sig_tp:
                continue
            sig_entry, sig_sl, sig_tp = float(sig_entry), float(sig_sl), float(sig_tp)
            if action == "BUY" and not (sig_sl < sig_entry < sig_tp):
                continue
            if action == "SELL" and not (sig_tp < sig_entry < sig_sl):
                continue
            risk = abs(sig_entry - sig_sl)
            reward = abs(sig_tp - sig_entry)
            if risk <= 0:
                continue

            next_open = float(prices.iloc[i + 1]["open"])
            # Next open already through the original target/stop: the setup
            # is gone. Do not chase it with shifted levels.
            if action == "BUY" and (next_open >= sig_tp or next_open <= sig_sl):
                skipped_invalidated += 1
                continue
            if action == "SELL" and (next_open <= sig_tp or next_open >= sig_sl):
                skipped_invalidated += 1
                continue

            if action == "BUY":
                entry = next_open * (1 + slip_rate)
                sl, tp = entry - risk, entry + reward
            else:
                entry = next_open * (1 - slip_rate)
                sl, tp = entry + risk, entry - reward
            current = {
                "action": action,
                "entry": entry,
                "sl": sl,
                "tp": tp,
                "risk": risk,
                "signal_bar": i,
                "entry_bar": i + 1,
                "confidence": getattr(report, "confidence", None),
                "strategy": getattr(report, "reason", ""),
            }

        open_at_end = current is not None
        if current is not None:
            last_close = float(prices.iloc[-1]["close"])
            mtm = (last_close * (1 - slip_rate) if current["action"] == "BUY"
                   else last_close * (1 + slip_rate))
            close_trade(mtm, "OPEN_AT_END_MTM", n - 1, censored=True)
            current = None
    finally:
        if old_backtest_mode is None:
            os.environ.pop("BACKTEST_MODE", None)
        else:
            os.environ["BACKTEST_MODE"] = old_backtest_mode

    total = len(trades)
    wins = sum(1 for t in trades if t["result"] == "WIN")
    losses = sum(1 for t in trades if t["result"] == "LOSS")
    breakevens = total - wins - losses
    net_r = sum(t["r"] for t in trades)
    gross_profit = sum(t["r"] for t in trades if t["r"] > 0)
    gross_loss = -sum(t["r"] for t in trades if t["r"] < 0)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (
        float("inf") if gross_profit > 0 else 0.0
    )
    equity = peak = max_dd = 0.0
    for t in trades:
        equity += t["r"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    buckets = {}
    for label in _SCORE_BUCKETS:
        bt = [t for t in trades if _bucket_label(t["confidence"]) == label]
        bw = sum(1 for t in bt if t["result"] == "WIN")
        buckets[label] = {
            "trades": len(bt),
            "wins": bw,
            "win_rate": (bw / len(bt) * 100) if bt else 0.0,
            "net_r": sum(t["r"] for t in bt),
        }

    # Simple chronological thirds (fixed thresholds; NOT walk-forward
    # optimisation — nothing is re-fit per fold).
    span = max(1, n - WARMUP_BARS)
    folds = []
    for f in range(3):
        lo_bar = WARMUP_BARS + (span * f) // 3
        hi_bar = WARMUP_BARS + (span * (f + 1)) // 3
        ft = [t for t in trades if lo_bar <= t["signal_bar"] < hi_bar or
              (f == 2 and t["signal_bar"] >= lo_bar)]
        fw = sum(1 for t in ft if t["result"] == "WIN")
        folds.append({
            "fold": f + 1,
            "signal_bars": [lo_bar, hi_bar],
            "trades": len(ft),
            "wins": fw,
            "win_rate": (fw / len(ft) * 100) if ft else 0.0,
            "net_r": sum(t["r"] for t in ft),
        })

    period_start, period_end = _period_bounds(prices)
    ci_low, ci_high = _wilson_ci(wins, total)
    return {
        "symbol": DISPLAY_NAMES.get(symbol, symbol),
        "raw_symbol": symbol,
        "candles": n,
        "bars_evaluated": max(0, n - WARMUP_BARS),
        "period_start": period_start,
        "period_end": period_end,
        "min_confidence": min_confidence,
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "win_rate": (wins / total * 100) if total else 0.0,
        "win_rate_ci95_pct": (ci_low, ci_high),
        "net_r": net_r,
        "expectancy_r": (net_r / total) if total else 0.0,
        "profit_factor": profit_factor,
        "max_drawdown_r": max_dd,
        "score_buckets": buckets,
        "folds": folds,
        "skipped_invalidated": skipped_invalidated,
        "open_trade_at_end": open_at_end,
        "censored_trades": sum(1 for t in trades if t["censored"]),
        "costs_included": True,
        "fee_bps": fee_bps,
        "slippage_bps": slippage_bps,
        "max_hold_bars": max_hold,
        "trades": trades,
    }


def run_crypto_profitability_check(
    min_confidence: int = 80,
    symbols: list[str] | None = None,
) -> list[dict]:
    universe = symbols or CRYPTO_PAIRS
    print("=" * 72)
    print("CRYPTO SIGNAL HISTORICAL SCREEN (next-open fills, fees+slippage modelled)")
    print("Historical screen only — past performance does not guarantee future results.")
    print(f"Minimum setup score {min_confidence}/100 (ranking score, not a win probability).")
    print("=" * 72)

    results = []
    for sym in universe:
        res = backtest_symbol(sym, min_confidence=min_confidence)
        results.append(res)
        time.sleep(0.25)

    tot_trades = tot_wins = 0
    tot_r = 0.0
    for r in results:
        if "error" in r:
            print(f"{r['symbol']:<10} | ERROR: {r['error']}")
            continue
        tot_trades += r["total_trades"]
        tot_wins += r["wins"]
        tot_r += r["net_r"]
        ci = r["win_rate_ci95_pct"]
        pf = r["profit_factor"]
        pf_txt = "inf" if pf == float("inf") else f"{pf:.2f}"
        period = ""
        if r["period_start"] or r["period_end"]:
            period = f" | {r['period_start']} -> {r['period_end']}"
        print(
            f"{r['symbol']:<10} | {r['candles']} bars{period} | "
            f"{r['total_trades']} trades ({r['wins']}W/{r['losses']}L/{r['breakevens']}BE) | "
            f"win {r['win_rate']:.1f}% (95% CI {ci[0]:.1f}-{ci[1]:.1f}%) | "
            f"net {r['net_r']:+.2f}R | exp {r['expectancy_r']:+.3f}R | "
            f"PF {pf_txt} | maxDD {r['max_drawdown_r']:.2f}R"
        )
        fold_txt = ", ".join(
            f"F{f['fold']}: {f['trades']} trades {f['net_r']:+.2f}R" for f in r["folds"]
        )
        bucket_txt = ", ".join(
            f"{label}: {b['trades']} trades {b['net_r']:+.2f}R"
            for label, b in r["score_buckets"].items() if b["trades"]
        ) or "no trades"
        print(f"{'':<10} | folds (chronological thirds, fixed thresholds): {fold_txt}")
        print(f"{'':<10} | score buckets: {bucket_txt}")

    overall_wr = (tot_wins / tot_trades * 100) if tot_trades else 0.0
    ci_low, ci_high = _wilson_ci(tot_wins, tot_trades)
    print("=" * 72)
    print(
        f"ALL SYMBOLS SUMMED: {tot_trades} trades | {tot_wins} wins | "
        f"win rate {overall_wr:.1f}% (95% CI {ci_low:.1f}-{ci_high:.1f}%) | net {tot_r:+.2f}R"
    )
    print(
        "Note: symbols are correlated, so the summed line is not a portfolio "
        "result. Data length is whatever was actually fetched per symbol "
        "(see bars/period above) — short samples have wide confidence intervals."
    )
    print(
        "Modelled: next-open entry, adverse slippage, entry+exit fees, "
        "gap-aware exits, max-hold timeout, open trades marked to market and included. "
        "Not modelled: funding/borrow, spread beyond slippage, partial fills, liquidation."
    )
    print("=" * 72)
    return results


if __name__ == "__main__":
    run_crypto_profitability_check()
