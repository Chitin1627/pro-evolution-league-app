"""Render X.com-style dark-mode tweet cards as high-DPI PNG bytes using Pillow (Linux & Windows safe)."""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
import os
from pathlib import Path
import random
import re
from typing import List, Optional, Sequence, Tuple
import unicodedata

import httpx
from PIL import Image, ImageDraw, ImageFont

from commentary_bot.config import IST

# X.com Lights-Out Dark Theme Palette
BG_OUTER = (12, 15, 20, 255)
BG_CARD = (0, 0, 0, 255)
BORDER_CARD = (47, 51, 54, 255)
TEXT_PRIMARY = (231, 233, 234, 255)
TEXT_MUTED = (113, 118, 123, 255)
ACCENT_BLUE = (29, 155, 240, 255)
ACCENT_PINK = (249, 24, 128, 255)
AVATAR_BG = (224, 36, 94, 255)
AVATAR_RING = (47, 51, 54, 255)

CARD_WIDTH = 1200
OUTER_MARGIN = 28
PADDING_X = 48
PADDING_TOP = 44
PADDING_BOTTOM = 38
AVATAR_SIZE = 88
EMOJI_TARGET_HEIGHT = 34

_FONTS_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
_TWEMOJI_BASE_URL = "https://cdn.jsdelivr.net/gh/twitter/twemoji@14.0.2/assets/72x72"
_EMOJI_SPRITE_CACHE: "OrderedDict[Tuple[str, int], Optional[Image.Image]]" = OrderedDict()
_EMOJI_CACHE_MAX = 256

_HEADER_RE = re.compile(
    r"^(?P<name>.+?)\s*\((?P<handle>@[\w_]+)\)\s*[·•]\s*(?P<time>\S+)\s*$"
)
_FOOTER_RE = re.compile(
    r"💬\s*(?P<replies>[\d.,]+[KkMm]?)\s+🔁\s*(?P<retweets>[\d.,]+[KkMm]?)\s+❤️\s*(?P<likes>[\d.,]+[KkMm]?)"
)


@dataclass(frozen=True)
class ParsedTweet:
    display_name: str
    handle: str
    age_label: str
    paragraphs: Tuple[str, ...]
    replies: str
    retweets: str
    likes: str
    views: str


@dataclass(frozen=True)
class _Segment:
    text: str
    kind: str  # "text" | "mention" | "emoji"


def _find_font(candidates: Sequence[str]) -> Optional[str]:
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _load_font(candidates: Sequence[str], size: int) -> ImageFont.ImageFont:
    path = _find_font(candidates)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


