"""Render an X.com-style dark-mode poster card PNG for Pundit debates, configured via `poster.yaml`."""

import io
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont
import yaml

POSTER_CONFIG_PATH = Path(__file__).resolve().parent / "poster.yaml"
FONTS_DIR = Path(__file__).resolve().parent.parent.parent / "assets" / "fonts"
FONT_BOLD = FONTS_DIR / "Roboto-Bold.ttf"
FONT_REG = FONTS_DIR / "Roboto-Regular.ttf"

_CONTROVERSY_KEYWORDS = (
    "pathetic",
    "rubbish",
    "fraud",
    "disgrace",
    "shocking",
    "unacceptable",
    "embarrassing",
    "hiding",
    "servant",
    "clown",
    "walks home",
    "do me a favour",
    "do me a favor",
    "zero goals",
    "zero clean sheets",
    "bottled",
    "coward",
    "soft",
    "sunderland",
    "ipswich",
    "valencia",
    "monaco",
)


def _hex_to_rgba(value: str, alpha: int = 255) -> Tuple[int, int, int, int]:
    cleaned = str(value or "#000000").strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return (0, 0, 0, alpha)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16), alpha)


def load_poster_config() -> Dict[str, Any]:
    if not POSTER_CONFIG_PATH.exists():
        return {}
    with POSTER_CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _load_font(path: Path, size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype(str(path), size=size)
    except Exception:
        return ImageFont.load_default()


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> List[str]:
    words = text.split()
    lines: List[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        if draw.textlength(test, font=font) <= max_width or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def pick_most_controversial_quote(turns: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
    """
    Heuristic fallback when the LLM didn't explicitly nominate `controversial_quote`.
    Scores each non-host turn for quotability, punchy punctuation (`?`, `!`), and roast/heat words.
    Returns `(speaker, quote_text)`.
    """
    best_score = -1.0
    best_pair = ("", "")

    for t in turns:
        spk = str(t.get("speaker") or "").strip()
        txt = str(t.get("text") or "").strip()
        if not txt or len(txt) < 25:
            continue

        low = txt.lower()
        score = 0.0
        # Prefer pundits over host intros/outros
        if spk.lower() != "kate":
            score += 4.0

        # Roast / spicy keyword density
        for kw in _CONTROVERSY_KEYWORDS:
            if kw in low:
                score += 3.0

        # Confrontational punctuation
        score += min(3.0, txt.count("!") * 1.2)
        score += min(2.0, txt.count("?") * 1.0)

        # Ideal viral quote length (55–165 chars)
        if 55 <= len(txt) <= 165:
            score += 3.0
        elif len(txt) > 210:
            score -= 2.0

        # Mild boost for numeric receipts
        if re.search(r"\b(zero|seven|eight|six|four|five|three|two|hundred|\d+)\b", low):
            score += 1.0

        if score > best_score:
            best_score = score
            best_pair = (spk, txt)

    return best_pair


def _draw_espn_parody_avatar(
    img: Image.Image,
    x: int,
    y: int,
    size: int,
    bg_color: Tuple[int, int, int, int],
    border_color: Tuple[int, int, int, int],
) -> None:
    """
    Draw a sharp ESPN FC-style parody avatar:
    bold green rounded-square badge (Twitter brand style) with bold italic `BSDK` + `FC` wordmark and a horizontal cut stripe.
    """
    radius = max(10, int(size * 0.22))
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rounded_rectangle([x, y, x + size, y + size], radius=radius, fill=bg_color, outline=border_color, width=2)

    # Render wordmark on a transparent oversampled canvas so italic shear stays crisp
    ss = 3
    cw, ch = size * ss, size * ss
    word_canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    wd = ImageDraw.Draw(word_canvas, "RGBA")

    f_top = _load_font(FONT_BOLD, int(size * 0.33 * ss))
    f_bot = _load_font(FONT_BOLD, int(size * 0.30 * ss))

    top_txt = "BSDK"
    bot_txt = "FC"

    stroke_w = max(2, int(size * 0.015 * ss))

    tb = wd.textbbox((0, 0), top_txt, font=f_top)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    tx = (cw - tw) / 2
    ty = ch * 0.30 - th / 2 - tb[1] + ch * 0.03
    wd.text((tx, ty), top_txt, font=f_top, fill=(255, 255, 255, 255), stroke_width=stroke_w, stroke_fill=(255, 255, 255, 255))

    bb = wd.textbbox((0, 0), bot_txt, font=f_bot)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    bx = (cw - bw) / 2
    by = ch * 0.68 - bh / 2 - bb[1] - ch * 0.02
    wd.text((bx, by), bot_txt, font=f_bot, fill=(255, 255, 255, 255), stroke_width=stroke_w, stroke_fill=(255, 255, 255, 255))

    # Iconic ESPN-style horizontal cut slash across the top wordmark
    slash_y = int(ch * 0.27)
    slash_h = max(3, int(size * 0.042 * ss))
    wd.rectangle([0, slash_y, cw, slash_y + slash_h], fill=(0, 0, 0, 0))

    # Apply subtle forward italic shear (~11 deg)
    shear = 0.18
    x_shift = -shear * (ch / 2)
    sheared = word_canvas.transform(
        (cw, ch),
        Image.Transform.AFFINE,
        (1, shear, x_shift, 0, 1, 0),
        resample=Image.Resampling.BICUBIC,
    )
    badge_text = sheared.resize((size, size), resample=Image.Resampling.LANCZOS)

    # Mask strictly inside the rounded square so skewed edges never spill out
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([2, 2, size - 3, size - 3], radius=max(8, radius - 2), fill=255)
    img.paste(badge_text, (x, y), mask=Image.composite(badge_text.split()[3], Image.new("L", (size, size), 0), mask))


def _draw_verified_badge(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, color: Tuple[int, int, int, int]) -> None:
    """Draw a clean vector X-style verified checkmark circle."""
    draw.ellipse([x, y, x + size, y + size], fill=color)
    cx, cy = x + size * 0.5, y + size * 0.5
    p1 = (cx - size * 0.22, cy + size * 0.02)
    p2 = (cx - size * 0.04, cy + size * 0.20)
    p3 = (cx + size * 0.24, cy - size * 0.16)
    draw.line([p1, p2, p3], fill=(255, 255, 255, 255), width=max(3, size // 8), joint="curve")


def _draw_audio_wave_icon(draw: ImageDraw.ImageDraw, x: int, cy: int, color: Tuple[int, int, int, int]) -> None:
    """Draw a crisp 5-bar waveform icon (no emoji font dependency)."""
    heights = (10, 22, 16, 26, 12)
    bar_w = 4
    gap = 4
    for i, h in enumerate(heights):
        bx = x + i * (bar_w + gap)
        by0 = cy - h // 2
        by1 = cy + h // 2
        draw.rounded_rectangle([bx, by0, bx + bar_w, by1], radius=2, fill=color)


def _draw_down_arrow(draw: ImageDraw.ImageDraw, cx: int, cy: int, color: Tuple[int, int, int, int]) -> None:
    """Draw a crisp downward chevron arrow."""
    draw.line([(cx - 8, cy - 4), (cx, cy + 5), (cx + 8, cy - 4)], fill=color, width=3, joint="curve")


def render_pundits_poster(
    *,
    headline: str,
    subtitle: str,
    quote_speaker: str = "",
    quote_text: str = "",
    cta_text: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> bytes:
    """Render a clean X.com Lights-Out Dark tweet-style PNG poster card from `poster.yaml`."""
    cfg = config if config is not None else load_poster_config()
    brand = cfg.get("brand") or {}
    layout = cfg.get("layout") or {}
    theme = cfg.get("theme") or {}
    cta_cfg = cfg.get("cta") or {}

    width = int(layout.get("width", 1200))
    margin = int(layout.get("outer_margin", 28))
    pad_x = int(layout.get("padding_x", 56))
    pad_top = int(layout.get("padding_top", 48))
    pad_bot = int(layout.get("padding_bottom", 44))
    avatar_size = int(layout.get("avatar_size", 84))

    bg_outer = _hex_to_rgba(theme.get("bg_outer", "#0C0F14"))
    bg_card = _hex_to_rgba(theme.get("bg_card", "#000000"))
    border_card = _hex_to_rgba(theme.get("border_card", "#2F3336"))
    quote_bg = _hex_to_rgba(theme.get("quote_bg", "#10141A"))
    quote_border = _hex_to_rgba(theme.get("quote_border", "#2F3336"))
    quote_bar = _hex_to_rgba(theme.get("quote_bar", "#EF4444"))
    text_primary = _hex_to_rgba(theme.get("text_primary", "#E7E9EA"))
    text_secondary = _hex_to_rgba(theme.get("text_secondary", "#A3ACB5"))
    text_muted = _hex_to_rgba(theme.get("text_muted", "#71767B"))
    accent_blue = _hex_to_rgba(theme.get("accent_blue", "#1D9BF0"))
    avatar_bg = _hex_to_rgba(theme.get("avatar_bg", "#DC2626"))
    cta_bg = _hex_to_rgba(theme.get("cta_bg", "#161B22"))
    cta_border = _hex_to_rgba(theme.get("cta_border", "#1D9BF0"))
    cta_text_col = _hex_to_rgba(theme.get("cta_text", "#E7E9EA"))

    show_name = str(brand.get("name", "BSDK FC"))
    show_handle = str(brand.get("handle", "@BSDKFC"))
    avatar_initials = str(brand.get("avatar_initials", "BF"))[:2].upper()
    verified = bool(brand.get("verified", True))
    final_cta = str(cta_text if cta_text is not None else cta_cfg.get("text", "Check out the full debate below")).strip()

    f_name = _load_font(FONT_BOLD, 34)
    f_handle = _load_font(FONT_REG, 26)
    f_avatar = _load_font(FONT_BOLD, 32)
    f_quote_spk = _load_font(FONT_BOLD, 24)
    f_quote = _load_font(FONT_REG, 32)
    f_title = _load_font(FONT_BOLD, 56)
    f_sub = _load_font(FONT_REG, 29)
    f_cta = _load_font(FONT_BOLD, 25)

    inner_w = width - 2 * margin - 2 * pad_x

    # Measure layout dynamically so height fits tightly like a crisp tweet screenshot
    dummy = Image.new("RGBA", (width, 100), bg_outer)
    mdraw = ImageDraw.Draw(dummy)

    q_lines = _wrap_text(mdraw, f"“{quote_text}”", f_quote, inner_w - 72) if quote_text else []
    q_line_h = 44
    q_box_h = (36 + (34 if quote_speaker else 0) + len(q_lines) * q_line_h + 26) if q_lines else 0

    h_lines = _wrap_text(mdraw, headline, f_title, inner_w)
    h_line_h = 68

    s_lines = _wrap_text(mdraw, subtitle, f_sub, inner_w) if subtitle else []
    s_line_h = 40

    cta_h = 68 if final_cta else 0

    content_h = (
        pad_top
        + avatar_size
        + 36
        + len(h_lines) * h_line_h
        + (16 + len(s_lines) * s_line_h if s_lines else 0)
        + (34 + q_box_h if q_box_h else 0)
        + (38 + cta_h if cta_h else 0)
        + pad_bot
    )
    height = content_h + 2 * margin

    img = Image.new("RGBA", (width, height), bg_outer)
    draw = ImageDraw.Draw(img, "RGBA")

    # Main X.com card
    card_rect = [margin, margin, width - margin, height - margin]
    draw.rounded_rectangle(card_rect, radius=28, fill=bg_card, outline=border_card, width=2)

    x0 = margin + pad_x
    y = margin + pad_top

    # Header: ESPN FC parody avatar + show name + verified badge + handle
    _draw_espn_parody_avatar(img, x0, y, avatar_size, avatar_bg, border_card)
    draw = ImageDraw.Draw(img, "RGBA")

    tx = x0 + avatar_size + 22
    draw.text((tx, y + 6), show_name, font=f_name, fill=text_primary)
    name_w = int(draw.textlength(show_name, font=f_name))
    if verified:
        _draw_verified_badge(draw, tx + name_w + 10, y + 12, 28, accent_blue)
    draw.text((tx, y + 48), show_handle, font=f_handle, fill=text_muted)

    y += avatar_size

    # 1. Main heading (first!)
    y += 36
    for hl in h_lines:
        draw.text((x0, y), hl, font=f_title, fill=text_primary)
        y += h_line_h

    # 2. Sub heading
    if s_lines:
        y += 16
        for sl in s_lines:
            draw.text((x0, y), sl, font=f_sub, fill=text_secondary)
            y += s_line_h

    # 3. Most Controversial Quote block (below title & subtitle!)
    if q_lines:
        y += 34
        q_rect = [x0, y, x0 + inner_w, y + q_box_h]
        draw.rounded_rectangle(q_rect, radius=20, fill=quote_bg, outline=quote_border, width=2)
        draw.rounded_rectangle([x0 + 18, y + 20, x0 + 24, y + q_box_h - 20], radius=3, fill=quote_bar)

        qy = y + 26
        qx = x0 + 44
        if quote_speaker:
            draw.text((qx, qy), quote_speaker.upper(), font=f_quote_spk, fill=quote_bar)
            qy += 34
        for ql in q_lines:
            draw.text((qx, qy), ql, font=f_quote, fill=text_primary)
            qy += q_line_h
        y += q_box_h

    # 4. Centered catchy CTA bar pointing directly to the audio reply below
    if final_cta:
        y += 38
        cta_rect = [x0, y, x0 + inner_w, y + cta_h]
        draw.rounded_rectangle(cta_rect, radius=18, fill=cta_bg, outline=cta_border, width=2)

        icon_w = 36
        arrow_w = 24
        text_w = draw.textlength(final_cta, font=f_cta)
        total_w = icon_w + 18 + text_w + 18 + arrow_w
        cx_start = x0 + (inner_w - total_w) / 2
        cy = y + cta_h // 2

        _draw_audio_wave_icon(draw, int(cx_start), cy, accent_blue)
        tb = draw.textbbox((0, 0), final_cta, font=f_cta)
        th = tb[3] - tb[1]
        draw.text((cx_start + icon_w + 18, cy - th / 2 - tb[1]), final_cta, font=f_cta, fill=cta_text_col)
        _draw_down_arrow(draw, int(cx_start + icon_w + 18 + text_w + 18 + 10), cy, accent_blue)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
