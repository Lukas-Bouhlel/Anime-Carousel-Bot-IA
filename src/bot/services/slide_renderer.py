"""Sharp 1080x1920 vertical slide composer (Anecdote / Power Level) inside TikTok safe zone."""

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
# Strict TikTok HUD safe box: zero overlap with top bar, bottom caption, or right icons
_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 148
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 240
_SAFE_BOTTOM: Final[int] = 1470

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


def _load_font(
    size: int,
    *,
    bold: bool = False,
    fonts_dir: Path | None = None,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[Path] = []
    if fonts_dir is not None and fonts_dir.is_dir():
        if bold:
            candidates.extend(sorted(fonts_dir.glob("*Bold*.ttf")))
        candidates.extend(sorted(fonts_dir.glob("*.ttf")))

    system_names = (
        ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
        if bold
        else ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"]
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


def _make_ambient_background(
    image_bytes: bytes | None,
    accent: tuple[int, int, int],
) -> Image.Image:
    """Create a rich dark ambient backdrop (blurred artwork echo + vignette)."""
    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                fitted = ImageOps.fit(
                    raw.convert("RGB"),
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.35),
                )
                blurred = fitted.filter(ImageFilter.GaussianBlur(radius=36))
                overlay = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 10, 18, 190))
                return Image.alpha_composite(blurred.convert("RGBA"), overlay)
        except OSError:
            pass

    bg = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (12, 12, 20, 255))
    draw = ImageDraw.Draw(bg)
    for y in range(SLIDE_HEIGHT):
        t = y / SLIDE_HEIGHT
        r = int(16 + accent[0] * 0.14 * (1 - t))
        g = int(12 + accent[1] * 0.08 * (1 - t))
        b = int(20 + accent[2] * 0.10 * (1 - t))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(r, g, b, 255))
    return bg


