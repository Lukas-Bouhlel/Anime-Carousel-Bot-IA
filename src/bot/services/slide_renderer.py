"""Poster-grade full-bleed 1080x1920 editorial slide renderer (TikTok & Telegram)."""

from __future__ import annotations

import io
import random
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from bot.models.slide import Category

SLIDE_WIDTH: Final[int] = 1080
SLIDE_HEIGHT: Final[int] = 1920

# Strict TikTok HUD safe margins for text/chrome (artwork bleeds full-screen edge-to-edge)
_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 106
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT  # 900 px
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_BRAND_RED: Final[tuple[int, int, int]] = (239, 68, 68)
_BRAND_RED_BRIGHT: Final[tuple[int, int, int]] = (255, 42, 42)  # Vivid punchy red (no pastel pink)
_ACCENT_COLORS: Final[dict[Category, tuple[int, int, int]]] = {
    Category.TOP_MOIS: (245, 158, 11),
    Category.ACTUS: _BRAND_RED_BRIGHT,
    Category.POWER_LEVEL: _BRAND_RED_BRIGHT,
    Category.ANECDOTE: _BRAND_RED_BRIGHT,
}

_ANECDOTE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*le\s+savais[- ]tu(?:\s+dans|\s+sur|\s+que)?\s+",
    re.IGNORECASE,
)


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

    if style == "impact":
        names = ["impact.ttf", "seguibl.ttf", "ariblk.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "display":
        names = ["seguibli.ttf", "impact.ttf", "ariblk.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "title":
        names = ["seguibl.ttf", "ariblk.ttf", "impact.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
    elif style == "semibold":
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


def _extract_display_headline(raw_title: str, category: Category) -> tuple[str, str]:
    """Split a raw slide title into `(kicker, huge_headline)` for poster drama."""
    cleaned = raw_title.strip()
    if category is Category.ANECDOTE:
        stripped = _ANECDOTE_PREFIX_RE.sub("", cleaned).strip()
        stripped = stripped.rstrip("?!. \u00a0").strip()
        if stripped:
            return "LE SAVAIS-TU ?", stripped.upper()
        return "LE SAVAIS-TU ?", cleaned.rstrip("?!.").upper()
    return category.label.upper(), cleaned.upper()


def _add_subtle_film_grain(width: int, height: int, *, seed: int = 42, intensity: int = 16) -> Image.Image:
    """Create a deterministic low-alpha monochrome film grain overlay for matte poster texture."""
    # Generate at half-res and upscale slightly for authentic soft analog grain
    gw, gh = width // 3, height // 3
    rng = random.Random(seed)
    buf = bytearray(gw * gh)
    for i in range(gw * gh):
        buf[i] = rng.randint(110, 146)
    noise_l = Image.frombytes("L", (gw, gh), bytes(buf)).resize((width, height), Image.Resampling.BILINEAR)
    alpha = Image.new("L", (width, height), intensity)
    return Image.merge("RGBA", (noise_l, noise_l, noise_l, alpha))


def _build_full_bleed_poster(
    image_bytes: bytes | None,
    accent: tuple[int, int, int],
    *,
    art_bottom_y: int,
) -> Image.Image:
    """Compose edge-to-edge cinema artwork melting seamlessly into obsidian."""
    canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))

    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                rgb = raw.convert("RGB")
                # Cover-fit upper hero region at full width (keeps character faces centered & sharp)
                hero_h = art_bottom_y + 120
                # Keep wide/square funny reaction faces centered cleanly, tall portraits near top
                center_y = 0.34 if rgb.width >= rgb.height else 0.20
                hero = ImageOps.fit(
                    rgb,
                    (SLIDE_WIDTH, hero_h),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, center_y),
                )
                hero = ImageEnhance.Color(hero).enhance(1.13)
                hero = ImageEnhance.Contrast(hero).enhance(1.07)
                hero = hero.filter(ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=2))

                # Subtle lower ambient glow bleed using heavily blurred copy of the art
                ambient = ImageOps.fit(
                    rgb,
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.BILINEAR,
                    centering=(0.5, 0.5),
                ).filter(ImageFilter.GaussianBlur(radius=65))
                ambient_wash = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 224))
                canvas = Image.alpha_composite(ambient.convert("RGBA"), ambient_wash)

                # Blend hero artwork smoothly from top into obsidian below art_bottom_y
                hero_rgba = hero.convert("RGBA")
                mask = Image.new("L", (SLIDE_WIDTH, hero_h), 255)
                mdraw = ImageDraw.Draw(mask)
                fade_start = int(hero_h * 0.44)
                span = max(1, hero_h - fade_start)
                for i in range(span):
                    t = i / span
                    # Smoothstep curve for zero harsh banding line
                    smooth = t * t * (3.0 - 2.0 * t)
                    alpha = int(255 * (1.0 - smooth))
                    mdraw.line([(0, fade_start + i), (SLIDE_WIDTH, fade_start + i)], fill=alpha)
                hero_rgba.putalpha(mask)
                canvas.alpha_composite(hero_rgba, dest=(0, 0))
        except OSError:
            pass

    # Subtle top vignette so status/HUD & page pill read effortlessly
    vignette = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    vdraw = ImageDraw.Draw(vignette)
    top_h = 300
    for y in range(top_h):
        t = 1.0 - y / top_h
        vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(155 * (t**1.4))))

    # Deep bottom anchor gradient guaranteeing 100% contrast for typography
    bot_start = int(art_bottom_y * 0.62)
    bot_span = SLIDE_HEIGHT - bot_start
    for i in range(bot_span):
        t = min(1.0, i / max(1, bot_span * 0.52))
        smooth = t * t * (3.0 - 2.0 * t)
        vdraw.line([(0, bot_start + i), (SLIDE_WIDTH, bot_start + i)], fill=(*_BG_OBSIDIAN, int(238 * smooth)))

    # Soft crimson radial atmospheric glow behind the lower-right corner
    glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([-160, art_bottom_y - 220, 560, art_bottom_y + 420], fill=(*accent, 34))
    gdraw.ellipse([700, 1080, 1340, 1740], fill=(*accent, 22))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=95))

    # Subtle razor-thin editorial edge highlight along top side
    canvas = Image.alpha_composite(canvas, vignette)
    canvas = Image.alpha_composite(canvas, glow)
    return canvas


