import argparse
import inspect
import math
from dataclasses import dataclass
import html
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.market_data import fetch_live_candles
from bot.signal_engine import analyze_setup
from bot.telegram import send_telegram_message


@dataclass(frozen=True)
class MarketSession:
    name: str
    focus: str


SESSIONS = {
    "c1": MarketSession("Major Cryptos (/c1)", "BTC, ETH, SOL, XRP, DOGE, ADA"),
    "c2": MarketSession("High-Momentum Altcoins (/c2)", "21 alts: BNB, AVAX, LINK, SUI, HYPE, AAVE + more"),
    "m1": MarketSession("Top Memecoins (/m1)", "WIF, PEPE, SHIB, BONK, FLOKI, BRETT"),
    "m2": MarketSession("Trending & Narrative Memes (/m2)", "TRUMP, BOME, PENGU, PEOPLE"),
    "m3": MarketSession("New Wave Memes (/m3)", "FARTCOIN, POPCAT, GOAT, PNUT"),
    "m4": MarketSession("Degen Memes (/m4)", "MOODENG, MELANIA, TURBO, SPX"),
}

SESSION_WATCHLISTS = {
    "c1": [
        "BTC_USD",
        "ETH_USD",
        "SOL_USD",
        "XRP_USD",
        "DOGE_USD",
        "ADA_USD",
    ],
    "c2": [
        "BNB_USD",
        "AVAX_USD",
        "LINK_USD",
        "SUI_USD",
        "NEAR_USD",
        "LTC_USD",
        "HYPE_USD",
        "VIRTUAL_USD",
        "AAVE_USD",
        "UNI_USD",
        "ENA_USD",
        "ONDO_USD",
        "TAO_USD",
        "FET_USD",
        "RENDER_USD",
        "ARB_USD",
        "OP_USD",
        "INJ_USD",
        "TIA_USD",
        "SEI_USD",
        "JUP_USD",
    ],
    "m1": [
        "WIF_USD",
        "PEPE_USD",
        "SHIB_USD",
        "BONK_USD",
        "FLOKI_USD",
        "BRETT_USD",
    ],
    "m2": [
        "TRUMP_USD",
        "BOME_USD",
        "PENGU_USD",
        "PEOPLE_USD",
    ],
    "m3": [
        "FARTCOIN_USD",
        "POPCAT_USD",
        "GOAT_USD",
        "PNUT_USD",
    ],
    "m4": [
        "MOODENG_USD",
        "MELANIA_USD",
        "TURBO_USD",
        "SPX_USD",
    ],
}

ALL_WATCHLIST = list(dict.fromkeys(
    sym for watchlist in SESSION_WATCHLISTS.values() for sym in watchlist
))


def _last_close(prices) -> float | None:
    """Forming-bar close = current-ish live price, for freshness checks."""
    try:
        val = float(prices.iloc[-1]["close"])
        return val if math.isfinite(val) and val > 0 else None
    except Exception:
        return None


def analyze_setup_fresh(symbol, prices, min_confidence, session_key=None):
    """analyze_setup with live_price/require_fresh when the build supports it."""
    kwargs = {"min_confidence": min_confidence, "session_key": session_key}
    try:
        params = inspect.signature(analyze_setup).parameters
        supports = "live_price" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if "session_key" not in params and not any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs.pop("session_key")
    except (TypeError, ValueError):
        supports = True
    if supports:
        kwargs["live_price"] = _last_close(prices)
        kwargs["require_fresh"] = True
    return analyze_setup(symbol, prices, **kwargs)


def scan_symbol_report(symbol: str, min_confidence: int, session_key: str | None = None) -> tuple[str, object | None]:
    try:
        prices = fetch_live_candles(symbol, interval="4h", outputsize=300)
    except Exception as exc:
        return f"{html.escape(str(symbol))}: Data unavailable ({html.escape(str(exc))})", None

    report = analyze_setup_fresh(
        symbol,
        prices,
        min_confidence=min_confidence,
        session_key=session_key,
    )
    return report.to_message(), report


import concurrent.futures


def build_session_scan(session_key: str, min_confidence: int) -> tuple[str, list]:
    session = SESSIONS[session_key]
    watchlist = SESSION_WATCHLISTS.get(session_key, ALL_WATCHLIST)

    lines = [
        f"📊 <b>{session.name}</b>",
        f"<i>Focus: {session.focus}</i>",
        "",
        "<b>Market Scan:</b>",
        "<i>Setup score is a ranking score out of 100, not a win probability. "
        "Prices are checked fresh at scan time.</i>",
        "",
    ]

    # Fetch and analyze symbols concurrently in parallel (sub-second response)
    sym_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(watchlist)))) as executor:
        future_to_sym = {
            executor.submit(scan_symbol_report, sym, min_confidence, session_key): sym
            for sym in watchlist
        }
        for future in concurrent.futures.as_completed(future_to_sym):
            sym = future_to_sym[future]
            try:
                sym_results[sym] = future.result()
            except Exception as e:
                sym_results[sym] = (f"{html.escape(str(sym))}: Data unavailable ({html.escape(str(e))})", None)

    setups = []
    for symbol in watchlist:
        msg, report = sym_results.get(symbol, (f"{html.escape(str(symbol))}: Data unavailable", None))
        lines.append(msg)
        lines.append("")
        if report and getattr(report, "action", "") in ("BUY", "SELL"):
            setups.append(report)

    return "\n".join(lines).strip(), setups


def build_session_message(session_key: str, min_confidence: int) -> str:
    msg, _ = build_session_scan(session_key, min_confidence)
    return msg


def run_session(session_key: str, min_confidence: int) -> None:
    message = build_session_message(session_key, min_confidence)
    print(message)
    send_telegram_message(message)


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram crypto & memecoin session scanner")
    parser.add_argument(
        "--session",
        choices=SESSIONS.keys(),
        required=True,
    )
    parser.add_argument("--min-confidence", type=int, default=70, help="Minimum setup score /100 (not a win probability)")
    args = parser.parse_args()

    run_session(args.session, args.min_confidence)


if __name__ == "__main__":
    main()