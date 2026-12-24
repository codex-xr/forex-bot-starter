from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import io
import json
import os
from pathlib import Path
import textwrap
import time
try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - defensive fallback so bot startup never breaks
    Image = ImageDraw = ImageFilter = ImageFont = ImageOps = None  # type: ignore[assignment]
    PIL_AVAILABLE = False
import requests

REDIS_PNL_CARD_KEY = "pnl_card_settings_v1"
_AWAITING_PHOTO_TTL_SEC = 600.0  # 10 minutes after tapping "Upload Custom Picture"

CARD_THEMES: dict[str, dict[str, tuple[int, int, int]]] = {
    "cyber": {
        "bg_top": (11, 15, 28),
        "bg_bot": (6, 9, 18),
        "panel": (18, 25, 44),
        "accent": (56, 189, 248),
    },
    "gold": {
        "bg_top": (22, 18, 12),
        "bg_bot": (10, 8, 6),
        "panel": (34, 27, 18),
        "accent": (250, 204, 21),
    },
    "matrix": {
        "bg_top": (8, 20, 16),
        "bg_bot": (4, 10, 8),
        "panel": (14, 32, 25),
        "accent": (52, 211, 153),
    },
}

DIM_LEVELS: dict[str, int] = {
    "dark": 192,      # ~75% dark overlay for bright photos
    "balanced": 148,  # ~58% balanced overlay
    "bright": 102,    # ~40% light overlay so custom picture pops strongly
}


@dataclass
class UserPnlCardConfig:
    bg_file_id: str = ""
    show_usd: bool = True
    show_stake: bool = True
    show_handle: bool = True
    custom_handle: str = ""
    theme: str = "cyber"       # "cyber", "gold", "matrix"
    dim_level: str = "balanced"  # "dark", "balanced", "bright"
    awaiting_photo_until: float = 0.0


_CARD_STORE: dict[str, UserPnlCardConfig] = {}
_LAST_CARD_SYNC_TS: float = 0.0
_CARD_CLOUD_FAILED: bool = False
_BG_BYTES_CACHE: dict[str, bytes] = {}


def _norm_uid(user_id: int | str | None) -> str:
    s = str(user_id or "default").strip().strip("<>\"'")
    return s if s else "default"


def _local_card_store_path() -> Path:
    if os.name == "nt":
        base_dir = Path(os.getenv("TEMP", "C:/temp")) / "forex_bot_data"
    else:
        base_dir = Path("/tmp/forex_bot_data")
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir / "pnl_card_settings.json"


def _deserialize_card_map(raw: dict) -> dict[str, UserPnlCardConfig]:
    out: dict[str, UserPnlCardConfig] = {}
    allowed = {f.name for f in fields(UserPnlCardConfig)}
    users = raw.get("users") if isinstance(raw, dict) else None
    if not isinstance(users, dict):
        return out
    for uid, val in users.items():
        if isinstance(val, dict):
            clean = {k: v for k, v in val.items() if k in allowed}
            try:
                out[str(uid)] = UserPnlCardConfig(**clean)
            except Exception:
                out[str(uid)] = UserPnlCardConfig()
    return out


def _serialize_card_map(store: dict[str, UserPnlCardConfig]) -> dict:
    return {"users": {uid: asdict(cfg) for uid, cfg in store.items()}}


def _load_card_store(force: bool = False) -> dict[str, UserPnlCardConfig]:
    global _CARD_STORE, _LAST_CARD_SYNC_TS, _CARD_CLOUD_FAILED
    now = time.time()
    if _CARD_STORE and (os.getenv("PYTEST_CURRENT_TEST") or (not force and (now - _LAST_CARD_SYNC_TS < 3.0))):
        return _CARD_STORE

    loaded: dict[str, UserPnlCardConfig] | None = None
    if not os.getenv("PYTEST_CURRENT_TEST"):
        url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        if url and token:
            try:
                res = requests.get(
                    f"{url}/get/{REDIS_PNL_CARD_KEY}",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=4,
                )
                if res.status_code == 200:
                    _CARD_CLOUD_FAILED = False
                    val = res.json().get("result")
                    if val:
                        parsed = json.loads(val) if isinstance(val, str) else val
                        if isinstance(parsed, dict):
                            loaded = _deserialize_card_map(parsed)
                    else:
                        loaded = {}
                else:
                    _CARD_CLOUD_FAILED = True
            except Exception:
                _CARD_CLOUD_FAILED = True

    if loaded is None:
        path = _local_card_store_path()
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = _deserialize_card_map(json.load(f))
            except Exception:
                loaded = {}

    if loaded is not None:
        _CARD_STORE = loaded
    _LAST_CARD_SYNC_TS = now
    return _CARD_STORE


