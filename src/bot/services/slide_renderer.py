"""Pillow-based 1080x1920 vertical slide composer for Telegram & TikTok."""

from __future__ import annotations

import io
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from bot.models.slide import Category

SLIDE_WIDTH: Final[int] = 1080
SLIDE_HEIGHT: Final[int] = 1920
_SAFE_MARGIN_X: Final[int] = 68
_SAFE_RIGHT_MARGIN: Final[int] = 148  # Clears TikTok right-side Like/Comment/Share HUD
_SAFE_TOP_Y: Final[int] = 200  # Clears TikTok top search/tabs HUD
_SAFE_BOTTOM_Y: Final[int] = 1480  # Clears TikTok bottom caption/audio HUD

_ACCENT_COLORS: Final[dict[Category, tuple[int, int, int]]] = {
    Category.TOP_MOIS: (255, 196, 0),
    Category.ACTUS: (239, 68, 68),
    Category.POWER_LEVEL: (239, 68, 68),
    Category.ANECDOTE: (239, 68, 68),
}


@dataclass(frozen=True, slots=True)
class SlideRenderInput:
    """Data required to render a single vertical carousel slide."""

    category: Category
    title: str
    description: str
    index: int  # 1-based display index
    total: int
    key_points: tuple[str, ...] = ()
    credit: str | None = None
    image_bytes: bytes | None = None


def _load_font(size: int, *, bold: bool = False, fonts_dir: Path | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[Path] = []
    if fonts_dir is not None and fonts_dir.is_dir():
        if bold:
            candidates.extend(sorted(fonts_dir.glob("*Bold*.ttf")))
            candidates.extend(sorted(fonts_dir.glob("*.ttf")))
        else:
            candidates.extend(sorted(fonts_dir.glob("*Regular*.ttf")))
            candidates.extend(sorted(fonts_dir.glob("*.ttf")))

    system_names = (
        ["arialbd.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
        if bold
        else ["arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"]
    )
    for name in system_names:
        candidates.append(Path("C:/Windows/Fonts") / name)
        candidates.append(Path("/usr/share/fonts/truetype/dejavu") / name)

    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_background(image_bytes: bytes | None, accent: tuple[int, int, int]) -> Image.Image:
    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                rgb = raw.convert("RGB")
                fitted = ImageOps.fit(
                    rgb,
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.35),
                )
                return fitted.filter(ImageFilter.UnsharpMask(radius=1.2, percent=120, threshold=3))
        except OSError:
            pass

    # Clean dark gradient fallback when no image is supplied
    bg = Image.new("RGB", (SLIDE_WIDTH, SLIDE_HEIGHT), (18, 20, 32))
    draw = ImageDraw.Draw(bg)
    for y in range(SLIDE_HEIGHT):
        ratio = y / SLIDE_HEIGHT
        r = int(18 + accent[0] * 0.14 * (1 - ratio))
        g = int(20 + accent[1] * 0.14 * (1 - ratio))
        b = int(32 + accent[2] * 0.18 * (1 - ratio))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(r, g, b))
    return bg


def _apply_readability_gradients(base: Image.Image) -> Image.Image:
    overlay = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Light top vignette keeping the original key visual vibrant
    top_h = 200
    for y in range(top_h):
        alpha = int(125 * (1 - y / top_h))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 10, 18, alpha))

    # Lower gradient slightly deeper so white anecdote text pops cleanly over any bright artwork
    bot_start = int(SLIDE_HEIGHT * 0.46)
    bot_span = SLIDE_HEIGHT - bot_start
    for i in range(bot_span):
        ratio = i / bot_span
        alpha = int(238 * (ratio**1.2))
        draw.line([(0, bot_start + i), (SLIDE_WIDTH, bot_start + i)], fill=(6, 8, 16, alpha))

    return Image.alpha_composite(base.convert("RGBA"), overlay)


