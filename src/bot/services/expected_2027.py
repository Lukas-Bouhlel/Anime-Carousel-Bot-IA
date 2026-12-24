"""'Attentes 2027 — Les 5 animes à surveiller' fetcher & luxury cinema carousel renderer.

Order: countdown from least anticipated (#5) to most anticipated (#1) for TikTok retention.
Every slide is strictly 1080x1920 PNG with locked safe-zone geometry and centered margins.
"""

from __future__ import annotations

import html
import io
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.anime_sources import (
    ANILIST_GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    _franchise_key,
    fetch_kitsu_poster_url,
)
from bot.services.image_enhancer import enhance_image_bytes
from bot.services.slide_renderer import (
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    _add_subtle_film_grain,
    _draw_tracked_text,
    _load_font,
    _measure_tracked_width,
    _wrap_to_pixel_width,
)

logger = logging.getLogger(__name__)

# Exact measurements from real TikTok 1080x2400 Aperçu AND published Feed screenshots:
# TikTok mounts 1080x1920 at y_screen = y_photo - 132 on BOTH screens!
# Top band (0..390) clears status + "LIVE | Suivis | Pour toi" / "Aperçu" (y_photo <= 365).
# Bottom band (1640..1920) melts into swipe dots (y_photo = 1706) + caption/nav bar.
# Right rail icons start at x_photo = 949 -> x in [155..925] stays cleanly centered & clear.
_ART_TOP_Y: Final[int] = 390
_ART_BOT_Y: Final[int] = 1640
_SAFE_X: Final[int] = 155
_CONTENT_W: Final[int] = SLIDE_WIDTH - 2 * _SAFE_X  # 770 px, dead-center at x=540
_TOP_Y: Final[int] = 430
_PILL_Y: Final[int] = 1190
_TITLE_SLOT_TOP: Final[int] = 1252
_TITLE_SLOT_BOT: Final[int] = 1370
_META_Y: Final[int] = 1388
_PITCH_Y: Final[int] = 1434
_DIVIDER_Y: Final[int] = 1554
_FOOTER_Y: Final[int] = 1574

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_GOLD_TOP: Final[tuple[int, int, int]] = (255, 244, 202)
_GOLD_BOT: Final[tuple[int, int, int]] = (217, 182, 107)
# Single unified vivid red palette matching SWIPE → across pills, meta, dot, line & CTA
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_CRIMSON_TOP: Final[tuple[int, int, int]] = (218, 28, 36)
_CRIMSON_BOT: Final[tuple[int, int, int]] = _VIVID_RED
_META_RED: Final[tuple[int, int, int]] = _VIVID_RED
_CTA_RED: Final[tuple[int, int, int]] = _VIVID_RED
_EMERALD_TOP: Final[tuple[int, int, int]] = (52, 211, 153)
_EMERALD_BOT: Final[tuple[int, int, int]] = (110, 231, 183)
_AMBER_TOP: Final[tuple[int, int, int]] = (245, 197, 66)
_AMBER_BOT: Final[tuple[int, int, int]] = (255, 224, 125)
_TEXT_SOFT: Final[tuple[int, int, int, int]] = (236, 239, 244, 238)
_TEXT_WM: Final[tuple[int, int, int, int]] = (228, 232, 240, 188)
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")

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
_SEASON_FR: Final[dict[str, str]] = {
    "WINTER": "HIVER",
    "SPRING": "PRINTEMPS",
    "SUMMER": "ÉTÉ",
    "FALL": "AUTOMNE",
}

