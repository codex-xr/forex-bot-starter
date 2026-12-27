SYMBOL_ALIASES = {
    "WIF_USD": "WIF/USDT",
    "BONK_USD": "BONK/USDT",
    "FLOKI_USD": "FLOKI/USDT",
    "TRUMP_USD": "TRUMP/USDT",
    "MOG_USD": "MOG/USDT",
    "PENGU_USD": "PENGU/USDT",
    "BOME_USD": "BOME/USDT",
}

# Binance Spot & Futures symbol mapping for high-speed quantitative data
BINANCE_SYMBOLS = {
    # Major Cryptos (/c1)
    "BTC_USD": {"spot": "BTCUSDT", "futures": "BTCUSDT"},
    "ETH_USD": {"spot": "ETHUSDT", "futures": "ETHUSDT"},
    "SOL_USD": {"spot": "SOLUSDT", "futures": "SOLUSDT"},
    "XRP_USD": {"spot": "XRPUSDT", "futures": "XRPUSDT"},
    "DOGE_USD": {"spot": "DOGEUSDT", "futures": "DOGEUSDT"},
    "ADA_USD": {"spot": "ADAUSDT", "futures": "ADAUSDT"},
    # High-Momentum Altcoins (/c2)
    "BNB_USD": {"spot": "BNBUSDT", "futures": "BNBUSDT"},
    "AVAX_USD": {"spot": "AVAXUSDT", "futures": "AVAXUSDT"},
    "LINK_USD": {"spot": "LINKUSDT", "futures": "LINKUSDT"},
    "SUI_USD": {"spot": "SUIUSDT", "futures": "SUIUSDT"},
    "NEAR_USD": {"spot": "NEARUSDT", "futures": "NEARUSDT"},
    "LTC_USD": {"spot": "LTCUSDT", "futures": "LTCUSDT"},
    # Top Memecoins (/m1)
    "WIF_USD": {"spot": "WIFUSDT", "futures": "WIFUSDT"},
    "PEPE_USD": {"spot": "PEPEUSDT", "futures": "1000PEPEUSDT"},
    "SHIB_USD": {"spot": "SHIBUSDT", "futures": "1000SHIBUSDT"},
    "BONK_USD": {"spot": "BONKUSDT", "futures": "1000BONKUSDT"},
    "FLOKI_USD": {"spot": "FLOKIUSDT", "futures": "1000FLOKIUSDT"},
    "BRETT_USD": {"spot": None, "futures": "BRETTUSDT"},
    # Trending & Narrative Memecoins (/m2)
    "TRUMP_USD": {"spot": "TRUMPUSDT", "futures": "TRUMPUSDT"},
    "BOME_USD": {"spot": "BOMEUSDT", "futures": "BOMEUSDT"},
    "PENGU_USD": {"spot": "PENGUUSDT", "futures": "PENGUUSDT"},
    "MOG_USD": {"spot": None, "futures": "1000000MOGUSDT"},
    "PEOPLE_USD": {"spot": "PEOPLEUSDT", "futures": "PEOPLEUSDT"},
    # Upcomers / Hyperliquid additions
    "HYPE_USD": {"spot": "HYPEUSDT", "futures": "HYPEUSDT"},
    "FARTCOIN_USD": {"spot": "FARTCOINUSDT", "futures": "FARTCOINUSDT"},
    "POPCAT_USD": {"spot": "POPCATUSDT", "futures": "POPCATUSDT"},
    "VIRTUAL_USD": {"spot": "VIRTUALUSDT", "futures": "VIRTUALUSDT"},
    "AAVE_USD": {"spot": "AAVEUSDT", "futures": "AAVEUSDT"},
    "UNI_USD": {"spot": "UNIUSDT", "futures": "UNIUSDT"},
    "ENA_USD": {"spot": "ENAUSDT", "futures": "ENAUSDT"},
    "ONDO_USD": {"spot": "ONDOUSDT", "futures": "ONDOUSDT"},
    "TAO_USD": {"spot": "TAOUSDT", "futures": "TAOUSDT"},
    "FET_USD": {"spot": "FETUSDT", "futures": "FETUSDT"},
    "RENDER_USD": {"spot": "RENDERUSDT", "futures": "RENDERUSDT"},
    "ARB_USD": {"spot": "ARBUSDT", "futures": "ARBUSDT"},
    "OP_USD": {"spot": "OPUSDT", "futures": "OPUSDT"},
    "INJ_USD": {"spot": "INJUSDT", "futures": "INJUSDT"},
    "TIA_USD": {"spot": "TIAUSDT", "futures": "TIAUSDT"},
    "SEI_USD": {"spot": "SEIUSDT", "futures": "SEIUSDT"},
    "JUP_USD": {"spot": "JUPUSDT", "futures": "JUPUSDT"},
    "GOAT_USD": {"spot": "GOATUSDT", "futures": "GOATUSDT"},
    "PNUT_USD": {"spot": "PNUTUSDT", "futures": "PNUTUSDT"},
    "MOODENG_USD": {"spot": "MOODENGUSDT", "futures": "MOODENGUSDT"},
    "MELANIA_USD": {"spot": "MELANIAUSDT", "futures": "MELANIAUSDT"},
    "TURBO_USD": {"spot": "TURBOUSDT", "futures": "TURBOUSDT"},
    "SPX_USD": {"spot": "SPXUSDT", "futures": "SPXUSDT"},
}

