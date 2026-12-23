"""Ultra-modern editorial 1080x1920 slide composer for TikTok & Telegram (Anecdote / Power Level)."""

from __future__ import annotations

import io
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from bot.models.slide import Category

SLIDE_WIDTH: Final[int] = 1080
SLIDE_HEIGHT: Final[int] = 1920

# Balanced TikTok ATH/HUD safe box: centered look while clearing top, bottom & right HUD
_SAFE_LEFT: Final[int] = 76
_SAFE_RIGHT: Final[int] = 96
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT  # 908 px
_SAFE_TOP: Final[int] = 210
_SAFE_BOTTOM: Final[int] = 1500

_BRAND_RED: Final[tuple[int, int, int]] = (239, 68, 68)
_BRAND_DARK_RED: Final[tuple[int, int, int]] = (153, 27, 27)
_ACCENT_COLORS: Final[dict[Category, tuple[int, int, int]]] = {
    Category.TOP_MOIS: (245, 158, 11),
    Category.ACTUS: _BRAND_RED,
    Category.POWER_LEVEL: _BRAND_RED,
    Category.ANECDOTE: _BRAND_RED,
}


@dataclass(frozen=True, slots=True)
class SlideRenderInput:
    """Data required to render a single vertical editorial carousel slide."""

    category: Category
    title: str
    description: str
    index: int  # 1-based display index
    total: int
    key_points: tuple[str, ...] = ()
    credit: str | None = None
    image_bytes: bytes | None = None


def _load_font(
    size: int,
    style: str = "body",
    fonts_dir: Path | None = None,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[Path] = []
    if fonts_dir is not None and fonts_dir.is_dir():
        candidates.extend(sorted(fonts_dir.glob("*.ttf")))

    if style == "display":
        names = ["seguibli.ttf", "impact.ttf", "ariblk.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "title":
        names = ["seguibl.ttf", "impact.ttf", "ariblk.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "bold":
        names = ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
    else:
        names = ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"]

    for name in names:
        candidates.append(Path("C:/Windows/Fonts") / name)
        candidates.append(Path("/usr/share/fonts/truetype/dejavu") / name)

    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_editorial_backdrop(
    image_bytes: bytes | None,
    accent: tuple[int, int, int],
) -> Image.Image:
    """Build a moody, atmospheric 1080x1920 backdrop with vignette & manga speedlines."""
    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                bg = ImageOps.fit(
                    raw.convert("RGB"),
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.35),
                )
                bg = ImageEnhance.Color(bg).enhance(0.85)
                bg = bg.filter(ImageFilter.GaussianBlur(radius=42))
                canvas = bg.convert("RGBA")
        except OSError:
            canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (10, 11, 18, 255))
    else:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (10, 11, 18, 255))

    # Deep vertical slate-to-obsidian wash + soft crimson upper glow
    wash = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    wdraw = ImageDraw.Draw(wash)
    for y in range(SLIDE_HEIGHT):
        t = y / SLIDE_HEIGHT
        # Darker at top & bottom for editorial focus
        alpha = int(178 + 52 * abs(t - 0.38))
        r = int(8 + accent[0] * 0.14 * max(0.0, 1.0 - t * 1.6))
        g = int(9 + accent[1] * 0.05 * max(0.0, 1.0 - t * 1.8))
        b = int(18 + 6 * (1.0 - t))
        wdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(r, g, b, min(240, alpha)))

    # Subtle diagonal manga accent streaks kept very restrained for a refined matte finish
    streaks = [
        ([(0, 420), (310, 0), (390, 0), (0, 520)], (*accent, 18)),
        ([(760, 0), (920, 0), (SLIDE_WIDTH, 220), (SLIDE_WIDTH, 340)], (*_BRAND_DARK_RED, 22)),
    ]
    for poly, color in streaks:
        wdraw.polygon(poly, fill=color)

    return Image.alpha_composite(canvas, wash)