def _save_card_store(store: dict[str, UserPnlCardConfig]) -> None:
    global _CARD_STORE, _LAST_CARD_SYNC_TS, _CARD_CLOUD_FAILED
    _CARD_STORE = store
    _LAST_CARD_SYNC_TS = time.time()
    if os.getenv("PYTEST_CURRENT_TEST"):
        return

    payload = _serialize_card_map(store)
    try:
        path = _local_card_store_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception:
        pass

    if not _CARD_CLOUD_FAILED:
        url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        if url and token:
            try:
                requests.post(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    json=["SET", REDIS_PNL_CARD_KEY, json.dumps(payload)],
                    timeout=4,
                )
            except Exception:
                pass


def get_pnl_card_config(user_id: int | str | None) -> UserPnlCardConfig:
    store = _load_card_store()
    uid = _norm_uid(user_id)
    if uid not in store:
        store[uid] = UserPnlCardConfig()
    return store[uid]


def update_pnl_card_config(user_id: int | str | None, **updates) -> UserPnlCardConfig:
    store = _load_card_store(force=True)
    uid = _norm_uid(user_id)
    cfg = store.get(uid) or UserPnlCardConfig()
    allowed = {f.name for f in fields(UserPnlCardConfig)}
    for k, v in updates.items():
        if k in allowed:
            setattr(cfg, k, v)
    store[uid] = cfg
    _save_card_store(store)
    return cfg


def mark_awaiting_custom_photo(user_id: int | str | None, enabled: bool = True) -> UserPnlCardConfig:
    until_ts = (time.time() + _AWAITING_PHOTO_TTL_SEC) if enabled else 0.0
    return update_pnl_card_config(user_id, awaiting_photo_until=until_ts)


def is_awaiting_custom_photo(user_id: int | str | None) -> bool:
    cfg = get_pnl_card_config(user_id)
    return bool(cfg.awaiting_photo_until and cfg.awaiting_photo_until > time.time())


def set_custom_card_photo(user_id: int | str | None, file_id: str, raw_bytes: bytes | None = None) -> UserPnlCardConfig:
    clean_fid = str(file_id or "").strip()
    if clean_fid and raw_bytes:
        _BG_BYTES_CACHE[clean_fid] = raw_bytes
    return update_pnl_card_config(user_id, bg_file_id=clean_fid, awaiting_photo_until=0.0)


def clear_custom_card_photo(user_id: int | str | None) -> UserPnlCardConfig:
    return update_pnl_card_config(user_id, bg_file_id="", awaiting_photo_until=0.0)


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _build_card_background(
    width: int,
    height: int,
    cfg: UserPnlCardConfig,
    is_win: bool,
    bg_image_bytes: bytes | None = None,
) -> Image.Image:
    theme_cfg = CARD_THEMES.get(cfg.theme, CARD_THEMES["cyber"])
    glow_rgb = (16, 185, 129) if is_win else (239, 68, 68)

    if bg_image_bytes:
        try:
            user_img = Image.open(io.BytesIO(bg_image_bytes)).convert("RGB")
            base = ImageOps.fit(user_img, (width, height), method=Image.Resampling.LANCZOS).convert("RGBA")
            dim_alpha = DIM_LEVELS.get(cfg.dim_level, DIM_LEVELS["balanced"])
            # Smooth horizontal gradient overlay: stronger readability on left, clearer photo on right
            grad_w = 240
            grad_strip = Image.new("RGBA", (grad_w, 1))
            px = grad_strip.load()
            for x in range(grad_w):
                ratio = x / max(1, grad_w - 1)
                # Left side gets full dim_alpha + 40, right side fades to 55% of dim_alpha
                a = int(min(238, (dim_alpha + 36) * (1.0 - 0.45 * ratio)))
                px[x, 0] = (8, 11, 20, a)
            overlay = grad_strip.resize((width, height), resample=Image.Resampling.BILINEAR)
            base = Image.alpha_composite(base, overlay)
            return base
        except Exception:
            pass

    # Built-in sleek dark VIP gradient background
    top_r, top_g, top_b = theme_cfg["bg_top"]
    bot_r, bot_g, bot_b = theme_cfg["bg_bot"]
    grad_h = 180
    v_strip = Image.new("RGBA", (1, grad_h))
    vpx = v_strip.load()
    for y in range(grad_h):
        t = y / max(1, grad_h - 1)
        r = int(top_r + (bot_r - top_r) * t)
        g = int(top_g + (bot_g - top_g) * t)
        b = int(top_b + (bot_b - top_b) * t)
        vpx[0, y] = (r, g, b, 255)
    base = v_strip.resize((width, height), resample=Image.Resampling.BILINEAR)

    # Ambient glowing radial orb + subtle grid lines
    orb = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(orb)
    odraw.ellipse((680, -110, 1270, 480), fill=(*glow_rgb, 62))
    odraw.ellipse((-140, 340, 360, 820), fill=(*theme_cfg["accent"], 34))
    orb = orb.filter(ImageFilter.GaussianBlur(radius=68))
    base = Image.alpha_composite(base, orb)

    grid = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grid)
    for gx in range(0, width, 60):
        gdraw.line([(gx, 0), (gx, height)], fill=(255, 255, 255, 10), width=1)
    for gy in range(0, height, 60):
        gdraw.line([(0, gy), (width, gy)], fill=(255, 255, 255, 10), width=1)
    base = Image.alpha_composite(base, grid)
    return base