_EXPECTED_2027_QUERY: Final[str] = """
query ($year: Int, $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(
      type: ANIME
      isAdult: false
      seasonYear: $year
      format_in: [TV, MOVIE, ONA]
      status_in: [NOT_YET_RELEASED, RELEASING]
      sort: [POPULARITY_DESC, FAVOURITES_DESC]
    ) {
      title { english romaji }
      format
      season
      seasonYear
      startDate { year month day }
      description(asHtml: false)
      siteUrl
      studios(isMain: true) { nodes { name } }
      trailer { id site }
      coverImage { extraLarge large }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class ExpectedAnime:
    """One verified upcoming anime for the 'Attentes 2027' Top 5 carousel."""

    rank: int
    title: str
    pitch_fr: str
    format_label: str
    date_label: str
    is_official: bool
    studio: str | None
    has_trailer: bool
    source_url: str | None
    image_bytes: bytes


def _clean_short(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = " ".join(_TAG_RE.sub(" ", html.unescape(raw)).split())
    cleaned = re.sub(r"\s+([.,!?;:])", r"\1", cleaned)
    if len(cleaned) > 155:
        cut = cleaned[:154].rsplit(" ", 1)[0].rstrip(".,;: ")
        return f"{cut}…"
    return cleaned


def _format_type_label(fmt_raw: str) -> str:
    upper = fmt_raw.upper().strip()
    if upper == "MOVIE":
        return "FILM"
    return "ANIME"


def _compact_title_fallback(raw_title: str) -> str:
    """Shorten bloated AniList official subtitles to the punchy name anime fans actually use."""
    t = " ".join(raw_title.strip().split())
    if not t:
        return t
    # Common Japanese romaji prefix -> iconic short franchise name
    t = re.sub(r"^Sousou no Frieren\b", "Frieren", t, flags=re.IGNORECASE)
    # Frenchify season suffixes concisely
    t = re.sub(r"\b(\d+)(?:st|nd|rd|th)\s+Season\b", r"Saison \1", t, flags=re.IGNORECASE)
    t = re.sub(r"\bSeason\s+(\d+)\b", r"Saison \1", t, flags=re.IGNORECASE)
    # Long "BASE: Long Subtitle ... Final Exam Arc" -> "BASE FINAL EXAM ARC"
    if len(t) > 36 and ":" in t:
        base, rest = t.split(":", 1)
        base = base.strip()
        words = rest.strip().split()
        if re.search(r"\bArc\b$", rest.strip(), flags=re.IGNORECASE) and len(words) >= 3:
            t = f"{base} {' '.join(words[-3:])}"
        elif len(words) > 4:
            t = f"{base}: {' '.join(words[:3])}"
    # Hard safety cap so titles never crowd the locked slot
    if len(t) > 40:
        t = t[:39].rsplit(" ", 1)[0].rstrip(".,;: -")
    return t


def _format_date_label(sd: dict[str, object], season: str | None, year: int) -> tuple[str, bool]:
    y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
    if isinstance(y, int) and isinstance(m, int) and isinstance(d, int):
        try:
            dt = date(y, m, d)
            return f"{dt.day:02d} {_FR_MONTH_SHORT.get(dt.month, '')} {dt.year}", True
        except ValueError:
            pass
    if isinstance(season, str) and season.upper() in _SEASON_FR:
        return f"{_SEASON_FR[season.upper()]} {year}", False
    if isinstance(m, int) and m in _FR_MONTH_SHORT:
        return f"{_FR_MONTH_SHORT[m]} {year}", False
    return str(year), False


def _load_body_font(size: int, fonts_dir: Path | None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[Path] = []
    if fonts_dir is not None and fonts_dir.is_dir():
        candidates.extend(sorted(fonts_dir.glob("*.ttf")))
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        candidates.append(Path("C:/Windows/Fonts") / name)
        candidates.append(Path("/usr/share/fonts/truetype/dejavu") / name)
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_vertical_gradient(
    width: int,
    height: int,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    alpha: int = 255,
) -> Image.Image:
    strip = Image.new("RGBA", (1, max(1, height)))
    px = strip.load()
    if px is not None:
        denom = max(1, height - 1)
        for y in range(height):
            t = y / denom
            r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
            g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
            b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
            px[0, y] = (r, g, b, alpha)
    return strip.resize((max(1, width), max(1, height)), Image.Resampling.NEAREST)


def _draw_glowing_pill(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    *,
    radius: int,
    glow_alpha: int = 88,
    glow_blur: int = 16,
    border_rgba: tuple[int, int, int, int] | None = (255, 255, 255, 78),
) -> Image.Image:
    x1, y1, x2, y2 = box
    w, h = max(1, x2 - x1), max(1, y2 - y1)

    glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.rounded_rectangle([x1 - 2, y1 + 1, x2 + 2, y2 + 3], radius=radius + 2, fill=(*bot_rgb, glow_alpha))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=glow_blur))
    out = Image.alpha_composite(canvas, glow)

    grad = _make_vertical_gradient(w, h, top_rgb, bot_rgb, alpha=248)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    pill = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    pill.paste(grad, (x1, y1), mask)
    if border_rgba is not None:
        ImageDraw.Draw(pill).rounded_rectangle([x1, y1, x2 - 1, y2 - 1], radius=radius, outline=border_rgba, width=1)
    return Image.alpha_composite(out, pill)


_PROFILE_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def _load_profile_photo_bytes(profile_dir: str | Path | None = None) -> bytes | None:
    """Load the user's account avatar from `data/profile_photo/` (or `data/photo_profile/`)."""
    repo_root = Path(__file__).resolve().parents[3]
    candidates: list[Path] = []
    if profile_dir is not None:
        candidates.append(Path(profile_dir))
    for base in (Path.cwd(), repo_root):
        candidates.append(base / "data" / "profile_photo")
        candidates.append(base / "data" / "photo_profile")
    for folder in candidates:
        if not folder.is_dir():
            continue
        files = sorted(
            p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _PROFILE_IMAGE_EXTS
        )
        if files:
            try:
                return files[0].read_bytes()
            except OSError:
                continue
    return None


def _build_circular_avatar(raw_bytes: bytes, radius: int) -> Image.Image | None:
    """Crop the profile photo into a crisp anti-aliased circular RGBA portrait."""
    size = radius * 2
    try:
        with Image.open(io.BytesIO(raw_bytes)) as raw:
            # Super-sample 4x for silky smooth circular alpha edges
            ss = size * 4
            fit = ImageOps.fit(
                raw.convert("RGB"),
                (ss, ss),
                method=Image.Resampling.LANCZOS,
                centering=(0.48, 0.34),
            )
            mask = Image.new("L", (ss, ss), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, ss - 1, ss - 1], fill=255)
            out = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
            out.paste(fit.convert("RGBA"), (0, 0), mask)
            return out.resize((size, size), Image.Resampling.LANCZOS)
    except OSError:
        return None