def _make_hero_card(
    image_bytes: bytes | None,
    width: int,
    height: int,
    accent: tuple[int, int, int],
    *,
    badge_text: str,
    page_text: str,
    badge_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    pill_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> tuple[Image.Image, Image.Image] | None:
    """Create a floating rounded hero artwork card + soft drop shadow."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.22),
            )
            fitted = ImageEnhance.Color(fitted).enhance(1.12)
            fitted = ImageEnhance.Contrast(fitted).enhance(1.07)
            sharp = fitted.filter(ImageFilter.UnsharpMask(radius=1.1, percent=135, threshold=2))
    except OSError:
        return None

    radius = 30
    card = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, height - 1], radius=radius, fill=255)
    card.paste(sharp.convert("RGBA"), (0, 0), mask)

    # Subtle bottom dark gradient inside the photo so overlapping badge pops cleanly
    fade = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    fdraw = ImageDraw.Draw(fade)
    fade_start = int(height * 0.68)
    span = height - fade_start
    for i in range(span):
        a = int(170 * ((i / max(1, span)) ** 1.3))
        fdraw.line([(0, fade_start + i), (width, fade_start + i)], fill=(6, 8, 16, a))
    fade.putalpha(Image.composite(fade.getchannel("A"), Image.new("L", (width, height), 0), mask))
    card = Image.alpha_composite(card, fade)

    cdraw = ImageDraw.Draw(card)
    # Crisp luminous border
    cdraw.rounded_rectangle(
        [1, 1, width - 2, height - 2],
        radius=radius,
        outline=(255, 255, 255, 65),
        width=2,
    )
    cdraw.rounded_rectangle(
        [0, 0, width - 1, height - 1],
        radius=radius,
        outline=(*accent, 210),
        width=3,
    )

    # Top-right glassmorphic page pill (01 / 03)
    pbox = cdraw.textbbox((0, 0), page_text, font=pill_font)
    pw = int(pbox[2] - pbox[0]) + 34
    ph = 44
    px1 = width - pw - 22
    py1 = 20
    cdraw.rounded_rectangle(
        [px1, py1, px1 + pw, py1 + ph],
        radius=22,
        fill=(10, 12, 22, 215),
        outline=(255, 255, 255, 110),
        width=2,
    )
    cdraw.text(
        (px1 + pw // 2, py1 + ph // 2),
        page_text,
        font=pill_font,
        fill=(255, 255, 255, 255),
        anchor="mm",
    )

    # Bottom-left bold crimson category ribbon inside hero card
    bbox = cdraw.textbbox((0, 0), badge_text, font=badge_font)
    bw = int(bbox[2] - bbox[0]) + 38
    bh = 46
    bx1 = 22
    by1 = height - bh - 20
    cdraw.rounded_rectangle(
        [bx1, by1, bx1 + bw, by1 + bh],
        radius=12,
        fill=(*accent, 250),
    )
    cdraw.text(
        (bx1 + bw // 2, by1 + bh // 2),
        badge_text,
        font=badge_font,
        fill=(255, 255, 255, 255),
        anchor="mm",
    )

    # Floating soft drop shadow
    pad = 26
    shadow = Image.new("RGBA", (width + pad * 2, height + pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [pad, pad + 10, pad + width, pad + height + 10],
        radius=radius,
        fill=(0, 0, 0, 185),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=18))
    return card, shadow


def _wrap_to_pixel_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Word-wrap text strictly by rendered pixel width (glues French punctuation like ' ?')."""
    # Prevent orphan French punctuation (' ?', ' !', ' :') on a new line
    normalized = text.replace(" ?", "\u00a0?").replace(" !", "\u00a0!").replace(" :", "\u00a0:")
    words = normalized.split(" ")
    words = [w for w in words if w]
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _measure_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    line_gap: int,
) -> int:
    total = 0
    for idx, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        total += max(0, int(bbox[3]))
        if idx < len(lines) - 1:
            total += line_gap
    return total


