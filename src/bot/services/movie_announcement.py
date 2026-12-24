"""Anime movie announcement fetcher (AniList MOVIE) and 2-slide poster renderer."""

from __future__ import annotations

import html
import io
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.anime_sources import ANILIST_GRAPHQL_URL, MAX_IMAGE_BYTES, fetch_kitsu_poster_url
from bot.services.image_enhancer import enhance_image_bytes
from bot.services.slide_renderer import (
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    _add_subtle_film_grain,
    _draw_tracked_text,
    _load_font,
    _measure_block_height,
    _measure_tracked_width,
    _wrap_to_pixel_width,
)

logger = logging.getLogger(__name__)

_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 106
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_BRAND_RED: Final[tuple[int, int, int]] = (239, 68, 68)
_BRAND_RED_BRIGHT: Final[tuple[int, int, int]] = (248, 113, 113)
_ACCENT_AMBER: Final[tuple[int, int, int]] = (251, 191, 36)
_ACCENT_GREEN: Final[tuple[int, int, int]] = (52, 211, 153)

_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")

_UPCOMING_MOVIES_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(
      type: ANIME
      format: MOVIE
      isAdult: false
      status_in: [NOT_YET_RELEASED, RELEASING]
      sort: [POPULARITY_DESC, TRENDING_DESC]
    ) {
      id
      title {
        english
        romaji
      }
      description(asHtml: false)
      startDate {
        year
        month
        day
      }
      studios(isMain: true) {
        nodes {
          name
        }
      }
      trailer {
        id
        site
      }
      coverImage {
        extraLarge
        large
      }
      bannerImage
      siteUrl
    }
  }
}
"""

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


@dataclass(frozen=True, slots=True)
class MovieAnnouncement:
    """Upcoming or newly announced anime movie with cover and date metadata."""

    title: str
    description: str
    release_date: date | None
    release_year: int | None
    is_official: bool
    studio: str | None = None
    has_trailer: bool = False
    image_url: str | None = None
    date_cover_url: str | None = None
    source_url: str | None = None
    image_bytes: bytes | None = None
    date_cover_bytes: bytes | None = None


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = " ".join(_TAG_RE.sub(" ", html.unescape(raw)).split())
    if len(cleaned) > 240:
        cut = cleaned[:239].rsplit(" ", 1)[0].rstrip(".,;: ")
        return f"{cut}…"
    return cleaned


async def fetch_upcoming_movies(
    limit: int = 5,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> list[MovieAnnouncement]:
    """Fetch upcoming popular anime movies from AniList GraphQL."""
    body = {"query": _UPCOMING_MOVIES_QUERY, "variables": {"perPage": max(1, min(limit, 10))}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("AniList movie fetch failed: %s", exc)
        return []

    media_list = ((payload.get("data") or {}).get("Page") or {}).get("media") or []
    movies: list[MovieAnnouncement] = []
    for entry in media_list:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        if not title:
            continue
        sd = entry.get("startDate") or {}
        y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
        rel_date: date | None = None
        if isinstance(y, int) and isinstance(m, int) and isinstance(d, int):
            try:
                rel_date = date(y, m, d)
            except ValueError:
                rel_date = None
        rel_year = int(y) if isinstance(y, int) else None
        is_official = rel_date is not None

        cover = entry.get("coverImage") or {}
        img_url = str(cover.get("extraLarge") or cover.get("large") or "").strip() or None
        banner_url = str(entry.get("bannerImage") or "").strip() or None
        studios = (entry.get("studios") or {}).get("nodes") or []
        studio_name = (
            str(studios[0]["name"]).strip()
            if isinstance(studios, list) and studios and isinstance(studios[0], dict) and studios[0].get("name")
            else None
        )
        trailer_obj = entry.get("trailer")
        has_trailer = isinstance(trailer_obj, dict) and bool(trailer_obj.get("id"))

        movies.append(
            MovieAnnouncement(
                title=title,
                description=_clean_text(entry.get("description")),
                release_date=rel_date,
                release_year=rel_year,
                is_official=is_official,
                studio=studio_name,
                has_trailer=has_trailer,
                image_url=img_url,
                date_cover_url=banner_url or img_url,
                source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
            )
        )
    return movies


async def download_movie_images(movie: MovieAnnouncement) -> MovieAnnouncement:
    """Download cover & date-slide artwork bytes, keeping clean AniList art + Real-ESRGAN upscale."""
    img_bytes: bytes | None = None
    date_bytes: bytes | None = None
    async with httpx.AsyncClient(follow_redirects=True) as client:
        if movie.image_url:
            try:
                r = await client.get(movie.image_url, timeout=15.0)
                if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                    img_bytes = r.content
            except httpx.HTTPError:
                pass
        # Only fall back to Kitsu movie poster when AniList cover is missing
        # (Kitsu movie posters often bake large Japanese title logos across the top edge).
        if not img_bytes:
            kitsu_url = await fetch_kitsu_poster_url(
                movie.title,
                year=movie.release_year,
                http_client=client,
            )
            if kitsu_url:
                try:
                    rk = await client.get(kitsu_url, timeout=15.0)
                    if rk.status_code == 200 and len(rk.content) <= MAX_IMAGE_BYTES:
                        img_bytes = rk.content
                except httpx.HTTPError:
                    pass
        if movie.date_cover_url and movie.date_cover_url != movie.image_url:
            try:
                r2 = await client.get(movie.date_cover_url, timeout=15.0)
                if r2.status_code == 200 and len(r2.content) <= MAX_IMAGE_BYTES:
                    date_bytes = r2.content
            except httpx.HTTPError:
                pass

    if img_bytes:
        img_bytes, _ = await enhance_image_bytes(img_bytes, mode="anime", min_width=1080)
    if date_bytes:
        date_bytes, _ = await enhance_image_bytes(date_bytes, mode="anime", min_width=1080)
    return MovieAnnouncement(
        title=movie.title,
        description=movie.description,
        release_date=movie.release_date,
        release_year=movie.release_year,
        is_official=movie.is_official,
        studio=movie.studio,
        has_trailer=movie.has_trailer,
        image_url=movie.image_url,
        date_cover_url=movie.date_cover_url,
        source_url=movie.source_url,
        image_bytes=img_bytes,
        date_cover_bytes=date_bytes or img_bytes,
    )


def _format_movie_date(movie: MovieAnnouncement) -> str:
    if movie.release_date is not None:
        return f"{movie.release_date.day:02d} {_FR_MONTH_SHORT.get(movie.release_date.month, '')} {movie.release_date.year}"
    if movie.release_year is not None:
        return str(movie.release_year)
    return "À VENIR"


def _full_bleed_bg(image_bytes: bytes | None, *, dark_overlay: int) -> Image.Image:
    canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                fitted = ImageOps.fit(
                    raw.convert("RGB"),
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.25),
                )
                fitted = ImageEnhance.Color(fitted).enhance(1.12)
                fitted = ImageEnhance.Contrast(fitted).enhance(1.06)
                fitted = fitted.filter(ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=2))
                canvas = fitted.convert("RGBA")
        except OSError:
            pass

    if dark_overlay > 0:
        wash = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, dark_overlay))
        canvas = Image.alpha_composite(canvas, wash)
    return Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=31, intensity=6))


class MovieSlideRenderer:
    """Renders the 2-slide movie announcement carousel (Slide 1: Cover / Slide 2: Date & Info)."""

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

    def render_cover_slide_bytes(self, movie: MovieAnnouncement) -> bytes:
        """Slide 1/2: Stunning full-bleed movie poster cover."""
        canvas = _full_bleed_bg(movie.image_bytes, dark_overlay=30)

        # Bottom cinematic fade so the giant movie title pops cleanly
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(165 * (t**1.3))))
        for y in range(880, SLIDE_HEIGHT):
            t = min(1.0, (y - 880) / 560)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(235 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(23, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        title_font = _load_font(74, "impact", self._fonts_dir)
        sub_font = _load_font(28, "semibold", self._fonts_dir)
        wm_font = _load_font(24, "semibold", self._fonts_dir)

        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 10, _SAFE_TOP + 23], fill=(*_BRAND_RED, 255))
        _draw_tracked_text(
            draw, (_SAFE_LEFT + 22, _SAFE_TOP + 4), "ANNONCE FILM", kicker_font, (255, 255, 255, 230), tracking=4, shadow=True
        )
        pbox = draw.textbbox((0, 0), "01 / 02", font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(12, 14, 22, 185),
            outline=(255, 255, 255, 80),
            width=1,
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), "01 / 02", font=pill_font, fill=(255, 255, 255, 245), anchor="mm")

        lines = _wrap_to_pixel_width(draw, movie.title.strip().upper(), title_font, _CONTENT_W)
        if len(lines) > 2:
            title_font = _load_font(56, "impact", self._fonts_dir)
            lines = _wrap_to_pixel_width(draw, movie.title.strip().upper(), title_font, _CONTENT_W)[:3]

        title_h = _measure_block_height(draw, lines, title_font, 8)
        y = _SAFE_BOTTOM - (40 + title_h + 68 + 54)
        _draw_tracked_text(draw, (_SAFE_LEFT, y), "OFFICIEL — FILM ANIME" if movie.is_official else "LEAK — FILM ANIME", kicker_font, (*_BRAND_RED_BRIGHT, 255), tracking=4, shadow=True)
        y += 40
        for line in lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8
        y += 10
        sub_txt = f"Studio : {movie.studio}" if movie.studio else "Date de sortie sur la slide suivante"
        draw.text((_SAFE_LEFT, y), sub_txt, font=sub_font, fill=(232, 236, 245, 245))
        y += 52
        draw.line([(_SAFE_LEFT, y), (_SAFE_LEFT + _CONTENT_W, y)], fill=(255, 255, 255, 52), width=1)
        fy = y + 18
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 210), anchor="lt")
        cta = "SWIPE →"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_BRAND_RED_BRIGHT, 245), tracking=2)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_date_slide_bytes(self, movie: MovieAnnouncement) -> bytes:
        """Slide 2/2: Massive release date + official/leak status + synopsis & trailer badge."""
        canvas = _full_bleed_bg(movie.date_cover_bytes or movie.image_bytes, dark_overlay=188)

        # Subtle crimson glow behind giant date
        glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse([80, 480, 1000, 1140], fill=(*_BRAND_RED, 42))
        canvas = Image.alpha_composite(canvas, glow.filter(ImageFilter.GaussianBlur(radius=110)))
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(23, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        date_font = _load_font(96, "display", self._fonts_dir)
        title_font = _load_font(44, "title", self._fonts_dir)
        body_font = _load_font(31, "body", self._fonts_dir)
        wm_font = _load_font(24, "semibold", self._fonts_dir)

        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 10, _SAFE_TOP + 23], fill=(*_BRAND_RED, 255))
        _draw_tracked_text(
            draw, (_SAFE_LEFT + 22, _SAFE_TOP + 4), "DATE DE SORTIE", kicker_font, (255, 255, 255, 225), tracking=4, shadow=True
        )
        pbox = draw.textbbox((0, 0), "02 / 02", font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(12, 14, 22, 185),
            outline=(255, 255, 255, 80),
            width=1,
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), "02 / 02", font=pill_font, fill=(255, 255, 255, 245), anchor="mm")

        date_str = _format_movie_date(movie)
        center_x = _SAFE_LEFT + _CONTENT_W // 2
        if len(date_str) > 10:
            date_font = _load_font(74, "display", self._fonts_dir)

        # Status badge above date
        status_label = "OFFICIEL" if movie.is_official else "LEAK / À CONFIRMER"
        status_color = _ACCENT_GREEN if movie.is_official else _ACCENT_AMBER
        sbox = draw.textbbox((0, 0), status_label, font=kicker_font)
        sw = int(sbox[2] - sbox[0]) + 40
        draw.rounded_rectangle([center_x - sw // 2, 540, center_x + sw // 2, 588], radius=24, fill=(*status_color, 245))
        draw.text((center_x, 564), status_label, font=kicker_font, fill=(10, 12, 18, 255), anchor="mm")

        # HUGE slanted release date
        draw.text((center_x + 4, 684), date_str, font=date_font, fill=(0, 0, 0, 210), anchor="mm")
        draw.text((center_x, 680), date_str, font=date_font, fill=(255, 255, 255, 255), anchor="mm")

        meta_parts = []
        if movie.studio:
            meta_parts.append(movie.studio.upper())
        if movie.has_trailer:
            meta_parts.append("TRAILER DISPO")
        if meta_parts:
            meta_txt = " • ".join(meta_parts)
            mw = _measure_tracked_width(draw, meta_txt, kicker_font, tracking=3)
            _draw_tracked_text(
                draw,
                (center_x - mw // 2, 765),
                meta_txt,
                kicker_font,
                (*_BRAND_RED_BRIGHT, 250),
                tracking=3,
            )

        # Movie title & short synopsis with crimson left quote rail
        y = 830
        title_lines = _wrap_to_pixel_width(draw, movie.title.strip().upper(), title_font, _CONTENT_W)[:2]
        for line in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 10
        y += 14

        if movie.description:
            desc_lines = _wrap_to_pixel_width(draw, movie.description, body_font, _CONTENT_W - 26)[:5]
            rail_top = y + 4
            dy = y
            for line in desc_lines:
                bbox = draw.textbbox((_SAFE_LEFT + 26, dy), line, font=body_font)
                draw.text((_SAFE_LEFT + 26, dy), line, font=body_font, fill=(242, 244, 248, 250))
                dy = int(bbox[3]) + 10
            draw.rounded_rectangle([_SAFE_LEFT, rail_top, _SAFE_LEFT + 5, dy - 10], radius=3, fill=(*_BRAND_RED, 255))

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 210), anchor="lt")
        cta = "ABONNE-TOI"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_BRAND_RED_BRIGHT, 245), tracking=2)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_announcement_slide_bytes(self, movie: MovieAnnouncement) -> bytes:
        """All-in-one cinema poster slide: HD key visual + prominent date + status + short synopsis."""
        canvas = _full_bleed_bg(movie.image_bytes, dark_overlay=20)

        # Clean top vignette & rich bottom anchor gradient so the poster art shines across the top 55%
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(165 * (t**1.3))))
        for y in range(820, SLIDE_HEIGHT):
            t = min(1.0, (y - 820) / 560)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(23, "semibold", self._fonts_dir)
        badge_font = _load_font(20, "semibold", self._fonts_dir)
        date_font = _load_font(40, "display", self._fonts_dir)
        title_font = _load_font(76, "impact", self._fonts_dir)
        meta_font = _load_font(22, "semibold", self._fonts_dir)
        body_font = _load_font(30, "body", self._fonts_dir)
        wm_font = _load_font(24, "semibold", self._fonts_dir)

        # Top safe bar: ANNONCE FILM + OFFICIEL / LEAK pill
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 10, _SAFE_TOP + 23], fill=(*_BRAND_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 22, _SAFE_TOP + 4),
            "ANNONCE FILM",
            kicker_font,
            (255, 255, 255, 235),
            tracking=4,
            shadow=True,
        )
        status_label = "OFFICIEL" if movie.is_official else "LEAK"
        status_color = _ACCENT_GREEN if movie.is_official else _ACCENT_AMBER
        sbox = draw.textbbox((0, 0), status_label, font=badge_font)
        sw = int(sbox[2] - sbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - sw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(*status_color, 245),
        )
        draw.text((px2 - sw // 2, _SAFE_TOP + 17), status_label, font=badge_font, fill=(10, 12, 18, 255), anchor="mm")

        # Measure bottom-anchored stack so date, title, meta & short synopsis never overflow
        title_upper = movie.title.strip().upper()
        title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)
        if len(title_lines) > 2:
            title_font = _load_font(62, "impact", self._fonts_dir)
            title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)[:3]
        if len(title_lines) > 2:
            title_font = _load_font(54, "impact", self._fonts_dir)
            title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)[:3]
        title_h = _measure_block_height(draw, title_lines, title_font, 8)

        meta_parts: list[str] = []
        if movie.studio:
            meta_parts.append(movie.studio.upper())
        if movie.has_trailer:
            meta_parts.append("TRAILER DISPO")
        meta_txt = " • ".join(meta_parts)

        desc_lines = (
            _wrap_to_pixel_width(draw, movie.description.strip(), body_font, _CONTENT_W - 26)[:3]
            if movie.description.strip()
            else []
        )
        desc_h = _measure_block_height(draw, desc_lines, body_font, 9) if desc_lines else 0

        date_pill_h = 68
        meta_h = 38 if meta_txt else 0
        footer_h = 54
        stack_h = (
            date_pill_h
            + 20
            + title_h
            + (14 + meta_h if meta_txt else 0)
            + (18 + desc_h if desc_lines else 0)
            + 26
            + footer_h
        )
        y = max(_SAFE_TOP + 380, _SAFE_BOTTOM - stack_h)

        # Prominent crimson release-date badge right on slide 1
        date_str = _format_movie_date(movie)
        date_label = f"SORTIE · {date_str}" if date_str != "À VENIR" else "DATE À CONFIRMER"
        dbox = draw.textbbox((0, 0), date_label, font=date_font)
        dw = int(dbox[2] - dbox[0]) + 46
        draw.rounded_rectangle(
            [_SAFE_LEFT, y, _SAFE_LEFT + dw, y + date_pill_h],
            radius=12,
            fill=(*_BRAND_RED, 250),
        )
        draw.text(
            (_SAFE_LEFT + dw // 2, y + date_pill_h // 2),
            date_label,
            font=date_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )
        y += date_pill_h + 20

        # Massive movie title
        for line in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        if meta_txt:
            y += 10
            _draw_tracked_text(
                draw,
                (_SAFE_LEFT, y),
                meta_txt,
                meta_font,
                (*_BRAND_RED_BRIGHT, 250),
                tracking=3,
                shadow=True,
            )
            y += meta_h

        if desc_lines:
            y += 12
            rail_top = y + 3
            dy = y
            for line in desc_lines:
                bbox = draw.textbbox((_SAFE_LEFT + 26, dy), line, font=body_font)
                draw.text((_SAFE_LEFT + 26 + 2, dy + 2), line, font=body_font, fill=(0, 0, 0, 185))
                draw.text((_SAFE_LEFT + 26, dy), line, font=body_font, fill=(244, 246, 250, 255))
                dy = int(bbox[3]) + 9
            draw.rounded_rectangle([_SAFE_LEFT, rail_top, _SAFE_LEFT + 5, dy - 9], radius=3, fill=(*_BRAND_RED, 255))
            y = dy + 16
        else:
            y += 22

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 210), anchor="lt")
        cta = "ABONNE-TOI"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_BRAND_RED_BRIGHT, 245), tracking=2)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_announcement_to_file(self, movie: MovieAnnouncement) -> str:
        """Save the single all-in-one movie announcement slide as a PNG under `media_dir`."""
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"film_{uuid.uuid4().hex[:8]}.png"
        out_path.write_bytes(self.render_announcement_slide_bytes(movie))
        return str(out_path)

    def render_movie_pair_to_files(self, movie: MovieAnnouncement) -> tuple[str, str]:
        """Save both slides (Cover 1/2 + Date 2/2) as PNGs under `media_dir`."""
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        p1 = self._media_dir / f"film_{tag}_1.png"
        p2 = self._media_dir / f"film_{tag}_2.png"
        p1.write_bytes(self.render_cover_slide_bytes(movie))
        p2.write_bytes(self.render_date_slide_bytes(movie))
        return str(p1), str(p2)