def _draw_gold_text_line(
    canvas: Image.Image,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    *,
    anchor: str = "la",
    shadow_offset: int = 4,
) -> Image.Image:
    """Render one crisp headline line filled with a warm champagne-gold vertical gradient."""
    tmp_draw = ImageDraw.Draw(canvas)
    bbox = tmp_draw.textbbox(pos, text, font=font, anchor=anchor)
    x1, y1, x2, y2 = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
    pad = 14
    sx1, sy1 = max(0, x1 - pad), max(0, y1 - pad)
    sx2, sy2 = min(SLIDE_WIDTH, x2 + pad), min(SLIDE_HEIGHT, y2 + pad)

    shadow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.text((pos[0] + shadow_offset, pos[1] + shadow_offset), text, font=font, fill=(0, 0, 0, 210), anchor=anchor)
    # Crop-blur only the text neighborhood for crisp speed
    crop_box = (sx1, sy1, min(SLIDE_WIDTH, sx2 + shadow_offset + 8), min(SLIDE_HEIGHT, sy2 + shadow_offset + 8))
    blurred = shadow.crop(crop_box).filter(ImageFilter.GaussianBlur(radius=4))
    shadow.paste(blurred, crop_box[:2])
    out = Image.alpha_composite(canvas, shadow)

    mask_full = Image.new("L", (SLIDE_WIDTH, SLIDE_HEIGHT), 0)
    ImageDraw.Draw(mask_full).text(pos, text, font=font, fill=255, anchor=anchor)
    mask_crop = mask_full.crop((max(0, x1 - 2), max(0, y1 - 2), min(SLIDE_WIDTH, x2 + 2), min(SLIDE_HEIGHT, y2 + 2)))
    grad = _make_vertical_gradient(mask_crop.width, mask_crop.height, _GOLD_TOP, _GOLD_BOT, alpha=255)
    layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    layer.paste(grad, (max(0, x1 - 2), max(0, y1 - 2)), mask_crop)
    return Image.alpha_composite(out, layer)


def _draw_fading_rule(
    canvas: Image.Image,
    x_start: int,
    x_end: int,
    y: int,
    rgb: tuple[int, int, int],
    *,
    max_alpha: int = 110,
    thickness: int = 2,
    dot: bool = True,
) -> Image.Image:
    if x_end - x_start < 24:
        return canvas
    overlay = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    line_start = x_start
    if dot:
        r = 4
        odraw.ellipse([x_start, y - r, x_start + 2 * r, y + r], fill=(*rgb, min(255, max_alpha + 115)))
        line_start = x_start + 14
    span = max(1, x_end - line_start)
    for x in range(line_start, x_end):
        t = (x - line_start) / span
        a = int(max_alpha * ((1.0 - t) ** 1.35))
        if a > 0:
            odraw.line([(x, y), (x, y + thickness - 1)], fill=(*rgb, a))
    return Image.alpha_composite(canvas, overlay)


def _order_cover_mosaic(items: list[ExpectedAnime]) -> list[ExpectedAnime]:
    """Place the #1 most anticipated anime dead-center on the 5-strip cover mosaic."""
    by_rank = sorted(items, key=lambda x: x.rank)
    if len(by_rank) == 5:
        return [by_rank[3], by_rank[1], by_rank[0], by_rank[2], by_rank[4]]
    return by_rank