def _wrap_to_pixel_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Word-wrap text strictly by rendered pixel width so nothing is ever cut off."""
    words = text.split()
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
        total += max(0, int(bbox[3] - bbox[1]))
        if idx < len(lines) - 1:
            total += line_gap
    return total


class SlideRenderer:
    """Renders crisp 1080x1920 PNG slides with consistent typography and safe margins."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
    ) -> None:
        self._media_dir = Path(media_dir)
        self._fonts_dir = Path(fonts_dir) if fonts_dir is not None else None

    def render_bytes(self, data: SlideRenderInput) -> bytes:
        """Compose a single slide and return PNG bytes."""
        accent = _ACCENT_COLORS[data.category]
        base = _make_background(data.image_bytes, accent)
        canvas = _apply_readability_gradients(base)
        draw = ImageDraw.Draw(canvas)

        badge_font = _load_font(34, bold=True, fonts_dir=self._fonts_dir)
        title_font = _load_font(62, bold=True, fonts_dir=self._fonts_dir)
        body_font = _load_font(38, bold=False, fonts_dir=self._fonts_dir)
        bullet_font = _load_font(34, bold=True, fonts_dir=self._fonts_dir)
        credit_font = _load_font(26, bold=False, fonts_dir=self._fonts_dir)

        # Top-left category badge (inside TikTok safe zone)
        badge_text = (
            "LE SAVAIS-TU ?"
            if data.category is Category.ANECDOTE
            else data.category.label.upper()
        )
        b_box = draw.textbbox((0, 0), badge_text, font=badge_font)
        bw, bh = b_box[2] - b_box[0], b_box[3] - b_box[1]
        draw.rounded_rectangle(
            [_SAFE_MARGIN_X, _SAFE_TOP_Y, _SAFE_MARGIN_X + bw + 44, _SAFE_TOP_Y + bh + 28],
            radius=20,
            fill=(*accent, 235),
        )
        draw.text((_SAFE_MARGIN_X + 22, _SAFE_TOP_Y + 10), badge_text, font=badge_font, fill=(14, 16, 24, 255))

        # Top-right pagination pill (left of TikTok right-side HUD)
        page_text = f"{data.index}/{data.total}"
        p_box = draw.textbbox((0, 0), page_text, font=badge_font)
        pw, ph = p_box[2] - p_box[0], p_box[3] - p_box[1]
        px2 = SLIDE_WIDTH - _SAFE_RIGHT_MARGIN
        px1 = px2 - (pw + 40)
        draw.rounded_rectangle(
            [px1, _SAFE_TOP_Y, px2, _SAFE_TOP_Y + ph + 28],
            radius=20,
            fill=(15, 18, 28, 200),
            outline=(255, 255, 255, 90),
            width=2,
        )
        draw.text((px1 + 20, _SAFE_TOP_Y + 10), page_text, font=badge_font, fill=(255, 255, 255, 255))

        # Pixel-accurate wrapping so NO text or key-point card ever clips or overflows
        max_text_w = SLIDE_WIDTH - _SAFE_MARGIN_X - _SAFE_RIGHT_MARGIN
        card_pad_x, card_pad_y, card_gap = 22, 13, 14
        title_lines = _wrap_to_pixel_width(draw, data.title.strip(), title_font, max_text_w)
        desc_lines = _wrap_to_pixel_width(draw, data.description.strip(), body_font, max_text_w)
        point_blocks: list[list[str]] = []
        for pt in data.key_points[:3]:
            cleaned_pt = pt.strip()
            if cleaned_pt:
                wrapped_pt = _wrap_to_pixel_width(
                    draw, cleaned_pt, bullet_font, max_text_w - card_pad_x * 2 - 6
                )
                if wrapped_pt:
                    point_blocks.append(wrapped_pt)

        title_h = _measure_lines(draw, title_lines, title_font, 14)
        desc_h = _measure_lines(draw, desc_lines, body_font, 12)
        points_total_h = sum(
            _measure_lines(draw, blk, bullet_font, 10) + card_pad_y * 2 for blk in point_blocks
        ) + max(0, len(point_blocks) - 1) * card_gap

        block_h = (
            title_h
            + (26 if desc_lines else 0)
            + desc_h
            + (26 if point_blocks else 0)
            + points_total_h
        )
        y = max(_SAFE_TOP_Y + 120, _SAFE_BOTTOM_Y - block_h - 46)

        # Accent bar above title
        draw.rounded_rectangle([_SAFE_MARGIN_X, y - 24, _SAFE_MARGIN_X + 110, y - 14], radius=5, fill=(*accent, 255))

        for line in title_lines:
            draw.text((_SAFE_MARGIN_X + 2, y + 2), line, font=title_font, fill=(0, 0, 0, 210))
            draw.text((_SAFE_MARGIN_X, y), line, font=title_font, fill=(255, 255, 255, 255))
            bbox = draw.textbbox((0, 0), line, font=title_font)
            y += max(0, int(bbox[3] - bbox[1])) + 14

        if desc_lines:
            y += 12
            for line in desc_lines:
                draw.text((_SAFE_MARGIN_X + 2, y + 2), line, font=body_font, fill=(0, 0, 0, 200))
                draw.text((_SAFE_MARGIN_X, y), line, font=body_font, fill=(255, 255, 255, 255))
                bbox = draw.textbbox((0, 0), line, font=body_font)
                y += max(0, int(bbox[3] - bbox[1])) + 12

        if point_blocks:
            y += 18
            for blk_idx, blk_lines in enumerate(point_blocks):
                blk_h = _measure_lines(draw, blk_lines, bullet_font, 10)
                box_h = blk_h + card_pad_y * 2
                max_bw = max(
                    int(draw.textbbox((0, 0), line, font=bullet_font)[2] - draw.textbbox((0, 0), line, font=bullet_font)[0])
                    for line in blk_lines
                )
                box_right = min(
                    SLIDE_WIDTH - _SAFE_RIGHT_MARGIN,
                    _SAFE_MARGIN_X + max_bw + card_pad_x * 2 + 6,
                )
                # Individual dark card + thin crimson left edge (no bullet dots needed)
                draw.rounded_rectangle(
                    [_SAFE_MARGIN_X - 4, y, box_right, y + box_h],
                    radius=12,
                    fill=(8, 10, 18, 195),
                )
                draw.rounded_rectangle(
                    [_SAFE_MARGIN_X - 4, y + 8, _SAFE_MARGIN_X + 2, y + box_h - 8],
                    radius=3,
                    fill=(*accent, 255),
                )
                ty = y + card_pad_y
                for line in blk_lines:
                    draw.text((_SAFE_MARGIN_X + card_pad_x, ty), line, font=bullet_font, fill=(255, 255, 255, 255))
                    bbox = draw.textbbox((0, 0), line, font=bullet_font)
                    ty += max(0, int(bbox[3] - bbox[1])) + 10
                y += box_h + (card_gap if blk_idx < len(point_blocks) - 1 else 0)

        # Clean channel watermark left-aligned with the paragraph block
        draw.text(
            (_SAFE_MARGIN_X, y + 18),
            "@actumangaanime",
            font=credit_font,
            fill=(255, 255, 255, 165),
            anchor="lt",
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