def _resolve_display_handle(cfg: UserPnlCardConfig, fallback_user: dict | None = None) -> str:
    if not cfg.show_handle:
        return ""
    if cfg.custom_handle.strip():
        return cfg.custom_handle.strip()[:28]
    if isinstance(fallback_user, dict):
        uname = str(fallback_user.get("username") or "").strip()
        if uname:
            return f"@{uname}"[:28]
        fname = str(fallback_user.get("first_name") or "").strip()
        if fname:
            return fname[:28]
    return "VIP Trader"


def render_pnl_card_png(
    *,
    market_type: str,       # "crypto" or "poly"
    title: str,             # e.g. "BTC/USD" or "New York vs Cleveland (New York)"
    side_badge: str,        # e.g. "LONG 25x" or "BUY NO"
    is_bull_side: bool,     # True for LONG / BUY YES, False for SHORT / BUY NO
    pnl_pct: float,
    pnl_usd: float,
    entry_label: str,       # e.g. "$94,250.00" or "52.5¢"
    exit_label: str,        # e.g. "$96,800.00" or "73.2¢"
    status_badge: str,      # e.g. "TP1 HIT" / "CASHED OUT" / "$1.00 FULL WIN"
    stake_label: str = "",  # e.g. "$10.00"
    confidence: int | None = None,
    date_label: str = "",
    cfg: UserPnlCardConfig | None = None,
    fallback_user: dict | None = None,
    bg_image_bytes: bytes | None = None,
) -> bytes:
    """Render a crisp 1200x675 shareable Flex PnL PNG card for Crypto or Kalshi Predictions."""
    card_cfg = cfg or UserPnlCardConfig()
    W, H = 1200, 675
    is_win = pnl_usd >= 0
    theme_cfg = CARD_THEMES.get(card_cfg.theme, CARD_THEMES["cyber"])
    accent_rgb = theme_cfg["accent"]
    pnl_rgb = (34, 197, 94) if is_win else (248, 113, 113)
    side_bg = (22, 163, 74, 225) if is_bull_side else (220, 38, 38, 225)

    canvas = _build_card_background(W, H, card_cfg, is_win=is_win, bg_image_bytes=bg_image_bytes)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Outer sleek border frame
    draw.rounded_rectangle((18, 18, W - 18, H - 18), radius=28, outline=(*accent_rgb, 95), width=2)

    f_brand = _load_font(22, bold=True)
    f_badge = _load_font(21, bold=True)
    f_title_big = _load_font(54, bold=True)
    f_title_med = _load_font(38, bold=True)
    f_hero = _load_font(112, bold=True)
    f_sub_usd = _load_font(36, bold=True)
    f_lbl = _load_font(19, bold=False)
    f_val = _load_font(29, bold=True)

    # 1. Top Terminal Header Pill + Exit Status Pill
    brand_text = (
        "EVIL.FUN  ·  PREDICTIONS"
        if market_type == "poly"
        else "EVIL.FUN"
    )
    brand_w = int(draw.textlength(brand_text, font=f_brand)) + 38
    draw.rounded_rectangle((56, 48, 56 + brand_w, 92), radius=14, fill=(15, 23, 42, 205), outline=(*accent_rgb, 140), width=1)
    draw.text((75, 57), brand_text, font=f_brand, fill=(*accent_rgb, 255))

    if status_badge:
        st_w = int(draw.textlength(status_badge, font=f_badge)) + 34
        st_x1 = W - 56 - st_w
        st_outline = (34, 197, 94, 190) if is_win else (248, 113, 113, 190)
        draw.rounded_rectangle((st_x1, 48, W - 56, 92), radius=14, fill=(15, 23, 42, 210), outline=st_outline, width=2)
        draw.text((st_x1 + 17, 58), status_badge, font=f_badge, fill=(*pnl_rgb, 255))

    # 2. Asset / Prediction Title + Side Pill
    clean_title = str(title or "").strip()
    if market_type == "crypto" and len(clean_title) <= 18:
        draw.text((58, 118), clean_title, font=f_title_big, fill=(255, 255, 255, 255))
        title_w = int(draw.textlength(clean_title, font=f_title_big))
        pill_x = 58 + title_w + 22
        pill_y = 128
        side_w = int(draw.textlength(side_badge, font=f_badge)) + 32
        draw.rounded_rectangle((pill_x, pill_y, pill_x + side_w, pill_y + 42), radius=11, fill=side_bg)
        draw.text((pill_x + 16, pill_y + 9), side_badge, font=f_badge, fill=(255, 255, 255, 255))
        hero_y = 212
    else:
        wrapped = textwrap.wrap(clean_title, width=38)[:2]
        if len(wrapped) == 2 and len(clean_title) > 76:
            wrapped[1] = wrapped[1][:35].rstrip() + "..."
        curr_y = 114
        for line in wrapped:
            draw.text((58, curr_y), line, font=f_title_med, fill=(255, 255, 255, 255))
            curr_y += 46
        side_w = int(draw.textlength(side_badge, font=f_badge)) + 32
        draw.rounded_rectangle((58, curr_y + 6, 58 + side_w, curr_y + 46), radius=11, fill=side_bg)
        draw.text((74, curr_y + 14), side_badge, font=f_badge, fill=(255, 255, 255, 255))
        if confidence is not None:
            conf_txt = f"SIGNAL SCORE {confidence}/100"
            cw = int(draw.textlength(conf_txt, font=f_badge)) + 30
            cx1 = 58 + side_w + 14
            draw.rounded_rectangle((cx1, curr_y + 6, cx1 + cw, curr_y + 46), radius=11, fill=(30, 41, 59, 215), outline=(148, 163, 184, 120), width=1)
            draw.text((cx1 + 15, curr_y + 14), conf_txt, font=f_badge, fill=(226, 232, 240, 255))
        hero_y = max(254, curr_y + 56)

    # 3. Hero ROI % + Optional Settable Dollar Profit
    pct_sign = "+" if pnl_pct >= 0 else ""
    hero_str = f"{pct_sign}{pnl_pct:.2f}%" if abs(pnl_pct) < 100 else f"{pct_sign}{pnl_pct:.1f}%"
    # Subtle drop shadow behind hero ROI so custom pictures stay 100% legible
    draw.text((62, hero_y + 4), hero_str, font=f_hero, fill=(0, 0, 0, 175))
    draw.text((58, hero_y), hero_str, font=f_hero, fill=(*pnl_rgb, 255))

    sub_y = hero_y + 126
    sub_parts: list[str] = []
    if card_cfg.show_usd:
        usd_sign = "+" if pnl_usd >= 0 else "-"
        sub_parts.append(f"{usd_sign}${abs(pnl_usd):,.2f} USD")
    if card_cfg.show_stake and stake_label:
        sub_parts.append(f"Stake {stake_label}")

    if sub_parts:
        sub_str = "   ·   ".join(sub_parts)
        draw.text((62, sub_y + 2), sub_str, font=f_sub_usd, fill=(0, 0, 0, 165))
        draw.text((60, sub_y), sub_str, font=f_sub_usd, fill=(241, 245, 249, 245))
    else:
        roe_lbl = "REALIZED PREDICTION ROI" if market_type == "poly" else "REALIZED TRADE ROE"
        draw.text((62, sub_y + 6), roe_lbl, font=f_badge, fill=(148, 163, 184, 230))

    # 4. Bottom Glassmorphic Metrics Bar
    bar_y1, bar_y2 = 508, 622
    draw.rounded_rectangle(
        (52, bar_y1, W - 52, bar_y2),
        radius=20,
        fill=(11, 17, 31, 212),
        outline=(255, 255, 255, 38),
        width=1,
    )

    col1_lbl = "ENTRY ODDS" if market_type == "poly" else "ENTRY PRICE"
    col2_lbl = "EXIT ODDS" if market_type == "poly" else "EXIT PRICE"
    cols: list[tuple[str, str]] = [
        (col1_lbl, entry_label),
        (col2_lbl, exit_label),
    ]
    if confidence is not None:
        cols.append(("SIGNAL SCORE", f"{confidence}/100"))
    elif date_label:
        cols.append(("SETTLED", date_label[:16]))

    handle_str = _resolve_display_handle(card_cfg, fallback_user=fallback_user)
    if handle_str:
        cols.append(("TRADER", handle_str))
    elif date_label and len(cols) < 4:
        cols.append(("TIMESTAMP", date_label[:16]))

    col_span = (W - 140) // max(1, len(cols))
    for idx, (c_lbl, c_val) in enumerate(cols):
        cx = 78 + idx * col_span
        draw.text((cx, bar_y1 + 22), c_lbl, font=f_lbl, fill=(148, 163, 184, 230))
        draw.text((cx, bar_y1 + 52), str(c_val), font=f_val, fill=(255, 255, 255, 255))

    final_img = Image.alpha_composite(canvas, overlay).convert("RGB")
    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