class SlideRenderer:
    """Renders ultra-modern editorial 1080x1920 PNG slides inside TikTok's safe zone."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
    ) -> None:
        self._media_dir = Path(media_dir)
        self._fonts_dir = Path(fonts_dir) if fonts_dir is not None else None

    def render_bytes(self, data: SlideRenderInput) -> bytes:
        """Compose a gallery-grade vertical editorial slide and return PNG bytes."""
        accent = _ACCENT_COLORS[data.category]
        canvas = _make_editorial_backdrop(data.image_bytes, accent)
        draw = ImageDraw.Draw(canvas)

        badge_font = _load_font(22, "bold", self._fonts_dir)
        pill_font = _load_font(23, "display", self._fonts_dir)
        title_font = _load_font(48, "title", self._fonts_dir)
        body_font = _load_font(31, "body", self._fonts_dir)
        chip_font = _load_font(26, "bold", self._fonts_dir)
        wm_font = _load_font(25, "bold", self._fonts_dir)

        body_pad_x, body_pad_y = 30, 26
        chip_pad_x, chip_pad_y, chip_gap = 24, 15, 14

        title_lines = _wrap_to_pixel_width(draw, data.title.strip(), title_font, _CONTENT_W)
        desc_lines = _wrap_to_pixel_width(
            draw, data.description.strip(), body_font, _CONTENT_W - body_pad_x * 2
        )
        point_blocks: list[list[str]] = []
        for pt in data.key_points[:2]:
            cleaned_pt = pt.strip()
            if cleaned_pt:
                wrapped = _wrap_to_pixel_width(
                    draw, cleaned_pt, chip_font, _CONTENT_W - chip_pad_x * 2 - 10
                )
                if wrapped:
                    point_blocks.append(wrapped)

        title_h = _measure_lines(draw, title_lines, title_font, 14)
        desc_card_h = (
            _measure_lines(draw, desc_lines, body_font, 14) + body_pad_y * 2 + 8
            if desc_lines
            else 0
        )
        chips_h = sum(
            _measure_lines(draw, blk, chip_font, 10) + chip_pad_y * 2 + 6 for blk in point_blocks
        ) + max(0, len(point_blocks) - 1) * chip_gap

        text_stack_h = (
            title_h
            + 42  # generous gap + crimson accent rule
            + (desc_card_h + 22 if desc_card_h else 0)
            + (chips_h + 22 if chips_h else 0)
            + 46  # footer handle row
        )
        safe_h = _SAFE_BOTTOM - _SAFE_TOP
        art_h = max(320, min(580, safe_h - text_stack_h - 32))

        badge_text = "LE SAVAIS-TU ?" if data.category is Category.ANECDOTE else data.category.label.upper()
        page_text = f"{data.index:02d} / {data.total:02d}"
        hero = _make_hero_card(
            data.image_bytes,
            _CONTENT_W,
            art_h,
            accent,
            badge_text=badge_text,
            page_text=page_text,
            badge_font=badge_font,
            pill_font=pill_font,
        )

        total_h = (art_h + 32 if hero is not None else 0) + text_stack_h
        y = _SAFE_TOP + max(0, (safe_h - total_h) // 2)

        if hero is not None:
            card, shadow = hero
            canvas.alpha_composite(shadow, dest=(_SAFE_LEFT - 26, y - 26))
            canvas.alpha_composite(card, dest=(_SAFE_LEFT, y))
            y += art_h + 32
            draw = ImageDraw.Draw(canvas)

        # Bold editorial title with crisp dark shadow (accurate bottom bbox)
        for line in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 3, y + 3), line, font=title_font, fill=(0, 0, 0, 215))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 14

        # Short crimson accent rule cleanly spaced below the title descenders
        y += 8
        draw.rounded_rectangle([_SAFE_LEFT, y, _SAFE_LEFT + 96, y + 7], radius=4, fill=(*accent, 255))
        y += 28

        # Glassmorphic dark card for the description (100% readable on any background)
        if desc_lines:
            draw.rounded_rectangle(
                [_SAFE_LEFT, y, _SAFE_LEFT + _CONTENT_W, y + desc_card_h],
                radius=20,
                fill=(10, 12, 22, 220),
                outline=(255, 255, 255, 42),
                width=2,
            )
            dy = y + body_pad_y
            for line in desc_lines:
                bbox = draw.textbbox((_SAFE_LEFT + body_pad_x, dy), line, font=body_font)
                draw.text((_SAFE_LEFT + body_pad_x, dy), line, font=body_font, fill=(255, 255, 255, 255))
                dy = int(bbox[3]) + 14
            y += desc_card_h + 22

        # Individual dark glass takeaway chips with glowing crimson left bar (no dots)
        for blk_idx, blk_lines in enumerate(point_blocks):
            blk_h = _measure_lines(draw, blk_lines, chip_font, 10)
            box_h = blk_h + chip_pad_y * 2 + 6
            max_bw = max(
                int(draw.textbbox((0, 0), ln, font=chip_font)[2] - draw.textbbox((0, 0), ln, font=chip_font)[0])
                for ln in blk_lines
            )
            box_right = min(_SAFE_LEFT + _CONTENT_W, _SAFE_LEFT + max_bw + chip_pad_x * 2 + 10)
            draw.rounded_rectangle(
                [_SAFE_LEFT, y, box_right, y + box_h],
                radius=14,
                fill=(10, 12, 22, 220),
                outline=(255, 255, 255, 34),
                width=1,
            )
            draw.rounded_rectangle(
                [_SAFE_LEFT, y + 9, _SAFE_LEFT + 7, y + box_h - 9],
                radius=3,
                fill=(*accent, 255),
            )
            ty = y + chip_pad_y
            for ln in blk_lines:
                bbox = draw.textbbox((_SAFE_LEFT + chip_pad_x + 4, ty), ln, font=chip_font)
                draw.text((_SAFE_LEFT + chip_pad_x + 4, ty), ln, font=chip_font, fill=(255, 255, 255, 255))
                ty = int(bbox[3]) + 10
            y += box_h + (chip_gap if blk_idx < len(point_blocks) - 1 else 0)

        # Clean left-aligned channel watermark + subtle right swipe cue
        footer_y = y + 26
        draw.text((_SAFE_LEFT, footer_y), "@actumangaanime", font=wm_font, fill=(255, 255, 255, 195), anchor="lt")
        if data.index < data.total:
            draw.text(
                (_SAFE_LEFT + _CONTENT_W, footer_y),
                "SWIPE →",
                font=wm_font,
                fill=(*accent, 225),
                anchor="rt",
            )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_to_file(self, data: SlideRenderInput) -> str:
        """Render a slide and save it as a PNG under `media_dir`."""
        png_bytes = self.render_bytes(data)
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"slide_{uuid.uuid4().hex}.png"
        out_path.write_bytes(png_bytes)
        return str(out_path)
