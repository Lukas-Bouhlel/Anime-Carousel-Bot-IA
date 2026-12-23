"""Modern 1080x1920 vertical renderer for monthly anime releases (6 cards per slide)."""

from __future__ import annotations

import io
import textwrap
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont, ImageOps

from bot.services.monthly_releases import ReleaseEntry
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH, _load_font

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
    1: "JAN",
    2: "FÉV",
    3: "MAR",
    4: "AVR",
    5: "MAI",
    6: "JUIN",
    7: "JUIL",
    8: "AOÛ",
    9: "SEP",
    10: "OCT",
    11: "NOV",
    12: "DÉC",
}

_BG_TOP: Final[tuple[int, int, int]] = (12, 16, 28)
_BG_BOTTOM: Final[tuple[int, int, int]] = (18, 12, 34)
_ACCENT_CYAN: Final[tuple[int, int, int]] = (56, 189, 248)
_ACCENT_AMBER: Final[tuple[int, int, int]] = (251, 191, 36)
_CARD_BG: Final[tuple[int, int, int, int]] = (20, 26, 44, 245)


def _create_backdrop() -> Image.Image:
    bg = Image.new("RGB", (SLIDE_WIDTH, SLIDE_HEIGHT), _BG_TOP)
    draw = ImageDraw.Draw(bg)
    for y in range(SLIDE_HEIGHT):
        t = y / SLIDE_HEIGHT
        r = int(_BG_TOP[0] + (_BG_BOTTOM[0] - _BG_TOP[0]) * t)
        g = int(_BG_TOP[1] + (_BG_BOTTOM[1] - _BG_TOP[1]) * t)
        b = int(_BG_TOP[2] + (_BG_BOTTOM[2] - _BG_TOP[2]) * t)
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(r, g, b))
    return bg.convert("RGBA")


def _render_card_artwork(image_bytes: bytes | None, width: int, height: int) -> Image.Image | None:
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.25),
            ).convert("RGBA")
    except OSError:
        return None

    # Smooth left-to-right fade so art blends seamlessly into dark card
    mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(mask)
    for x in range(width):
        t = x / max(1, width - 1)
        alpha = int(235 * (t**0.85))
        mask_draw.line([(x, 0), (x, height)], fill=alpha)
    fitted.putalpha(mask)
    return fitted


