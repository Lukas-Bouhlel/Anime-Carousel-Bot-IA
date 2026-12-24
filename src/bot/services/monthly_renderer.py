"""Modern 3-column edge-to-edge anime releases renderer (1080x1920, 6 rows/slide)."""

from __future__ import annotations

import io
import textwrap
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

from bot.services.monthly_releases import ReleaseEntry
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH

_FR_MONTHS: Final[dict[int, str]] = {
    1: "JANVIER",
    2: "FÉVRIER",
    3: "MARS",
    4: "AVRIL",
    5: "MAI",
    6: "JUIN",
    7: "JUILLET",
    8: "AOÛT",
    9: "SEPTEMBRE",
    10: "OCTOBRE",
    11: "NOVEMBRE",
    12: "DÉCEMBRE",
}

_FR_MONTH_SHORT: Final[dict[int, str]] = {
    1: "JANV.",
    2: "FÉVR.",
    3: "MARS",
    4: "AVR.",
    5: "MAI",
    6: "JUIN",
    7: "JUIL.",
    8: "AOÛT",
    9: "SEPT.",
    10: "OCT.",
    11: "NOV.",
    12: "DÉC.",
}

_ACCENT_CYAN: Final[tuple[int, int, int]] = (239, 68, 68)  # Crimson red primary accent
_ACCENT_VIOLET: Final[tuple[int, int, int]] = (153, 27, 27)  # Deep red secondary accent
_ACCENT_AMBER: Final[tuple[int, int, int]] = (251, 191, 36)
_ACCENT_GREEN: Final[tuple[int, int, int]] = (52, 211, 153)