def _wrap_to_pixel_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Word-wrap text strictly by rendered pixel width, gluing French punctuation."""
    normalized = text.replace(" ?", "\u00a0?").replace(" !", "\u00a0!").replace(" :", "\u00a0:")
    words = [w for w in normalized.split(" ") if w]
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


def _measure_block_height(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    line_gap: int,
) -> int:
    """Measure exact rendered height of a wrapped text block using actual bbox descent."""
    if not lines:
        return 0
    total = 0
    for idx, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        total += max(0, int(bbox[3]))
        if idx < len(lines) - 1:
            total += line_gap
    return total


def _measure_tracked_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    tracking: int = 4,
) -> int:
    """Measure exact rendered width of tracked uppercase text."""
    if not text:
        return 0
    x = 0
    for ch in text:
        bbox = draw.textbbox((x, 0), ch, font=font)
        x = int(bbox[2]) + tracking
    return x - tracking


def _draw_tracked_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    tracking: int = 4,
    *,
    shadow: bool = False,
) -> int:
    """Draw uppercase label text with subtle letter-spacing and optional soft shadow."""
    x, y = xy
    for ch in text:
        if shadow:
            draw.text((x + 2, y + 2), ch, font=font, fill=(0, 0, 0, 195))
        draw.text((x, y), ch, font=font, fill=fill)
        bbox = draw.textbbox((x, y), ch, font=font)
        x = int(bbox[2]) + tracking
    return x


class SlideRenderer:
    """Renders poster-grade full-bleed 1080x1920 PNG slides inside TikTok's safe zone."""

    def __init__(
        self,
        *,
        media_dir: str | Path = "data/media",
        fonts_dir: str | Path | None = "assets/fonts",
    ) -> None:
        self._media_dir = Path(media_dir)
        self._fonts_dir = Path(fonts_dir) if fonts_dir is not None else None

    def render_bytes(self, data: SlideRenderInput) -> bytes:
        """Compose a full-bleed editorial poster slide and return PNG bytes."""
        accent = _ACCENT_COLORS[data.category]
        kicker_text, headline_text = _extract_display_headline(data.title, data.category)

        # Load poster-grade typography hierarchy (bigger punchy copy for short Anecdotes)
        is_anecdote = data.category is Category.ANECDOTE
        kicker_font = _load_font(26 if is_anecdote else 23, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        ghost_font = _load_font(260, "display", self._fonts_dir)
        headline_font = _load_font(88 if is_anecdote else 76, "impact", self._fonts_dir)
        body_font = _load_font(46 if is_anecdote else 33, "semibold" if is_anecdote else "body", self._fonts_dir)
        chip_idx_font = _load_font(18, "semibold", self._fonts_dir)
        chip_text_font = _load_font(25, "semibold", self._fonts_dir)
        wm_font = _load_font(26 if is_anecdote else 24, "semibold", self._fonts_dir)

        # Dummy draw for pixel-accurate layout measurements
        probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

        # Adapt headline font size so short titles hit hard & long ones fit on <= 2 crisp lines
        headline_lines = _wrap_to_pixel_width(probe_draw, headline_text, headline_font, _CONTENT_W)
        if len(headline_lines) > 1:
            headline_font = _load_font(76 if is_anecdote else 66, "impact", self._fonts_dir)
            headline_lines = _wrap_to_pixel_width(probe_draw, headline_text, headline_font, _CONTENT_W)
        if len(headline_lines) > 2:
            headline_font = _load_font(62 if is_anecdote else 54, "impact", self._fonts_dir)
            headline_lines = _wrap_to_pixel_width(probe_draw, headline_text, headline_font, _CONTENT_W)[:2]

        # Anecdotes: flush-left paragraph without the side rail for cleaner, wider lines
        body_x = _SAFE_LEFT if is_anecdote else _SAFE_LEFT + 28
        body_max_w = _CONTENT_W if is_anecdote else _CONTENT_W - 28
        desc_lines = _wrap_to_pixel_width(probe_draw, data.description.strip(), body_font, body_max_w)

        # No bullet points on Anecdotes -> bigger text, cleaner poster & faster TikTok reading
        points = [] if is_anecdote else [p.strip() for p in data.key_points[:2] if p.strip()]
        col_gap = 36
        col_w = (_CONTENT_W - col_gap) // 2 if len(points) == 2 else _CONTENT_W
        wrapped_points = [
            _wrap_to_pixel_width(probe_draw, pt, chip_text_font, col_w)
            for pt in points
        ]

        # Measure bottom-anchored editorial stack inside TikTok safe zone
        kicker_h = 34
        body_line_gap = 14 if is_anecdote else 11
        headline_h = _measure_block_height(probe_draw, headline_lines, headline_font, 8)
        desc_h = _measure_block_height(probe_draw, desc_lines, body_font, body_line_gap)
        pts_max_h = max(
            (_measure_block_height(probe_draw, wp, chip_text_font, 7) + 28 for wp in wrapped_points),
            default=0,
        )
        footer_h = 54

        stack_h = (
            kicker_h
            + 14
            + headline_h
            + 26
            + (desc_h + 30 if desc_lines else 0)
            + (pts_max_h + 26 if wrapped_points else 0)
            + footer_h
        )
        stack_top = max(_SAFE_TOP + 340, _SAFE_BOTTOM - stack_h)
        art_bottom_y = stack_top + 110

        # Build full-bleed atmospheric poster background + subtle analog film grain
        canvas = _build_full_bleed_poster(data.image_bytes, accent, art_bottom_y=art_bottom_y)
        grain = _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=data.index * 97 + 13, intensity=6)
        canvas = Image.alpha_composite(canvas, grain)
        draw = ImageDraw.Draw(canvas)

        # Top hairline chrome (strictly inside safe zone y=_SAFE_TOP)
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 10, _SAFE_TOP + 23], fill=(*accent, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 22, _SAFE_TOP + 4),
            "ANIME FACTS",
            kicker_font,
            (255, 255, 255, 225),
            tracking=3,
            shadow=True,
        )

        page_text = f"{data.index:02d} / {data.total:02d}"
        pbox = draw.textbbox((0, 0), page_text, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(12, 14, 22, 175),
            outline=(255, 255, 255, 75),
            width=1,
        )
        draw.text(
            (px2 - pw // 2, _SAFE_TOP + 17),
            page_text,
            font=pill_font,
            fill=(255, 255, 255, 245),
            anchor="mm",
        )

        # Oversized translucent editorial watermark number behind the text stack ("01")
        ghost_layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(ghost_layer)
        gdraw.text(
            (SLIDE_WIDTH - _SAFE_RIGHT + 14, stack_top - 64),
            f"{data.index:02d}",
            font=ghost_font,
            fill=(255, 255, 255, 18),
            anchor="rt",
        )
        canvas = Image.alpha_composite(canvas, ghost_layer)
        draw = ImageDraw.Draw(canvas)

        y = stack_top

        # 1. Tracked crimson kicker with glowing dot + soft shadow for bright-art legibility
        draw.ellipse([_SAFE_LEFT, y + 10, _SAFE_LEFT + 11, y + 21], fill=(*_BRAND_RED_BRIGHT, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, y),
            kicker_text,
            kicker_font,
            (*_BRAND_RED_BRIGHT, 255),
            tracking=4,
            shadow=True,
        )
        y += kicker_h + 14

        # 2. MASSIVE uppercase condensed headline with crisp cinema shadow
        for line in headline_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=headline_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=headline_font, fill=(0, 0, 0, 210))
            draw.text((_SAFE_LEFT, y), line, font=headline_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        # Sleek gradient-feel crimson accent rule
        y += 8
        draw.rounded_rectangle([_SAFE_LEFT, y, _SAFE_LEFT + 110, y + 6], radius=3, fill=(*accent, 255))
        y += 26

        # 3. Clean editorial paragraph (no left red rail on Anecdotes)
        if desc_lines:
            rail_top = y + 4
            dy = y
            for line in desc_lines:
                bbox = draw.textbbox((body_x, dy), line, font=body_font)
                draw.text((body_x + 3, dy + 3), line, font=body_font, fill=(0, 0, 0, 195))
                draw.text((body_x, dy), line, font=body_font, fill=(255, 255, 255, 255) if is_anecdote else (244, 246, 250, 255))
                dy = int(bbox[3]) + body_line_gap
            rail_bottom = dy - body_line_gap
            if not is_anecdote:
                draw.rounded_rectangle(
                    [_SAFE_LEFT, rail_top, _SAFE_LEFT + 5, rail_bottom],
                    radius=3,
                    fill=(*accent, 255),
                )
            y = rail_bottom + 34

        # 4. Minimal 2-column hairline takeaway strip (magazine style, ZERO heavy boxes!)
        if wrapped_points:
            draw.line(
                [(_SAFE_LEFT, y), (_SAFE_LEFT + _CONTENT_W, y)],
                fill=(255, 255, 255, 42),
                width=1,
            )
            y += 18
            col_top = y
            for col_idx, wp_lines in enumerate(wrapped_points):
                cx = _SAFE_LEFT + col_idx * (col_w + col_gap)
                if col_idx == 1:
                    # Thin vertical divider between the 2 takeaways
                    div_x = _SAFE_LEFT + col_w + col_gap // 2
                    draw.line(
                        [(div_x, col_top + 2), (div_x, col_top + pts_max_h - 6)],
                        fill=(255, 255, 255, 42),
                        width=1,
                    )
                _draw_tracked_text(
                    draw,
                    (cx, col_top),
                    f"FAIT 0{col_idx + 1}",
                    chip_idx_font,
                    (*_BRAND_RED_BRIGHT, 240),
                    tracking=3,
                )
                ty = col_top + 26
                for ln in wp_lines:
                    bbox = draw.textbbox((cx, ty), ln, font=chip_text_font)
                    draw.text((cx, ty), ln, font=chip_text_font, fill=(255, 255, 255, 248))
                    ty = int(bbox[3]) + 7
            y = col_top + pts_max_h + 22

        # 5. Clean hairline footer with vivid red right-aligned SWIPE / ABONNE-TOI CTA
        draw.line(
            [(_SAFE_LEFT, y), (_SAFE_LEFT + _CONTENT_W, y)],
            fill=(255, 255, 255, 50),
            width=1,
        )
        fy = y + 18
        draw.text((_SAFE_LEFT, fy), "@actumangaanime", font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta_text = "SWIPE →" if data.index < data.total else "ABONNE-TOI"
        cta_w = _measure_tracked_width(draw, cta_text, wm_font, tracking=2)
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + _CONTENT_W - cta_w, fy),
            cta_text,
            wm_font,
            (*_BRAND_RED_BRIGHT, 255),
            tracking=2,
            shadow=True,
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