def _draw_release_card(
    canvas: Image.Image,
    entry: ReleaseEntry,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    title_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    badge_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    day_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    meta_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> None:
    card = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(card)

    border_col = (*_ACCENT_CYAN, 120) if entry.is_official else (*_ACCENT_AMBER, 160)
    cdraw.rounded_rectangle(
        [0, 0, width - 1, height - 1],
        radius=24,
        fill=_CARD_BG,
        outline=border_col,
        width=2,
    )

    # Rounded clipping mask for the artwork on the right side
    art_w = int(width * 0.54)
    art = _render_card_artwork(entry.image_bytes, art_w, height)
    if art is not None:
        clip = Image.new("L", (width, height), 0)
        ImageDraw.Draw(clip).rounded_rectangle([0, 0, width - 1, height - 1], radius=24, fill=255)
        art_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        art_layer.paste(art, (width - art_w, 0), art)
        art_layer.putalpha(
            Image.composite(
                art_layer.getchannel("A"),
                Image.new("L", (width, height), 0),
                clip,
            )
        )
        card = Image.alpha_composite(card, art_layer)
        cdraw = ImageDraw.Draw(card)

    # Subtle right dark panel for crisp date legibility
    date_w = 158
    cdraw.rounded_rectangle(
        [width - date_w - 14, 14, width - 14, height - 14],
        radius=18,
        fill=(10, 14, 24, 210),
        outline=(255, 255, 255, 45),
        width=1,
    )

    # Left vertical accent bar
    bar_col = (*_ACCENT_CYAN, 255) if entry.is_official else (*_ACCENT_AMBER, 255)
    cdraw.rounded_rectangle([14, 28, 22, height - 28], radius=4, fill=bar_col)

    # Title (max 2 lines)
    text_x = 40
    lines = textwrap.wrap(entry.title.strip(), width=26)[:2]
    ty = 34 if len(lines) == 2 else 54
    for line in lines:
        cdraw.text((text_x, ty), line, font=title_font, fill=(255, 255, 255, 255))
        bbox = cdraw.textbbox((0, 0), line, font=title_font)
        ty += max(0, int(bbox[3] - bbox[1])) + 8

    # Season badge + Official/Leak pill
    badge_y = height - 62
    season_text = entry.season_label.upper()
    sbox = cdraw.textbbox((0, 0), season_text, font=badge_font)
    sw = int(sbox[2] - sbox[0]) + 28
    cdraw.rounded_rectangle([text_x, badge_y, text_x + sw, badge_y + 38], radius=12, fill=(*_ACCENT_CYAN, 235))
    cdraw.text((text_x + 14, badge_y + 7), season_text, font=badge_font, fill=(10, 14, 24, 255))

    status_text = "OFFICIEL" if entry.is_official else "LEAK"
    status_bg = (34, 197, 94, 235) if entry.is_official else (*_ACCENT_AMBER, 240)
    st_x = text_x + sw + 12
    st_box = cdraw.textbbox((0, 0), status_text, font=badge_font)
    st_w = int(st_box[2] - st_box[0]) + 26
    cdraw.rounded_rectangle([st_x, badge_y, st_x + st_w, badge_y + 38], radius=12, fill=status_bg)
    cdraw.text((st_x + 13, badge_y + 7), status_text, font=badge_font, fill=(10, 14, 24, 255))

    # Right-side date block
    dx_center = width - date_w // 2 - 14
    if entry.release_date is not None:
        day_str = f"{entry.release_date.day:02d}"
        month_str = _FR_MONTH_SHORT.get(entry.release_date.month, "")
        year_str = str(entry.release_date.year)
        cdraw.text((dx_center, 44), day_str, font=day_font, fill=(255, 255, 255, 255), anchor="mt")
        cdraw.text((dx_center, 118), month_str, font=meta_font, fill=(*_ACCENT_CYAN, 255), anchor="mt")
        cdraw.text((dx_center, 152), year_str, font=meta_font, fill=(205, 213, 228, 255), anchor="mt")
    else:
        cdraw.text((dx_center, 82), "À", font=meta_font, fill=(*_ACCENT_AMBER, 255), anchor="mt")
        cdraw.text((dx_center, 118), "VENIR", font=meta_font, fill=(*_ACCENT_AMBER, 255), anchor="mt")

    canvas.alpha_composite(card, dest=(x, y))


class MonthlySlideRenderer:
    """Renders sleek 1080x1920 PNG slides containing up to 6 anime releases per page."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
        handle: str = "@actu.manga.key",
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
        """Render one page of up to 6 anime release rows as PNG bytes."""
        canvas = _create_backdrop()
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(28, bold=True, fonts_dir=self._fonts_dir)
        header_font = _load_font(62, bold=True, fonts_dir=self._fonts_dir)
        pill_font = _load_font(32, bold=True, fonts_dir=self._fonts_dir)
        title_font = _load_font(36, bold=True, fonts_dir=self._fonts_dir)
        badge_font = _load_font(21, bold=True, fonts_dir=self._fonts_dir)
        day_font = _load_font(56, bold=True, fonts_dir=self._fonts_dir)
        meta_font = _load_font(26, bold=True, fonts_dir=self._fonts_dir)
        footer_font = _load_font(26, bold=False, fonts_dir=self._fonts_dir)

        margin_x = 46
        # Header
        draw.text((margin_x, 56), "ACTUS & SORTIES ANIME", font=kicker_font, fill=(*_ACCENT_CYAN, 255))
        month_title = f"{_FR_MONTHS.get(month, str(month))} {year}"
        draw.text((margin_x, 92), month_title, font=header_font, fill=(255, 255, 255, 255))

        page_label = f"{page_index}/{total_pages}"
        pbox = draw.textbbox((0, 0), page_label, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 44
        px2 = SLIDE_WIDTH - margin_x
        draw.rounded_rectangle(
            [px2 - pw, 86, px2, 146],
            radius=22,
            fill=(24, 32, 54, 240),
            outline=(*_ACCENT_CYAN, 180),
            width=2,
        )
        draw.text((px2 - pw // 2, 100), page_label, font=pill_font, fill=(255, 255, 255, 255), anchor="mt")

        # 6 stacked cards
        card_w = SLIDE_WIDTH - margin_x * 2
        card_h = 228
        gap_y = 22
        start_y = 198
        for idx, entry in enumerate(entries[:6]):
            cy = start_y + idx * (card_h + gap_y)
            _draw_release_card(
                canvas,
                entry,
                x=margin_x,
                y=cy,
                width=card_w,
                height=card_h,
                title_font=title_font,
                badge_font=badge_font,
                day_font=day_font,
                meta_font=meta_font,
            )

        # Footer
        draw.text(
            (SLIDE_WIDTH // 2, 1790),
            f"{self._handle}  •  Swipe pour la suite →",
            font=footer_font,
            fill=(190, 200, 222, 230),
            anchor="mt",
        )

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