def _make_sharp_art_card(
    image_bytes: bytes | None,
    card_w: int,
    card_h: int,
    accent: tuple[int, int, int],
) -> Image.Image | None:
    """Render the anime artwork crisply without extreme 480p over-stretching."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (card_w, card_h),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.25),
            )
            sharp = fitted.filter(ImageFilter.UnsharpMask(radius=1.0, percent=135, threshold=2))
    except OSError:
        return None

    card = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, card_w - 1, card_h - 1], radius=24, fill=255)
    card.paste(sharp.convert("RGBA"), (0, 0), mask)
    ImageDraw.Draw(card).rounded_rectangle(
        [0, 0, card_w - 1, card_h - 1],
        radius=24,
        outline=(*accent, 190),
        width=3,
    )
    return card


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
    """Renders crisp, centered 1080x1920 PNG slides inside TikTok's safe zone."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
    ) -> None:
        self._media_dir = Path(media_dir)
        self._fonts_dir = Path(fonts_dir) if fonts_dir is not None else None

    def render_bytes(self, data: SlideRenderInput) -> bytes:
        """Compose a sharp centered slide and return PNG bytes."""
        accent = _ACCENT_COLORS[data.category]
        canvas = _make_ambient_background(data.image_bytes, accent)
        draw = ImageDraw.Draw(canvas)

        badge_font = _load_font(28, bold=True, fonts_dir=self._fonts_dir)
        title_font = _load_font(48, bold=True, fonts_dir=self._fonts_dir)
        body_font = _load_font(33, bold=False, fonts_dir=self._fonts_dir)
        bullet_font = _load_font(29, bold=True, fonts_dir=self._fonts_dir)
        wm_font = _load_font(26, bold=True, fonts_dir=self._fonts_dir)

        card_pad_x, card_pad_y, card_gap = 20, 12, 12
        title_lines = _wrap_to_pixel_width(draw, data.title.strip(), title_font, _CONTENT_W)
        desc_lines = _wrap_to_pixel_width(draw, data.description.strip(), body_font, _CONTENT_W)
        point_blocks: list[list[str]] = []
        for pt in data.key_points[:3]:
            cleaned_pt = pt.strip()
            if cleaned_pt:
                wrapped_pt = _wrap_to_pixel_width(
                    draw, cleaned_pt, bullet_font, _CONTENT_W - card_pad_x * 2 - 8
                )
                if wrapped_pt:
                    point_blocks.append(wrapped_pt)

        # Measure full text stack to center the entire [art + header + text + handle] block
        badge_row_h = 56
        title_h = _measure_lines(draw, title_lines, title_font, 10)
        desc_h = _measure_lines(draw, desc_lines, body_font, 10)
        points_h = sum(
            _measure_lines(draw, blk, bullet_font, 8) + card_pad_y * 2 for blk in point_blocks
        ) + max(0, len(point_blocks) - 1) * card_gap
        wm_h = 40

        text_block_h = (
            badge_row_h
            + 20
            + title_h
            + (18 + desc_h if desc_lines else 0)
            + (20 + points_h if point_blocks else 0)
            + 20
            + wm_h
        )
        safe_h = _SAFE_BOTTOM - _SAFE_TOP
        # Size sharp framed art card to fit remaining safe height without upscaling softly
        art_h = max(300, min(520, safe_h - text_block_h - 30))
        art_card = _make_sharp_art_card(data.image_bytes, _CONTENT_W, art_h, accent)

        total_h = (art_h + 30 if art_card is not None else 0) + text_block_h
        y = _SAFE_TOP + max(0, (safe_h - total_h) // 2)

        if art_card is not None:
            canvas.alpha_composite(art_card, dest=(_SAFE_LEFT, y))
            y += art_h + 30
            draw = ImageDraw.Draw(canvas)

        # Category badge + pagination pill row
        badge_text = "LE SAVAIS-TU ?" if data.category is Category.ANECDOTE else data.category.label.upper()
        b_box = draw.textbbox((0, 0), badge_text, font=badge_font)
        bw = int(b_box[2] - b_box[0]) + 36
        draw.rounded_rectangle(
            [_SAFE_LEFT, y, _SAFE_LEFT + bw, y + badge_row_h - 6],
            radius=16,
            fill=(*accent, 245),
        )
        draw.text(
            (_SAFE_LEFT + bw // 2, y + (badge_row_h - 6) // 2),
            badge_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )

        page_text = f"{data.index}/{data.total}"
        p_box = draw.textbbox((0, 0), page_text, font=badge_font)
        pw = int(p_box[2] - p_box[0]) + 36
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, y, px2, y + badge_row_h - 6],
            radius=16,
            fill=(16, 18, 28, 230),
            outline=(*accent, 210),
            width=2,
        )
        draw.text(
            (px2 - pw // 2, y + (badge_row_h - 6) // 2),
            page_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )
        y += badge_row_h + 20

        # Title
        for line in title_lines:
            draw.text((_SAFE_LEFT + 2, y + 2), line, font=title_font, fill=(0, 0, 0, 210))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            bbox = draw.textbbox((0, 0), line, font=title_font)
            y += max(0, int(bbox[3] - bbox[1])) + 10

        # Description (pure white, pixel-wrapped, crisp shadow)
        if desc_lines:
            y += 12
            for line in desc_lines:
                draw.text((_SAFE_LEFT + 2, y + 2), line, font=body_font, fill=(0, 0, 0, 200))
                draw.text((_SAFE_LEFT, y), line, font=body_font, fill=(255, 255, 255, 255))
                bbox = draw.textbbox((0, 0), line, font=body_font)
                y += max(0, int(bbox[3] - bbox[1])) + 10

        # Individual dark key-point cards with thin crimson left bar (no bullet dots)
        if point_blocks:
            y += 16
            for blk_idx, blk_lines in enumerate(point_blocks):
                blk_h = _measure_lines(draw, blk_lines, bullet_font, 8)
                box_h = blk_h + card_pad_y * 2
                max_bw = max(
                    int(draw.textbbox((0, 0), ln, font=bullet_font)[2] - draw.textbbox((0, 0), ln, font=bullet_font)[0])
                    for ln in blk_lines
                )
                box_right = min(SLIDE_WIDTH - _SAFE_RIGHT, _SAFE_LEFT + max_bw + card_pad_x * 2 + 6)
                draw.rounded_rectangle(
                    [_SAFE_LEFT, y, box_right, y + box_h],
                    radius=12,
                    fill=(8, 10, 18, 205),
                )
                draw.rounded_rectangle(
                    [_SAFE_LEFT, y + 8, _SAFE_LEFT + 6, y + box_h - 8],
                    radius=3,
                    fill=(*accent, 255),
                )
                ty = y + card_pad_y
                for ln in blk_lines:
                    draw.text((_SAFE_LEFT + card_pad_x, ty), ln, font=bullet_font, fill=(255, 255, 255, 255))
                    bbox = draw.textbbox((0, 0), ln, font=bullet_font)
                    ty += max(0, int(bbox[3] - bbox[1])) + 8
                y += box_h + (card_gap if blk_idx < len(point_blocks) - 1 else 0)

        # Left-aligned channel watermark matching the paragraph block
        draw.text(
            (_SAFE_LEFT, y + 18),
            "@actumangaanime",
            font=wm_font,
            fill=(255, 255, 255, 170),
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