DEX_POOLS = {
    "ANSEM_USD": ("solana", "FnzKY6x7entQ1eR3D225dQyT7ybfka4PskBMQhb8L3CC"),
}

# Fallback exchanges / liquid DEX pools when Binance Spot/Futures is geo-restricted or unavailable
GATE_SYMBOLS = {
    "BRETT_USD": "BRETT_USDT",
    "MOG_USD": "MOG_USDT",
    "WIF_USD": "WIF_USDT",
    "PEPE_USD": "PEPE_USDT",
    "SHIB_USD": "SHIB_USDT",
    "BONK_USD": "BONK_USDT",
    "FLOKI_USD": "FLOKI_USDT",
    "TRUMP_USD": "TRUMP_USDT",
    "BOME_USD": "BOME_USDT",
    "PENGU_USD": "PENGU_USDT",
    "PEOPLE_USD": "PEOPLE_USDT",
    "BTC_USD": "BTC_USDT",
    "ETH_USD": "ETH_USDT",
    "SOL_USD": "SOL_USDT",
    "XRP_USD": "XRP_USDT",
    "DOGE_USD": "DOGE_USDT",
    "ADA_USD": "ADA_USDT",
    "BNB_USD": "BNB_USDT",
    "AVAX_USD": "AVAX_USDT",
    "LINK_USD": "LINK_USDT",
    "SUI_USD": "SUI_USDT",
    "NEAR_USD": "NEAR_USDT",
    "LTC_USD": "LTC_USDT",
    "HYPE_USD": "HYPE_USDT",
    "FARTCOIN_USD": "FARTCOIN_USDT",
    "POPCAT_USD": "POPCAT_USDT",
    "VIRTUAL_USD": "VIRTUAL_USDT",
    "AAVE_USD": "AAVE_USDT",
    "UNI_USD": "UNI_USDT",
    "ENA_USD": "ENA_USDT",
    "ONDO_USD": "ONDO_USDT",
    "TAO_USD": "TAO_USDT",
    "FET_USD": "FET_USDT",
    "RENDER_USD": "RENDER_USDT",
    "ARB_USD": "ARB_USDT",
    "OP_USD": "OP_USDT",
    "INJ_USD": "INJ_USDT",
    "TIA_USD": "TIA_USDT",
    "SEI_USD": "SEI_USDT",
    "JUP_USD": "JUP_USDT",
    "GOAT_USD": "GOAT_USDT",
    "PNUT_USD": "PNUT_USDT",
    "MOODENG_USD": "MOODENG_USDT",
    "MELANIA_USD": "MELANIA_USDT",
    "TURBO_USD": "TURBO_USDT",
    "SPX_USD": "SPX_USDT",
}

DEX_POOL_FALLBACKS = {
    "BRETT_USD": ("base", "0xba3f945812a83471d709bce9c3ca699a19fb46f7"),
    "MOG_USD": ("eth", "0xc2eab7d33d3cb97692ecb231a5d0e4a649cb539d"),
    "ELON_USD": ("eth", "0x7b73644935b8e68019ac6356c40661e1bc315860"),
}