async def fetch_expected_2027(
    *,
    year: int = 2027,
    limit: int = 5,
    generator: GeminiCarouselGenerator | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[ExpectedAnime]:
    """Fetch the Top 5 most anticipated anime of `year` in countdown order (#5 → #1)."""
    body = {"query": _EXPECTED_2027_QUERY, "variables": {"year": year, "perPage": 25}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("AniList %s fetch failed: %s", year, exc)
        return []

    seen: set[str] = set()
    picked: list[dict[str, Any]] = []
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        fkey = _franchise_key(title) or title.lower()
        if not title or fkey in seen:
            continue
        cover = entry.get("coverImage") or {}
        img_url = str(cover.get("extraLarge") or cover.get("large") or "").strip()
        if not img_url:
            continue
        seen.add(fkey)
        picked.append({"title": title, "entry": entry, "img_url": img_url})
        if len(picked) >= limit:
            break

    items: list[ExpectedAnime] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        for rank, row in enumerate(picked, start=1):
            entry = row["entry"]
            title = str(row["title"])
            sd = entry.get("startDate") or {}
            season = entry.get("season")
            date_label, is_official = _format_date_label(
                sd if isinstance(sd, dict) else {},
                str(season) if isinstance(season, str) else None,
                year,
            )
            fmt_raw = str(entry.get("format") or "TV").upper()
            fmt_label = _format_type_label(fmt_raw)
            studios = (entry.get("studios") or {}).get("nodes") or []
            studio = (
                str(studios[0]["name"]).strip()
                if isinstance(studios, list) and studios and isinstance(studios[0], dict) and studios[0].get("name")
                else None
            )
            trailer = entry.get("trailer")
            has_trailer = isinstance(trailer, dict) and bool(trailer.get("id"))

            # Prefer clean AniList official key visual (avoid baked Kitsu movie logos) + Real-ESRGAN HD
            img_bytes: bytes | None = None
            candidates = [str(row["img_url"])]
            if fmt_raw != "MOVIE":
                kitsu = await fetch_kitsu_poster_url(title, year=year, http_client=client)
                if kitsu:
                    candidates.append(kitsu)
            for url in candidates:
                try:
                    r = await client.get(url, timeout=15.0)
                    if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                        img_bytes = r.content
                        break
                except httpx.HTTPError:
                    continue
            if img_bytes is None:
                continue
            hd_bytes, _ = await enhance_image_bytes(img_bytes, mode="anime", min_width=1080)

            raw_desc = _clean_short(entry.get("description"))
            display_title = _compact_title_fallback(title)
            pitch = raw_desc or f"L'un des animes les plus attendus de {year}."
            if generator is not None and raw_desc:
                prompt = (
                    "Réponds UNIQUEMENT en JSON valide sans Markdown :\n"
                    '{"short_title": "...", "pitch": "..."}\n'
                    f"- short_title : nom COURT tel que les fans français l'appellent (max 30 caractères, "
                    "retire les longs sous-titres d'arc ; ex: 'MASHLE: MAGIC AND MUSCLES The Tri-Magicathlon Divine Visionary Final Exam Arc' "
                    "-> 'Mashle Final Exam Arc', 'Sousou no Frieren 3rd Season' -> 'Frieren Saison 3').\n"
                    f"- pitch : UNE phrase courte et factuelle en français expliquant pourquoi « {title} » ({year}) "
                    "est attendu (max 105 caractères, texte brut sans HTML, n'invente rien).\n"
                    f"Titre officiel : {title}\nSynopsis : {raw_desc}"
                )
                try:
                    data = await generator._post_json(
                        f"{GEMINI_API_BASE}/{generator._text_model}:generateContent",
                        {
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"},
                        },
                        timeout=20.0,
                    )
                    raw_json = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        st = str(parsed.get("short_title") or "").strip()
                        pf = str(parsed.get("pitch") or "").strip()
                        if st and len(st) <= 36:
                            display_title = st
                        if pf:
                            pitch = pf[:125]
                except (AIGenerationError, httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
                    pass

            items.append(
                ExpectedAnime(
                    rank=rank,
                    title=display_title,
                    pitch_fr=pitch,
                    format_label=fmt_label,
                    date_label=date_label,
                    is_official=is_official,
                    studio=studio,
                    has_trailer=has_trailer,
                    source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
                    image_bytes=hd_bytes,
                )
            )
    # Countdown order: least anticipated (#5) → most anticipated (#1)
    items.sort(key=lambda x: x.rank, reverse=True)
    return items


class Expected2027Renderer:
    """Renders 1 mosaic cover + 5 luxury cinema poster slides (strictly 1080×1920)."""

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

    def _draw_footer(self, canvas: Image.Image, *, cta: str) -> Image.Image:
        overlay = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        # Ultra-subtle low-opacity hairline above footer
        draw.line([(_SAFE_X, _DIVIDER_Y), (_SAFE_X + _CONTENT_W, _DIVIDER_Y)], fill=(255, 255, 255, 28), width=1)
        wm_font = _load_body_font(22, self._fonts_dir)
        cta_font = _load_font(21, "semibold", self._fonts_dir)
        # Lock BOTH handle and SWIPE -> onto the exact same horizontal midline (pixel-exact alignment)
        mid_y = _FOOTER_Y + 12
        wm_bb = draw.textbbox((0, 0), self._handle, font=wm_font)
        wm_y = mid_y - (int(wm_bb[1]) + int(wm_bb[3])) // 2
        draw.text((_SAFE_X, wm_y), self._handle, font=wm_font, fill=_TEXT_WM)

        cta_bb = draw.textbbox((0, 0), cta.replace("→", "A"), font=cta_font)
        cta_y = mid_y - (int(cta_bb[1]) + int(cta_bb[3])) // 2
        cw = _measure_tracked_width(draw, cta, cta_font, tracking=2)
        _draw_tracked_text(
            draw,
            (_SAFE_X + _CONTENT_W - cw, cta_y),
            cta,
            cta_font,
            (*_CTA_RED, 250),
            tracking=2,
            shadow=True,
        )
        return Image.alpha_composite(canvas, overlay)

    def render_cover_bytes(self, items: list[ExpectedAnime], *, year: int = 2027) -> bytes:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        mosaic = _order_cover_mosaic(items)
        cols = max(1, min(5, len(mosaic)))
        col_w = SLIDE_WIDTH // cols
        band_h = _ART_BOT_Y - _ART_TOP_Y
        band_img = Image.new("RGBA", (SLIDE_WIDTH, band_h), (*_BG_OBSIDIAN, 255))
        for idx, item in enumerate(mosaic[:cols]):
            try:
                with Image.open(io.BytesIO(item.image_bytes)) as raw:
                    tw = col_w + (SLIDE_WIDTH - col_w * cols if idx == cols - 1 else 0)
                    tile = ImageOps.fit(
                        raw.convert("RGB"),
                        (tw, band_h),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.25),
                    )
                    tile = ImageEnhance.Color(tile).enhance(1.14)
                    band_img.paste(tile.convert("RGBA"), (idx * col_w, 0))
            except OSError:
                continue

        # Balanced veil + smooth top/bottom obsidian fade into letterbox bands
        veil = Image.new("RGBA", (SLIDE_WIDTH, band_h), (*_BG_OBSIDIAN, 152))
        band_img = Image.alpha_composite(band_img, veil)
        canvas.paste(band_img, (0, _ART_TOP_Y))
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(_ART_TOP_Y, _ART_TOP_Y + 120):
            t = 1.0 - ((y - _ART_TOP_Y) / 120)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * (t**1.35))))
        for y in range(1320, _ART_BOT_Y + 1):
            t = min(1.0, (y - 1320) / (_ART_BOT_Y - 1320))
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * (t**1.2))))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=27, intensity=5)
        )

        # Symmetrical top glass pill + gold TOP badge (locked to exact same _TOP_Y as items)
        tmp_draw = ImageDraw.Draw(canvas)
        kicker_font = _load_font(20, "semibold", self._fonts_dir)
        k_txt = f"CALENDRIER  ·  {year}"
        kw = _measure_tracked_width(tmp_draw, k_txt, kicker_font, tracking=2)
        left_w = kw + 62
        canvas = _draw_glowing_pill(
            canvas,
            (_SAFE_X, _TOP_Y, _SAFE_X + left_w, _TOP_Y + 44),
            (16, 18, 26),
            (10, 11, 18),
            radius=22,
            glow_alpha=55,
            glow_blur=10,
            border_rgba=(255, 255, 255, 58),
        )
        draw = ImageDraw.Draw(canvas)
        draw.ellipse([_SAFE_X + 20, _TOP_Y + 17, _SAFE_X + 30, _TOP_Y + 27], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_X + 42, _TOP_Y + 11),
            k_txt,
            kicker_font,
            (255, 255, 255, 245),
            tracking=2,
            shadow=False,
        )

        top_badge = f"TOP {len(items)}"
        tb_box = draw.textbbox((0, 0), top_badge, font=kicker_font)
        tb_w = int(tb_box[2] - tb_box[0]) + 42
        rx2 = _SAFE_X + _CONTENT_W
        canvas = _draw_glowing_pill(
            canvas,
            (rx2 - tb_w, _TOP_Y, rx2, _TOP_Y + 44),
            _AMBER_TOP,
            _AMBER_BOT,
            radius=22,
            glow_alpha=95,
            glow_blur=14,
            border_rgba=(255, 245, 200, 120),
        )
        ImageDraw.Draw(canvas).text(
            (rx2 - tb_w // 2, _TOP_Y + 22), top_badge, font=kicker_font, fill=(24, 18, 8, 255), anchor="mm"
        )

        # Centered hero stack inside the obsidian-framed mosaic (y=390..1640 -> center ~1015)
        cx = SLIDE_WIDTH // 2
        title_font = _load_font(94, "impact", self._fonts_dir)
        sub_font = _load_font(40, "impact", self._fonts_dir)
        pill_font = _load_font(20, "semibold", self._fonts_dir)
        order_font = _load_body_font(23, self._fonts_dir)

        canvas = _draw_gold_text_line(canvas, (cx, 845), f"ATTENTES {year}", title_font, anchor="mt", shadow_offset=5)
        draw = ImageDraw.Draw(canvas)
        sub_title = f"LES {len(items)} ANIMES À SURVEILLER"
        draw.text((cx + 3, 955), sub_title, font=sub_font, fill=(0, 0, 0, 225), anchor="mt")
        draw.text((cx, 952), sub_title, font=sub_font, fill=(250, 251, 253, 248), anchor="mt")

        badge = f"DU #{len(items)} AU #1  ·  OFFICIELS & ANNONCÉS"
        b_tw = _measure_tracked_width(draw, badge, pill_font, tracking=2)
        bw = b_tw + 48
        canvas = _draw_glowing_pill(
            canvas,
            (cx - bw // 2, 1028, cx + bw // 2, 1078),
            _CRIMSON_TOP,
            _CRIMSON_BOT,
            radius=25,
            glow_alpha=105,
            glow_blur=18,
            border_rgba=(255, 195, 195, 88),
        )
        draw = ImageDraw.Draw(canvas)
        _draw_tracked_text(
            draw,
            (cx - b_tw // 2, 1041),
            badge,
            pill_font,
            (255, 255, 255, 255),
            tracking=2,
            shadow=False,
        )

        hint = "Du moins attendu au plus attendu"
        draw.text((cx, 1110), hint, font=order_font, fill=(236, 239, 244, 210), anchor="mt")

        canvas = self._draw_footer(canvas, cta="SWIPE →")

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_item_bytes(
        self,
        item: ExpectedAnime,
        *,
        slide_index: int,
        total_slides: int,
        year: int = 2027,
    ) -> bytes:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        # Place full-width artwork BELOW the TikTok top bar band (y=390..1580) so no hero/horns get clipped
        art_h = _ART_BOT_Y - _ART_TOP_Y
        try:
            with Image.open(io.BytesIO(item.image_bytes)) as raw:
                hero = ImageOps.fit(
                    raw.convert("RGB"),
                    (SLIDE_WIDTH, art_h),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.22),
                )
                hero = ImageEnhance.Color(hero).enhance(1.13)
                hero = ImageEnhance.Contrast(hero).enhance(1.07)
                canvas.paste(hero.convert("RGBA"), (0, _ART_TOP_Y))
        except OSError:
            pass

        # Smooth feather into top obsidian band (under "Suivis | Pour toi") and bottom obsidian band (dots/caption)
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(_ART_TOP_Y, _ART_TOP_Y + 135):
            t = 1.0 - (y - _ART_TOP_Y) / 135
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * (t**1.35))))
        for y in range(1010, _ART_BOT_Y + 1):
            t = min(1.0, (y - 1010) / 530)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=item.rank * 37, intensity=4)
        )

        # Top glass pill (left) + glowing status badge (right) — locked symmetrically at _TOP_Y
        badge_font = _load_font(20, "semibold", self._fonts_dir)
        tmp_draw = ImageDraw.Draw(canvas)
        left_txt = f"ATTENTES {year}  ·  #{item.rank}"
        lw = _measure_tracked_width(tmp_draw, left_txt, badge_font, tracking=2) + 64
        canvas = _draw_glowing_pill(
            canvas,
            (_SAFE_X, _TOP_Y, _SAFE_X + lw, _TOP_Y + 44),
            (16, 18, 26),
            (10, 11, 18),
            radius=22,
            glow_alpha=58,
            glow_blur=10,
            border_rgba=(255, 255, 255, 58),
        )
        draw = ImageDraw.Draw(canvas)
        draw.ellipse([_SAFE_X + 20, _TOP_Y + 17, _SAFE_X + 30, _TOP_Y + 27], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_X + 42, _TOP_Y + 11),
            left_txt,
            badge_font,
            (255, 255, 255, 248),
            tracking=2,
            shadow=False,
        )

        status_label = "OFFICIEL" if item.is_official else "ANNONCÉ"
        s_top, s_bot = (_EMERALD_TOP, _EMERALD_BOT) if item.is_official else (_AMBER_TOP, _AMBER_BOT)
        s_text_col = (7, 26, 18, 255) if item.is_official else (26, 19, 8, 255)
        s_border = (200, 255, 232, 120) if item.is_official else (255, 244, 196, 130)
        sbox = draw.textbbox((0, 0), status_label, font=badge_font)
        sw = int(sbox[2] - sbox[0]) + 42
        rx2 = _SAFE_X + _CONTENT_W
        canvas = _draw_glowing_pill(
            canvas,
            (rx2 - sw, _TOP_Y, rx2, _TOP_Y + 44),
            s_top,
            s_bot,
            radius=22,
            glow_alpha=95,
            glow_blur=15,
            border_rgba=s_border,
        )
        ImageDraw.Draw(canvas).text(
            (rx2 - sw // 2, _TOP_Y + 22), status_label, font=badge_font, fill=s_text_col, anchor="mm"
        )

        # Subtle translucent rank watermark tucked neatly inside safe box behind title/art
        ghost_font = _load_font(235, "impact", self._fonts_dir)
        ghost = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(ghost).text(
            (_SAFE_X + _CONTENT_W, _META_Y - 355),
            f"{item.rank:02d}",
            font=ghost_font,
            fill=(255, 255, 255, 28),
            anchor="rt",
        )
        canvas = Image.alpha_composite(canvas, ghost)

        # Locked title slot [_TITLE_SLOT_TOP .. _TITLE_SLOT_BOT] inside centered 750px box
        draw = ImageDraw.Draw(canvas)
        title_upper = item.title.upper()
        title_font: ImageFont.FreeTypeFont | ImageFont.ImageFont = _load_font(60, "impact", self._fonts_dir)
        title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)
        # Prefer breaking cleanly right after ':' or before 'SAISON' (avoid orphan '2'/'3')
        if len(title_lines) == 2 and ":" in title_upper:
            left_part, right_part = title_upper.split(":", 1)
            candidate_pair = [f"{left_part.strip()}:", right_part.strip()]
            if all(
                (int(draw.textbbox((0, 0), p, font=title_font)[2]) <= _CONTENT_W)
                for p in candidate_pair
                if p
            ):
                title_lines = [p for p in candidate_pair if p]
        elif len(title_lines) == 2 and len(title_lines[1].strip()) <= 3:
            if " SAISON " in title_upper:
                left_s, right_s = title_upper.rsplit(" SAISON ", 1)
                candidate_s = [left_s.strip(), f"SAISON {right_s.strip()}"]
                if all(
                    (int(draw.textbbox((0, 0), p, font=title_font)[2]) <= _CONTENT_W)
                    for p in candidate_s
                ):
                    title_lines = candidate_s
            else:
                for size in (54, 48, 44):
                    smaller = _load_font(size, "impact", self._fonts_dir)
                    if int(draw.textbbox((0, 0), title_upper, font=smaller)[2]) <= _CONTENT_W:
                        title_font = smaller
                        title_lines = [title_upper]
                        break
        line_gap = 8
        if len(title_lines) > 2:
            for size in (54, 48, 42, 38):
                title_font = _load_font(size, "impact", self._fonts_dir)
                title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)
                if len(title_lines) <= 2:
                    break
            title_lines = title_lines[:2]
        # Measure tight visual ink height so 1-line and 2-line titles sit balanced inside the exact same slot
        line_heights: list[int] = []
        for ln in title_lines:
            bb = draw.textbbox((0, 0), ln, font=title_font)
            line_heights.append(int(bb[3] - bb[1]))
        total_title_h = sum(line_heights) + line_gap * max(0, len(title_lines) - 1)
        slot_h = _TITLE_SLOT_BOT - _TITLE_SLOT_TOP
        # Anchor slightly lower on 1-line titles so gap above stays visually cohesive with the fixed SORTIE pill
        title_start_y = _TITLE_SLOT_TOP + (slot_h - total_title_h) // 2 if len(title_lines) >= 2 else _TITLE_SLOT_TOP + int((slot_h - total_title_h) * 0.65)

        # Glowing vivid-red SORTIE pill FIXED at _PILL_Y on every single slide
        date_font = _load_font(21, "semibold", self._fonts_dir)
        date_txt = f"SORTIE  ·  {item.date_label}"
        dw = _measure_tracked_width(draw, date_txt, date_font, tracking=2) + 44
        canvas = _draw_glowing_pill(
            canvas,
            (_SAFE_X, _PILL_Y, _SAFE_X + dw, _PILL_Y + 46),
            _CRIMSON_TOP,
            _CRIMSON_BOT,
            radius=23,
            glow_alpha=105,
            glow_blur=16,
            border_rgba=(255, 196, 196, 92),
        )
        draw = ImageDraw.Draw(canvas)
        _draw_tracked_text(
            draw,
            (_SAFE_X + 22, _PILL_Y + 12),
            date_txt,
            date_font,
            (255, 255, 255, 255),
            tracking=2,
            shadow=False,
        )

        # Warm champagne-gold title lines rendered inside the locked slot
        cur_y = title_start_y
        for ln, lh in zip(title_lines, line_heights, strict=True):
            bb0 = ImageDraw.Draw(canvas).textbbox((0, 0), ln, font=title_font)
            y_draw = cur_y - int(bb0[1])
            canvas = _draw_gold_text_line(canvas, (_SAFE_X, y_draw), ln, title_font, anchor="la", shadow_offset=4)
            cur_y += lh + line_gap

        # Meta row (ANIME / FILM • STUDIO • TRAILER DISPO) + dot + fading line in SAME vivid red as SWIPE →
        meta_font = _load_font(18, "semibold", self._fonts_dir)
        meta_parts = [item.format_label]
        if item.studio:
            meta_parts.append(item.studio.upper())
        if item.has_trailer:
            meta_parts.append("TRAILER DISPO")
        meta_txt = "  •  ".join(meta_parts)
        draw = ImageDraw.Draw(canvas)
        mw = _measure_tracked_width(draw, meta_txt, meta_font, tracking=2)
        _draw_tracked_text(
            draw,
            (_SAFE_X, _META_Y),
            meta_txt,
            meta_font,
            (*_META_RED, 250),
            tracking=2,
            shadow=True,
        )
        rule_start = _SAFE_X + mw + 14
        canvas = _draw_fading_rule(
            canvas,
            rule_start,
            _SAFE_X + _CONTENT_W,
            _META_Y + 11,
            _META_RED,
            max_alpha=125,
            thickness=2,
            dot=True,
        )

        # Clean editorial body pitch locked at _PITCH_Y (max 2 balanced lines inside 750px box)
        draw = ImageDraw.Draw(canvas)
        body_font = _load_body_font(28, self._fonts_dir)
        all_pitch = _wrap_to_pixel_width(draw, item.pitch_fr, body_font, _CONTENT_W)
        if len(all_pitch) > 2:
            second = all_pitch[1].rstrip(".,;: ")
            while second and draw.textlength(f"{second}…", font=body_font) > _CONTENT_W:
                second = (second.rsplit(" ", 1)[0] if " " in second else second[:-1]).rstrip(".,;: ")
            pitch_lines = [all_pitch[0], f"{second}…"]
        else:
            pitch_lines = all_pitch
        py = _PITCH_Y
        for ln in pitch_lines:
            bbox = draw.textbbox((_SAFE_X, py), ln, font=body_font)
            draw.text((_SAFE_X + 1, py + 2), ln, font=body_font, fill=(0, 0, 0, 175))
            draw.text((_SAFE_X, py), ln, font=body_font, fill=_TEXT_SOFT)
            py = int(bbox[3]) + 10

        # Every anime slide always invites to SWIPE -> (dedicated 'ABONNE-TOI' outro slide follows #1)
        canvas = self._draw_footer(canvas, cta="SWIPE →")

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_outro_bytes(
        self,
        items: list[ExpectedAnime],
        *,
        year: int = 2027,
        kicker: str | None = None,
        profile_photo_bytes: bytes | None = None,
        reason_text: str = "L'actu & les sorties anime chaque semaine",
        question_text: str | None = None,
    ) -> bytes:
        """Render a clean, high-converting 'ABONNE-TOI' closing slide (1080×1920, b=-132px safe)."""
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        band_h = _ART_BOT_Y - _ART_TOP_Y

        # 1. Background: pick ONE hero poster (#1 most anticipated if available), blur + ~75% black veil
        by_rank = sorted(items, key=lambda x: x.rank)
        bg_item = by_rank[0] if by_rank else None
        if bg_item is not None:
            try:
                with Image.open(io.BytesIO(bg_item.image_bytes)) as raw:
                    bg = ImageOps.fit(
                        raw.convert("RGB"),
                        (SLIDE_WIDTH, band_h),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.25),
                    )
                    bg = bg.filter(ImageFilter.GaussianBlur(radius=22))
                    # 75% black veil (alpha 192/255) so typography pops effortlessly
                    bg_rgba = Image.alpha_composite(
                        bg.convert("RGBA"),
                        Image.new("RGBA", (SLIDE_WIDTH, band_h), (0, 0, 0, 192)),
                    )
                    canvas.paste(bg_rgba, (0, _ART_TOP_Y))
            except OSError:
                pass

        # Smooth feather into top (0..390) & bottom (1640..1920) obsidian bands for TikTok b=-132px offset
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(_ART_TOP_Y, _ART_TOP_Y + 140):
            t = 1.0 - (y - _ART_TOP_Y) / 140
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * (t**1.3))))
        for y in range(_ART_BOT_Y - 170, _ART_BOT_Y + 1):
            t = min(1.0, (y - (_ART_BOT_Y - 170)) / 170)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(255 * (t**1.2))))
        canvas = Image.alpha_composite(canvas, vig)

        # Subtle warm radial aura matching profile sunset + gold/red brand
        cx = SLIDE_WIDTH // 2
        glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow)
        gdraw.ellipse([cx - 260, 500, cx + 260, 1020], fill=(*_GOLD_BOT, 38))
        gdraw.ellipse([cx - 320, 840, cx + 320, 1340], fill=(*_VIVID_RED, 34))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=95))
        canvas = Image.alpha_composite(canvas, glow)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=99, intensity=4)
        )

        # 2. Top-to-bottom clear hierarchy inside x in [155..925], y in [460..1500]:
        #    Logo (circular avatar) -> @pseudo -> HUGE ABONNE-TOI -> reason -> specific question
        avatar_bytes = profile_photo_bytes if profile_photo_bytes is not None else _load_profile_photo_bytes()
        ey = 640
        er = 96
        ring_glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        rg = ImageDraw.Draw(ring_glow)
        rg.ellipse([cx - er - 12, ey - er - 12, cx + er + 12, ey + er + 12], outline=(*_VIVID_RED, 160), width=10)
        ring_glow = ring_glow.filter(ImageFilter.GaussianBlur(radius=18))
        canvas = Image.alpha_composite(canvas, ring_glow)

        draw = ImageDraw.Draw(canvas)
        draw.ellipse(
            [cx - er - 7, ey - er - 7, cx + er + 7, ey + er + 7],
            fill=(14, 16, 24, 255),
            outline=(*_GOLD_BOT, 240),
            width=4,
        )
        avatar = _build_circular_avatar(avatar_bytes, er) if avatar_bytes else None
        if avatar is not None:
            canvas.alpha_composite(avatar, dest=(cx - er, ey - er))
        else:
            mono_font = _load_font(76, "impact", self._fonts_dir)
            canvas = _draw_gold_text_line(canvas, (cx, ey), "AM", mono_font, anchor="mm", shadow_offset=3)

        # Pseudo directly below avatar
        draw = ImageDraw.Draw(canvas)
        handle_font = _load_font(30, "semibold", self._fonts_dir)
        draw.text((cx + 2, 770), self._handle, font=handle_font, fill=(0, 0, 0, 210), anchor="mt")
        draw.text((cx, 768), self._handle, font=handle_font, fill=(248, 250, 252, 248), anchor="mt")

        # HUGE "ABONNE-TOI" champagne-gold headline
        head_font = _load_font(124, "impact", self._fonts_dir)
        canvas = _draw_gold_text_line(canvas, (cx, 836), "ABONNE-TOI", head_font, anchor="mt", shadow_offset=6)

        # Reason to follow
        draw = ImageDraw.Draw(canvas)
        reason_font = _load_body_font(30, self._fonts_dir)
        reason_lines = _wrap_to_pixel_width(draw, reason_text, reason_font, _CONTENT_W)[:2]
        ry = 996
        for ln in reason_lines:
            bb = draw.textbbox((cx, ry), ln, font=reason_font, anchor="mt")
            draw.text((cx + 2, ry + 2), ln, font=reason_font, fill=(0, 0, 0, 200), anchor="mt")
            draw.text((cx, ry), ln, font=reason_font, fill=(238, 242, 246, 238), anchor="mt")
            ry = int(bb[3]) + 8

        # Subtle centered symmetric red accent line separating reason from question
        div_y = ry + 38
        div_ov = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ddraw = ImageDraw.Draw(div_ov)
        half_w = 130
        for dx in range(-half_w, half_w + 1):
            a = int(205 * ((1.0 - abs(dx) / half_w) ** 1.35))
            if a > 0:
                ddraw.line([(cx + dx, div_y), (cx + dx, div_y + 2)], fill=(*_VIVID_RED, a))
        canvas = Image.alpha_composite(canvas, div_ov)

        # Clean floating engaging question (no clunky box behind it)
        cd = ImageDraw.Draw(canvas)
        q_text = question_text or f"Et toi, quelles sont tes attentes pour {year} ?"
        k_font = _load_font(20, "semibold", self._fonts_dir)
        k_label = kicker or "DIS-LE EN COMMENTAIRE"
        kw = _measure_tracked_width(cd, k_label, k_font, tracking=3)
        ky = div_y + 42
        _draw_tracked_text(cd, (cx - kw // 2, ky), k_label, k_font, (*_VIVID_RED, 255), tracking=3, shadow=True)

        q_font = _load_font(38, "semibold", self._fonts_dir)
        max_qw = _CONTENT_W - 24
        q_lines = _wrap_to_pixel_width(cd, q_text, q_font, max_qw)[:2]
        # Balance 2-line questions evenly so '2027 ?' isn't stranded alone on line 2
        if len(q_lines) == 2 and len(q_lines[1].split()) <= 2:
            words = q_text.split()
            mid = len(words) // 2
            l1, l2 = " ".join(words[:mid]), " ".join(words[mid:])
            if cd.textlength(l1, font=q_font) <= max_qw and cd.textlength(l2, font=q_font) <= max_qw:
                q_lines = [l1, l2]
        qy = ky + 56
        if len(q_lines) == 1:
            cd.text((cx + 2, qy + 2), q_lines[0], font=q_font, fill=(0, 0, 0, 215), anchor="mt")
            cd.text((cx, qy), q_lines[0], font=q_font, fill=(255, 255, 255, 255), anchor="mt")
            hint_y = qy + 82
        else:
            for ln in q_lines:
                bb = cd.textbbox((cx, qy), ln, font=q_font, anchor="mt")
                cd.text((cx + 2, qy + 2), ln, font=q_font, fill=(0, 0, 0, 215), anchor="mt")
                cd.text((cx, qy), ln, font=q_font, fill=(255, 255, 255, 255), anchor="mt")
                qy = int(bb[3]) + 10
            hint_y = qy + 30

        # Gentle save/like reminder underneath the floating question
        hint_font = _load_body_font(23, self._fonts_dir)
        cd.text((cx + 1, hint_y + 2), "Like & enregistre pour ne rien rater", font=hint_font, fill=(0, 0, 0, 190), anchor="mt")
        cd.text((cx, hint_y), "Like & enregistre pour ne rien rater", font=hint_font, fill=(214, 220, 230, 210), anchor="mt")

        canvas = self._draw_footer(canvas, cta="À TRÈS VITE")
        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_outro_to_file(self, items: list[ExpectedAnime], *, year: int = 2027) -> str:
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        out = self._media_dir / f"attentes_{year}_{tag}_outro.png"
        out.write_bytes(self.render_outro_bytes(items, year=year))
        return str(out)

    def render_pack_to_files(self, items: list[ExpectedAnime], *, year: int = 2027) -> tuple[str, list[str]]:
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        cover_path = self._media_dir / f"attentes_{year}_{tag}_cover.png"
        cover_path.write_bytes(self.render_cover_bytes(items, year=year))
        total = 1 + len(items)
        paths: list[str] = []
        for idx, item in enumerate(items, start=2):
            out = self._media_dir / f"attentes_{year}_{tag}_{item.rank}.png"
            out.write_bytes(self.render_item_bytes(item, slide_index=idx, total_slides=total, year=year))
            paths.append(str(out))
        return str(cover_path), paths