def _load_styled_font(
    size: int,
    style: str,
    fonts_dir: Path | None = None,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load anime/manga-inspired bold condensed or slanted display fonts."""
    candidates: list[Path] = []
    if fonts_dir is not None and fonts_dir.is_dir():
        candidates.extend(sorted(fonts_dir.glob("*.ttf")))

    if style == "title":
        names = ["impact.ttf", "seguibl.ttf", "ariblk.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "date":
        names = ["seguibli.ttf", "arialbi.ttf", "impact.ttf", "ariblk.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "badge":
        names = ["ariblk.ttf", "segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
    else:
        names = ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]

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


def _extract_dominant_tint(image_bytes: bytes | None, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Compute a rich darkened atmospheric tint from the anime artwork."""
    if not image_bytes:
        return fallback
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((48, 48))
            mean = ImageStat.Stat(rgb).mean
            r = max(14, min(72, int(mean[0] * 0.42)))
            g = max(16, min(68, int(mean[1] * 0.40)))
            b = max(24, min(88, int(mean[2] * 0.48)))
            return (r, g, b)
    except OSError:
        return fallback


def _render_feathered_center_art(
    image_bytes: bytes | None,
    width: int,
    height: int,
) -> Image.Image | None:
    """Fit anime artwork into the center column and feather BOTH edges smoothly."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.22),
            ).convert("RGBA")
    except OSError:
        return None

    mask = Image.new("L", (width, height), 255)
    mdraw = ImageDraw.Draw(mask)
    feather = int(width * 0.24)
    for x in range(feather):
        alpha = int(255 * ((x / max(1, feather)) ** 1.35))
        mdraw.line([(x, 0), (x, height)], fill=alpha)
        mdraw.line([(width - 1 - x, 0), (width - 1 - x, height)], fill=alpha)
    fitted.putalpha(mask)
    return fitted


def _draw_shadow_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int] = (255, 255, 255, 255),
    anchor: str | None = None,
) -> None:
    x, y = xy
    draw.text((x + 3, y + 3), text, font=font, fill=(0, 0, 0, 200), anchor=anchor)
    draw.text(xy, text, font=font, fill=fill, anchor=anchor)


def _draw_decorative_header(canvas: Image.Image, header_y: int, header_h: int) -> None:
    """Draw subtle anime-inspired gradient and diagonal speedlines behind the header."""
    overlay = Image.new("RGBA", (SLIDE_WIDTH, header_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Smooth obsidian-to-crimson background gradient
    for y in range(header_h):
        t = y / max(1, header_h - 1)
        r = int(18 + 38 * t)
        g = int(10 + 4 * t)
        b = int(14 + 6 * t)
        odraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(r, g, b, 255))

    # Diagonal translucent accent streaks (right side behind page pill)
    stripes = [
        (560, 740, (*_ACCENT_VIOLET, 26)),
        (680, 880, (*_ACCENT_CYAN, 28)),
        (820, 1020, (*_ACCENT_VIOLET, 22)),
    ]
    for x1, x2, color in stripes:
        poly = [(x1, header_h), (x2, header_h), (x2 + 130, 0), (x1 + 130, 0)]
        odraw.polygon(poly, fill=color)

    # Thin glowing accent line along bottom edge of header
    odraw.line([(0, header_h - 3), (SLIDE_WIDTH, header_h - 3)], fill=(*_ACCENT_CYAN, 175), width=3)
    canvas.alpha_composite(overlay, dest=(0, header_y))


def _draw_banner_row(
    canvas: Image.Image,
    entry: ReleaseEntry,
    *,
    y: int,
    height: int,
    title_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    badge_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    studio_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    date_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    note_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> None:
    """Render one edge-to-edge 3-column banner: [Title + Pill | Clear Art | Studio/Date/Season+Trailer]."""
    fallback_tint = (42, 14, 18) if entry.is_official else (44, 24, 12)
    tint = _extract_dominant_tint(entry.image_bytes, fallback_tint)

    banner = Image.new("RGBA", (SLIDE_WIDTH, height), (*tint, 255))
    bdraw = ImageDraw.Draw(banner)

    for row_y in range(height):
        shift = int(10 * (1 - abs((row_y / max(1, height - 1)) - 0.5) * 2))
        bdraw.line(
            [(0, row_y), (SLIDE_WIDTH, row_y)],
            fill=(min(255, tint[0] + shift), min(255, tint[1] + shift), min(255, tint[2] + shift), 255),
        )

    # CENTER COLUMN: completely unobstructed, bright anime artwork
    art_w = 390
    art_x = 290
    art = _render_feathered_center_art(entry.image_bytes, art_w, height)
    if art is not None:
        banner.alpha_composite(art, dest=(art_x, 0))
    bdraw = ImageDraw.Draw(banner)

    # Subtle bottom separator line
    bdraw.line([(0, height - 2), (SLIDE_WIDTH, height - 2)], fill=(255, 255, 255, 38), width=2)

    # LEFT COLUMN: Title + ONLY OFFICIEL/LEAK pill, vertically centered inside safe margin
    left_x = 68
    upper_title = entry.title.strip().upper()
    title_lines = textwrap.wrap(upper_title, width=12)[:3]
    if len(title_lines) == 3 and len(upper_title) > 36:
        title_lines[-1] = title_lines[-1].rstrip(".,;: ") + "…"

    line_step = 42
    pill_h = 28
    block_h = len(title_lines) * line_step + 12 + pill_h
    ty = (height - block_h) // 2
    for line in title_lines:
        _draw_shadow_text(bdraw, (left_x, ty), line, font=title_font)
        ty += line_step

    pill_y = ty + 6
    pill_text = "OFFICIEL" if entry.is_official else "LEAK"
    pill_color = (*_ACCENT_GREEN, 245) if entry.is_official else (*_ACCENT_AMBER, 245)
    pbox = bdraw.textbbox((0, 0), pill_text, font=badge_font)
    pw = int(pbox[2] - pbox[0]) + 24
    bdraw.rounded_rectangle([left_x, pill_y, left_x + pw, pill_y + pill_h], radius=10, fill=pill_color)
    bdraw.text((left_x + pw // 2, pill_y + pill_h // 2), pill_text, font=badge_font, fill=(10, 14, 22, 255), anchor="mm")

    # RIGHT COLUMN: shifted clear of TikTok's right-side action buttons (x <= 920; icons start at 949)
    right_cx = 795
    if entry.studio:
        studio_label = entry.studio.strip().upper()[:16]
        _draw_shadow_text(
            bdraw,
            (right_cx, height // 2 - 64),
            studio_label,
            font=studio_font,
            fill=(*_ACCENT_CYAN, 255),
            anchor="mm",
        )

    if entry.release_date is not None:
        date_text = f"{entry.release_date.day:02d} {_FR_MONTH_SHORT.get(entry.release_date.month, '')}"
        date_color = (255, 255, 255, 255) if entry.is_official else (*_ACCENT_AMBER, 255)
    else:
        date_text = "À VENIR"
        date_color = (*_ACCENT_AMBER, 255)

    _draw_shadow_text(bdraw, (right_cx, height // 2 - 8), date_text, font=date_font, fill=date_color, anchor="mm")

    season_txt = entry.season_label.capitalize()
    detail_txt = f"{season_txt} • Trailer dispo" if entry.has_trailer else season_txt
    _draw_shadow_text(
        bdraw,
        (right_cx, height // 2 + 44),
        detail_txt,
        font=note_font,
        fill=(235, 240, 252, 255),
        anchor="mm",
    )

    canvas.alpha_composite(banner, dest=(0, y))


class MonthlySlideRenderer:
    """Renders edge-to-edge 3-column 1080x1920 PNG slides (6 anime banners/page)."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
        handle: str = "@actumangaanime",
    ) -> None:
        self._media_dir = Path(media_dir)
        self._fonts_dir = Path(fonts_dir) if fonts_dir is not None else None
        self._handle = handle

    def render_page_bytes(
        self,
        entries: Sequence[ReleaseEntry],
        *,
        year: int,
        month: int,
        page_index: int,
        total_pages: int,
    ) -> bytes:
        """Render one page of up to 4 edge-to-edge anime banners as 1080x1920 PNG bytes."""
        # Pure obsidian top band (0..400) & bottom band (1612..1920) calibrated to TikTok's -132px feed offset
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (7, 8, 13, 255))
        visible = list(entries[:4])
        # Clears top tabs (0..365), right rail (x>=949), and bottom swipe dots (1706+)
        header_h = 156
        banner_h = 264
        block_top = 400

        _draw_decorative_header(canvas, block_top, header_h)
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_styled_font(23, "badge", self._fonts_dir)
        header_font = _load_styled_font(56, "date", self._fonts_dir)
        pill_font = _load_styled_font(28, "date", self._fonts_dir)
        title_font = _load_styled_font(36, "title", self._fonts_dir)
        badge_font = _load_styled_font(18, "badge", self._fonts_dir)
        studio_font = _load_styled_font(19, "badge", self._fonts_dir)
        date_font = _load_styled_font(48, "date", self._fonts_dir)
        note_font = _load_styled_font(19, "sub", self._fonts_dir)
        watermark_font = _load_styled_font(25, "sub", self._fonts_dir)

        _draw_shadow_text(draw, (68, block_top + 34), "ACTUS ANIME DU MOIS", font=kicker_font, fill=(*_ACCENT_CYAN, 255))
        month_title = f"{_FR_MONTHS.get(month, str(month))} {year}"
        _draw_shadow_text(draw, (68, block_top + 64), month_title, font=header_font)

        page_label = f"{page_index}/{total_pages}"
        pbox = draw.textbbox((0, 0), page_label, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 40
        pill_right = SLIDE_WIDTH - 160  # 920 px -> 29px clear left of TikTok right-side buttons (949)
        draw.rounded_rectangle(
            [pill_right - pw, block_top + 70, pill_right, block_top + 126],
            radius=18,
            fill=(32, 12, 16, 235),
            outline=(*_ACCENT_CYAN, 220),
            width=2,
        )
        draw.text(
            (pill_right - pw // 2, block_top + 98),
            page_label,
            font=pill_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )

        # Header + 4 banners tightly stacked as one centered block
        banners_start_y = block_top + header_h
        for idx, entry in enumerate(visible):
            _draw_banner_row(
                canvas,
                entry,
                y=banners_start_y + idx * banner_h,
                height=banner_h,
                title_font=title_font,
                badge_font=badge_font,
                studio_font=studio_font,
                date_font=date_font,
                note_font=note_font,
            )

        # Subtle transparent watermark directly on the bottom edge of the last banner
        block_bottom = banners_start_y + len(visible) * banner_h
        wm_layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        wm_draw = ImageDraw.Draw(wm_layer)
        wm_draw.text(
            (SLIDE_WIDTH // 2 + 2, block_bottom - 18),
            self._handle,
            font=watermark_font,
            fill=(0, 0, 0, 95),
            anchor="mb",
        )
        wm_draw.text(
            (SLIDE_WIDTH // 2, block_bottom - 20),
            self._handle,
            font=watermark_font,
            fill=(255, 255, 255, 130),
            anchor="mb",
        )
        canvas = Image.alpha_composite(canvas, wm_layer)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_page_to_file(
        self,
        entries: Sequence[ReleaseEntry],
        *,
        year: int,
        month: int,
        page_index: int,
        total_pages: int,
    ) -> str:
        """Render one monthly page and save it as PNG under `media_dir`."""
        png_bytes = self.render_page_bytes(
            entries,
            year=year,
            month=month,
            page_index=page_index,
            total_pages=total_pages,
        )
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"monthly_{year}{month:02d}_p{page_index}_{uuid.uuid4().hex[:6]}.png"
        out_path.write_bytes(png_bytes)
        return str(out_path)