DISPLAY_NAMES = {
    # Major Cryptos (/c1)
    "BTC_USD": "BTCUSD",
    "ETH_USD": "ETHUSD",
    "SOL_USD": "SOLUSD",
    "XRP_USD": "XRPUSD",
    "DOGE_USD": "DOGEUSD",
    "ADA_USD": "ADAUSD",
    # High-Momentum Altcoins (/c2)
    "BNB_USD": "BNBUSD",
    "AVAX_USD": "AVAXUSD",
    "LINK_USD": "LINKUSD",
    "SUI_USD": "SUIUSD",
    "NEAR_USD": "NEARUSD",
    "LTC_USD": "LTCUSD",
    # Top Memecoins (/m1)
    "WIF_USD": "WIFUSD",
    "PEPE_USD": "PEPEUSD",
    "SHIB_USD": "SHIBUSD",
    "BONK_USD": "BONKUSD",
    "FLOKI_USD": "FLOKIUSD",
    "BRETT_USD": "BRETTUSD",
    "ANSEM_USD": "ANSEM",
    # Trending & Narrative Memecoins (/m2)
    "TRUMP_USD": "TRUMPUSD",
    "BOME_USD": "BOMEUSD",
    "PENGU_USD": "PENGUUSD",
    "MOG_USD": "MOGUSD",
    "PEOPLE_USD": "PEOPLEUSD",
    "ELON_USD": "ELONUSD",
    # Upcomers / Hyperliquid additions
    "HYPE_USD": "HYPEUSD",
    "FARTCOIN_USD": "FARTCOINUSD",
    "POPCAT_USD": "POPCATUSD",
    "VIRTUAL_USD": "VIRTUALUSD",
    "AAVE_USD": "AAVEUSD",
    "UNI_USD": "UNIUSD",
    "ENA_USD": "ENAUSD",
    "ONDO_USD": "ONDOUSD",
    "TAO_USD": "TAOUSD",
    "FET_USD": "FETUSD",
    "RENDER_USD": "RENDERUSD",
    "ARB_USD": "ARBUSD",
    "OP_USD": "OPUSD",
    "INJ_USD": "INJUSD",
    "TIA_USD": "TIAUSD",
    "SEI_USD": "SEIUSD",
    "JUP_USD": "JUPUSD",
    "GOAT_USD": "GOATUSD",
    "PNUT_USD": "PNUTUSD",
    "MOODENG_USD": "MOODENGUSD",
    "MELANIA_USD": "MELANIAUSD",
    "TURBO_USD": "TURBOUSD",
    "SPX_USD": "SPXUSD",
}

PIP_VALUES = {
    # Cryptos
    "BTC_USD": 1.0,
    "ETH_USD": 1.0,
    "SOL_USD": 0.01,
    "XRP_USD": 0.0001,
    "DOGE_USD": 0.0001,
    "ADA_USD": 0.0001,
    "BNB_USD": 0.01,
    "AVAX_USD": 0.01,
    "LINK_USD": 0.01,
    "SUI_USD": 0.001,
    "NEAR_USD": 0.001,
    "LTC_USD": 0.01,
    # Memes
    "WIF_USD": 0.0001,
    "PEPE_USD": 0.00000001,
    "SHIB_USD": 0.00000001,
    "BONK_USD": 0.00000001,
    "FLOKI_USD": 0.0000001,
    "BRETT_USD": 0.0001,
    "ANSEM_USD": 0.0001,
    "TRUMP_USD": 0.01,
    "BOME_USD": 0.00001,
    "PENGU_USD": 0.00001,
    "MOG_USD": 0.000000001,
    "PEOPLE_USD": 0.0001,
    "ELON_USD": 0.000000001,
    "HYPE_USD": 0.01,
    "FARTCOIN_USD": 0.0001,
    "POPCAT_USD": 0.0001,
    "VIRTUAL_USD": 0.0001,
    "AAVE_USD": 0.01,
    "UNI_USD": 0.001,
    "ENA_USD": 0.0001,
    "ONDO_USD": 0.0001,
    "TAO_USD": 0.01,
    "FET_USD": 0.0001,
    "RENDER_USD": 0.001,
    "ARB_USD": 0.0001,
    "OP_USD": 0.0001,
    "INJ_USD": 0.001,
    "TIA_USD": 0.0001,
    "SEI_USD": 0.0001,
    "JUP_USD": 0.0001,
    "GOAT_USD": 0.0001,
    "PNUT_USD": 0.0001,
    "MOODENG_USD": 0.0001,
    "MELANIA_USD": 0.0001,
    "TURBO_USD": 1e-05,
    "SPX_USD": 0.0001,
}


def normalize_symbol(symbol: str) -> str:
    """
    Normalizes any user or UI symbol variant (e.g. 'FLOKIUSD', '$BTCUSDT', 'BTC/USDT', 'BTC/USD')
    to the canonical system symbol (e.g. 'FLOKI_USD', 'BTC_USD').
    """
    if not symbol:
        return ""
    clean = symbol.strip().lstrip("$").upper().replace("/", "_").replace("-", "_").replace(" ", "_")
    if clean.endswith("_USDT"):
        clean = clean[:-1]
    elif clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4] + "_USD"

    # 1. Exact match in DISPLAY_NAMES keys
    if clean in DISPLAY_NAMES:
        return clean

    # 2. Match against DISPLAY_NAMES values (e.g. 'FLOKIUSD' -> 'FLOKI_USD')
    for canonical, display in DISPLAY_NAMES.items():
        if clean == display.upper() or clean.replace("_", "") == display.upper().replace("_", ""):
            return canonical

    # 3. Match against base symbol (e.g. 'FLOKI' -> 'FLOKI_USD', 'BTC' -> 'BTC_USD')
    for canonical in DISPLAY_NAMES:
        base = canonical.split("_")[0]
        if clean == base or clean.replace("_", "") == base:
            return canonical

    # 4. Fallback if ends without _USD
    if not clean.endswith("_USD") and not clean.endswith("_USDT"):
        trial = f"{clean}_USD"
        if trial in DISPLAY_NAMES:
            return trial

    return clean