# Bundled Roboto TTFs guarantee crisp typography on bare Linux containers without apt packages
_REGULAR_FONT_PATHS = (
    str(_FONTS_DIR / "Roboto-Regular.ttf"),
    "C:/Windows/Fonts/segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_BOLD_FONT_PATHS = (
    str(_FONTS_DIR / "Roboto-Bold.ttf"),
    "C:/Windows/Fonts/segoeuib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _load_local_emoji_font() -> Tuple[Optional[ImageFont.FreeTypeFont], int]:
    """
    Load a local color emoji font if present.
    Note: Linux `NotoColorEmoji.ttf` is a CBDT bitmap font locked strictly to strike size 109.
    """
    win_emoji = "C:/Windows/Fonts/seguiemj.ttf"
    if os.path.isfile(win_emoji):
        try:
            return ImageFont.truetype(win_emoji, size=36), 36
        except OSError:
            pass

    for linux_emoji in (
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",
    ):
        if os.path.isfile(linux_emoji):
            for strike_size in (109, 128, 64):
                try:
                    return ImageFont.truetype(linux_emoji, size=strike_size), strike_size
                except OSError:
                    continue
    return None, 0


def _twemoji_codepoint_candidates(emoji_text: str) -> List[str]:
    """Generate Twemoji hex filename candidates (with and without U+FE0F variation selector)."""
    full_cps = [f"{ord(c):x}" for c in emoji_text]
    stripped_cps = [f"{ord(c):x}" for c in emoji_text if ord(c) != 0xFE0F]
    candidates: List[str] = []
    for seq in (stripped_cps, full_cps):
        if seq:
            joined = "-".join(seq)
            if joined not in candidates:
                candidates.append(joined)
    return candidates


def _fetch_twemoji_rgba(emoji_text: str) -> Optional[Image.Image]:
    """Fetch official X.com 72x72 Twemoji PNG sprite over HTTPS (cached in RAM after first hit)."""
    for code in _twemoji_codepoint_candidates(emoji_text):
        url = f"{_TWEMOJI_BASE_URL}/{code}.png"
        try:
            resp = httpx.get(url, timeout=2.5, follow_redirects=True)
            if resp.status_code == 200 and resp.content:
                return Image.open(BytesIO(resp.content)).convert("RGBA")
        except Exception:
            continue
    return None


def _render_local_font_emoji(
    emoji_text: str,
    emoji_font: Optional[ImageFont.FreeTypeFont],
    strike_size: int,
) -> Optional[Image.Image]:
    if emoji_font is None or strike_size <= 0:
        return None
    canvas_dim = max(96, strike_size * 2)
    pad = strike_size // 2
    probe = Image.new("RGBA", (canvas_dim, canvas_dim), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(probe)
    try:
        pdraw.text((pad, pad), emoji_text, font=emoji_font, embedded_color=True)
    except Exception:
        return None
    bbox = probe.getbbox()
    if not bbox:
        return None
    return probe.crop(bbox)


def _get_emoji_sprite(
    emoji_text: str,
    target_height: int,
    local_font: Optional[ImageFont.FreeTypeFont],
    local_strike: int,
) -> Optional[Image.Image]:
    """
    Resolve a crisp, tightly cropped RGBA emoji sprite scaled to `target_height`:
    1. Official X.com Twemoji PNG (consistent on Linux & Windows, zero system packages needed)
    2. Local OS emoji font (`seguiemj.ttf` on Windows / `NotoColorEmoji@109` on Linux) if offline
    """
    cache_key = (emoji_text, target_height)
    if cache_key in _EMOJI_SPRITE_CACHE:
        _EMOJI_SPRITE_CACHE.move_to_end(cache_key)
        return _EMOJI_SPRITE_CACHE[cache_key]

    raw_img = _fetch_twemoji_rgba(emoji_text)
    if raw_img is not None:
        bbox = raw_img.getbbox()
        if bbox:
            raw_img = raw_img.crop(bbox)
    else:
        raw_img = _render_local_font_emoji(emoji_text, local_font, local_strike)

    sprite: Optional[Image.Image] = None
    if raw_img is not None and raw_img.width > 0 and raw_img.height > 0:
        scale = target_height / float(raw_img.height)
        new_w = max(1, int(round(raw_img.width * scale)))
        sprite = raw_img.resize((new_w, target_height), Image.Resampling.LANCZOS)

    _EMOJI_SPRITE_CACHE[cache_key] = sprite
    while len(_EMOJI_SPRITE_CACHE) > _EMOJI_CACHE_MAX:
        _EMOJI_SPRITE_CACHE.popitem(last=False)
    return sprite


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    if cp in (0x200D, 0xFE0F, 0xFE0E):
        return True
    if (
        0x1F300 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x1F1E6 <= cp <= 0x1F1FF
    ):
        return True
    return unicodedata.category(ch) == "So" and cp > 0x2000


def _tokenize_segments(text: str) -> List[_Segment]:
    """Split text into styled runs (normal text, @mention/#hashtag, individual emoji clusters)."""
    segments: List[_Segment] = []
    i = 0
    n = len(text)
    buf: List[str] = []

    def _flush_buf() -> None:
        if buf:
            segments.append(_Segment("".join(buf), "text"))
            buf.clear()

    while i < n:
        ch = text[i]
        if _is_emoji_char(ch):
            _flush_buf()
            j = i + 1
            while j < n and (
                ord(text[j]) in (0x200D, 0xFE0F, 0xFE0E, 0x1F3FB, 0x1F3FC, 0x1F3FD, 0x1F3FE, 0x1F3FF)
                or (j > i and ord(text[j - 1]) == 0x200D and _is_emoji_char(text[j]))
            ):
                j += 1
            segments.append(_Segment(text[i:j], "emoji"))
            i = j
            continue

        if ch in ("@", "#") and (i == 0 or text[i - 1].isspace() or text[i - 1] in "(\"'["):
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            token = text[i:j]
            is_valid_tag = j > i + 1 and (ch == "@" or any(c.isalpha() for c in token[1:]))
            if is_valid_tag:
                _flush_buf()
                segments.append(_Segment(token, "mention"))
                i = j
                continue

        buf.append(ch)
        i += 1

    _flush_buf()
    return segments


def _estimate_views(likes: str) -> str:
    raw = likes.strip().upper()
    try:
        if raw.endswith("K"):
            val = float(raw[:-1]) * 1000.0
        elif raw.endswith("M"):
            val = float(raw[:-1]) * 1_000_000.0
        else:
            val = float(raw.replace(",", ""))
        views = max(1200, int(val * random.uniform(14.0, 24.0)))
    except ValueError:
        views = random.randint(25_000, 95_000)

    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M"
    if views >= 1000:
        return f"{views / 1000:.1f}K"
    return str(views)


def parse_tweet_text(
    raw_text: str,
    default_name: str = "Hater Central",
    default_handle: str = "@TheHaterCentral",
) -> ParsedTweet:
    """Extract header, multi-paragraph body, and engagement counts from a formatted post."""
    lines = [ln.rstrip() for ln in raw_text.strip().splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    display_name = default_name
    handle = default_handle
    age_label = f"{random.randint(3, 47)}m"

    if lines:
        m = _HEADER_RE.match(lines[0].strip())
        if m:
            display_name = m.group("name").strip()
            handle = m.group("handle").strip()
            age_label = m.group("time").strip()
            lines = lines[1:]
        elif default_handle in lines[0] or "@HaterCentral_" in lines[0]:
            lines = lines[1:]

    replies = str(random.randint(180, 750))
    retweets = f"{random.uniform(1.1, 3.2):.1f}K"
    likes = f"{random.uniform(8.5, 19.8):.1f}K"

    if lines:
        fm = _FOOTER_RE.search(lines[-1])
        if fm:
            replies = fm.group("replies")
            retweets = fm.group("retweets")
            likes = fm.group("likes")
            lines = lines[:-1]

    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    paragraphs: List[str] = [ln.strip() for ln in lines]

    return ParsedTweet(
        display_name=display_name,
        handle=handle,
        age_label=age_label,
        paragraphs=tuple(paragraphs),
        replies=replies,
        retweets=retweets,
        likes=likes,
        views=_estimate_views(likes),
    )


def _segment_width(
    seg: _Segment,
    text_font: ImageFont.ImageFont,
    local_emoji_font: Optional[ImageFont.FreeTypeFont],
    local_strike: int,
) -> float:
    if seg.kind == "emoji":
        sprite = _get_emoji_sprite(seg.text, EMOJI_TARGET_HEIGHT, local_emoji_font, local_strike)
        return float(sprite.width + 5) if sprite is not None else 0.0
    return float(text_font.getlength(seg.text))


def _wrap_line(
    line: str,
    max_width: float,
    text_font: ImageFont.ImageFont,
    local_emoji_font: Optional[ImageFont.FreeTypeFont],
    local_strike: int,
) -> List[List[_Segment]]:
    """Word-wrap a single paragraph line into visual rows of styled segments."""
    if not line:
        return [[]]

    words = line.split(" ")
    rows: List[List[_Segment]] = []
    current_tokens: List[str] = []
    current_width = 0.0
    space_w = float(text_font.getlength(" "))

    def _measure_word(w: str) -> float:
        return sum(
            _segment_width(s, text_font, local_emoji_font, local_strike)
            for s in _tokenize_segments(w)
        )

    for word in words:
        w_width = _measure_word(word)
        added = w_width if not current_tokens else space_w + w_width
        if current_tokens and current_width + added > max_width:
            rows.append(_tokenize_segments(" ".join(current_tokens)))
            current_tokens = [word]
            current_width = w_width
        else:
            current_tokens.append(word)
            current_width += added

    if current_tokens:
        rows.append(_tokenize_segments(" ".join(current_tokens)))
    return rows


def _draw_verified_badge(draw: ImageDraw.ImageDraw, x: int, y: int, size: int = 30) -> None:
    draw.ellipse((x, y, x + size, y + size), fill=ACCENT_BLUE)
    p1 = (x + size * 0.26, y + size * 0.53)
    p2 = (x + size * 0.43, y + size * 0.70)
    p3 = (x + size * 0.75, y + size * 0.34)
    draw.line([p1, p2, p3], fill=(255, 255, 255, 255), width=max(3, size // 8), joint="curve")


def _draw_avatar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    size: int,
    initials: str,
    bold_font: ImageFont.ImageFont,
) -> None:
    draw.ellipse((x - 2, y - 2, x + size + 2, y + size + 2), fill=AVATAR_RING)
    draw.ellipse((x, y, x + size, y + size), fill=AVATAR_BG)
    inset = 5
    draw.ellipse((x + inset, y + inset, x + size - inset, y + size - inset), fill=(24, 14, 22, 255))
    bbox = draw.textbbox((0, 0), initials, font=bold_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x + (size - tw) / 2 - bbox[0]
    ty = y + (size - th) / 2 - bbox[1]
    draw.text((tx, ty), initials, font=bold_font, fill=(255, 255, 255, 255))


def _draw_action_icons_and_counts(
    draw: ImageDraw.ImageDraw,
    y: int,
    left_x: int,
    right_x: int,
    tweet: ParsedTweet,
    count_font: ImageFont.ImageFont,
) -> None:
    """Draw X.com bottom action bar: Reply, Repost, Like, Views."""
    items = [
        ("reply", tweet.replies, TEXT_MUTED),
        ("repost", tweet.retweets, TEXT_MUTED),
        ("like", tweet.likes, ACCENT_PINK),
        ("views", tweet.views, TEXT_MUTED),
    ]
    usable_w = right_x - left_x
    step = usable_w // 4

    for idx, (kind, label, color) in enumerate(items):
        ix = left_x + idx * step
        iy = y
        s = 24
        if kind == "reply":
            draw.rounded_rectangle((ix, iy + 2, ix + s, iy + s - 2), radius=7, outline=color, width=2)
            draw.polygon(
                [(ix + 5, iy + s - 3), (ix + 3, iy + s + 3), (ix + 11, iy + s - 3)],
                fill=BG_CARD,
                outline=color,
            )
        elif kind == "repost":
            draw.line([(ix + 4, iy + 6), (ix + s - 4, iy + 6)], fill=color, width=2)
            draw.line([(ix + 4, iy + 6), (ix + 4, iy + 14)], fill=color, width=2)
            draw.line([(ix + s - 4, iy + s - 6), (ix + 4, iy + s - 6)], fill=color, width=2)
            draw.line([(ix + s - 4, iy + s - 6), (ix + s - 4, iy + 10)], fill=color, width=2)
            draw.polygon([(ix + s - 7, iy + 2), (ix + s - 1, iy + 6), (ix + s - 7, iy + 10)], fill=color)
            draw.polygon([(ix + 7, iy + s - 10), (ix + 1, iy + s - 6), (ix + 7, iy + s - 2)], fill=color)
        elif kind == "like":
            r = 6
            draw.ellipse((ix + 2, iy + 3, ix + 2 + r * 2, iy + 3 + r * 2), fill=color)
            draw.ellipse((ix + s - 2 - r * 2, iy + 3, ix + s - 2, iy + 3 + r * 2), fill=color)
            draw.polygon(
                [(ix + 2, iy + 10), (ix + s // 2, iy + s - 2), (ix + s - 2, iy + 10)],
                fill=color,
            )
        elif kind == "views":
            draw.line([(ix + 4, iy + s - 3), (ix + 4, iy + 12)], fill=color, width=3)
            draw.line([(ix + 10, iy + s - 3), (ix + 10, iy + 5)], fill=color, width=3)
            draw.line([(ix + 16, iy + s - 3), (ix + 16, iy + 10)], fill=color, width=3)
            draw.line([(ix + 22, iy + s - 3), (ix + 22, iy + 7)], fill=color, width=3)

        draw.text((ix + s + 10, iy - 2), label, font=count_font, fill=TEXT_MUTED)


def render_tweet_png(
    post_text: str,
    *,
    league_tag: str = "PEL 2v2 League",
    now_ist: Optional[datetime] = None,
) -> bytes:
    """Render a formatted commentary/banter post as an X.com-style dark-mode PNG."""
    tweet = parse_tweet_text(post_text)

    font_name = _load_font(_BOLD_FONT_PATHS, 31)
    font_handle = _load_font(_REGULAR_FONT_PATHS, 26)
    font_body = _load_font(_REGULAR_FONT_PATHS, 34)
    font_meta = _load_font(_REGULAR_FONT_PATHS, 25)
    font_counts = _load_font(_REGULAR_FONT_PATHS, 24)
    font_avatar = _load_font(_BOLD_FONT_PATHS, 32)
    local_emoji_font, local_strike = _load_local_emoji_font()

    content_left = OUTER_MARGIN + PADDING_X
    content_right = CARD_WIDTH - OUTER_MARGIN - PADDING_X
    max_text_width = float(content_right - content_left)

    wrapped_rows: List[Tuple[bool, List[_Segment]]] = []
    for para in tweet.paragraphs:
        if not para:
            wrapped_rows.append((True, []))
            continue
        for row_segs in _wrap_line(para, max_text_width, font_body, local_emoji_font, local_strike):
            wrapped_rows.append((False, row_segs))

    line_height = 46
    blank_gap = 20
    body_height = sum(blank_gap if is_blank else line_height for is_blank, _ in wrapped_rows)

    header_height = AVATAR_SIZE + 26
    meta_height = 54
    divider_gap = 22
    actions_height = 36
    card_height = (
        PADDING_TOP
        + header_height
        + body_height
        + 26
        + meta_height
        + divider_gap
        + actions_height
        + PADDING_BOTTOM
    )
    canvas_height = card_height + OUTER_MARGIN * 2

    img = Image.new("RGBA", (CARD_WIDTH, canvas_height), BG_OUTER)
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        (OUTER_MARGIN, OUTER_MARGIN, CARD_WIDTH - OUTER_MARGIN, canvas_height - OUTER_MARGIN),
        radius=26,
        fill=BG_CARD,
        outline=BORDER_CARD,
        width=2,
    )

    hx = content_left
    hy = OUTER_MARGIN + PADDING_TOP
    initials = "".join(part[0].upper() for part in tweet.display_name.split()[:2]) or "HC"
    _draw_avatar(draw, hx, hy, AVATAR_SIZE, initials, font_avatar)

    tx = hx + AVATAR_SIZE + 20
    name_y = hy + 10
    draw.text((tx, name_y), tweet.display_name, font=font_name, fill=TEXT_PRIMARY)
    name_w = int(font_name.getlength(tweet.display_name))
    _draw_verified_badge(draw, tx + name_w + 10, name_y + 4, size=28)

    sub_line = f"{tweet.handle}  ·  {tweet.age_label}"
    draw.text((tx, name_y + 40), sub_line, font=font_handle, fill=TEXT_MUTED)

    for dot_i in range(3):
        dx = content_right - 28 + dot_i * 10
        dy = hy + 22
        draw.ellipse((dx, dy, dx + 5, dy + 5), fill=TEXT_MUTED)

    sample_bbox = font_body.getbbox("Ag")
    text_mid_offset = (sample_bbox[1] + sample_bbox[3]) / 2.0

    cy = hy + header_height
    for is_blank, segs in wrapped_rows:
        if is_blank:
            cy += blank_gap
            continue
        cx = float(content_left)
        for seg in segs:
            if seg.kind == "emoji":
                sprite = _get_emoji_sprite(seg.text, EMOJI_TARGET_HEIGHT, local_emoji_font, local_strike)
                if sprite is not None:
                    ex = int(round(cx + 2))
                    ey = int(round(cy + text_mid_offset - (sprite.height / 2.0)))
                    img.alpha_composite(sprite, dest=(ex, ey))
                    cx += float(sprite.width + 5)
            elif seg.kind == "mention":
                draw.text((cx, cy), seg.text, font=font_body, fill=ACCENT_BLUE)
                cx += float(font_body.getlength(seg.text))
            else:
                draw.text((cx, cy), seg.text, font=font_body, fill=TEXT_PRIMARY)
                cx += float(font_body.getlength(seg.text))
        cy += line_height

    dt = now_ist or datetime.now(IST)
    time_str = dt.strftime("%I:%M %p · %b %d, %Y").lstrip("0")
    meta_text = f"{time_str} · {league_tag}"
    meta_y = cy + 20
    draw.text((content_left, meta_y), meta_text, font=font_meta, fill=TEXT_MUTED)

    div_y = meta_y + meta_height - 10
    draw.line([(content_left, div_y), (content_right, div_y)], fill=BORDER_CARD, width=1)

    actions_y = div_y + divider_gap
    _draw_action_icons_and_counts(
        draw,
        y=actions_y,
        left_x=content_left,
        right_x=content_right,
        tweet=tweet,
        count_font=font_counts,
    )

    buf = BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
