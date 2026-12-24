"""'Attentes 2027 — Les 5 animes à surveiller' fetcher & cinema carousel renderer."""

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
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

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
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_EMERALD: Final[tuple[int, int, int]] = (52, 211, 153)
_AMBER: Final[tuple[int, int, int]] = (251, 191, 36)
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


async def fetch_expected_2027(
    *,
    year: int = 2027,
    limit: int = 5,
    generator: GeminiCarouselGenerator | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[ExpectedAnime]:
    """Fetch the Top 5 most anticipated anime of `year` from AniList + HD Kitsu/Real-ESRGAN art."""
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
            fmt_label = "FILM" if fmt_raw == "MOVIE" else ("SÉRIE TV" if fmt_raw == "TV" else fmt_raw)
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
            pitch = raw_desc or f"L'un des animes les plus attendus de {year}."
            if generator is not None and raw_desc:
                prompt = (
                    f"Résume en français pourquoi l'anime « {title} » ({year}) est hyper attendu "
                    "en UNE seule phrase punchy et factuelle (max 125 caractères, texte brut sans HTML, n'invente rien) :\n"
                    f"{raw_desc}"
                )
                try:
                    data = await generator._post_json(
                        f"{GEMINI_API_BASE}/{generator._text_model}:generateContent",
                        {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.5}},
                        timeout=20.0,
                    )
                    fr = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
                    if fr:
                        pitch = fr[:145]
                except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError):
                    pass

            items.append(
                ExpectedAnime(
                    rank=rank,
                    title=title,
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
    return items


class Expected2027Renderer:
    """Renders 1 mosaic cover + 5 cinema poster slides for 'Attentes 2027' (1080x1920)."""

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

    def render_cover_bytes(self, items: list[ExpectedAnime], *, year: int = 2027) -> bytes:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        cols = max(1, min(5, len(items)))
        col_w = SLIDE_WIDTH // cols
        for idx, item in enumerate(items[:cols]):
            try:
                with Image.open(io.BytesIO(item.image_bytes)) as raw:
                    tile = ImageOps.fit(
                        raw.convert("RGB"),
                        (col_w + (SLIDE_WIDTH - col_w * cols if idx == cols - 1 else 0), SLIDE_HEIGHT),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.25),
                    )
                    tile = ImageEnhance.Color(tile).enhance(1.14)
                    canvas.paste(tile.convert("RGBA"), (idx * col_w, 0))
            except OSError:
                continue

        # Balanced cinema veil so posters glow vibrantly while headline pops crystal-clear
        veil = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 152))
        canvas = Image.alpha_composite(canvas, veil)
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(SLIDE_HEIGHT):
            dist = abs((y / SLIDE_HEIGHT) - 0.5) * 2.0
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(135 * (dist**1.4))))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=27, intensity=6)
        )
        draw = ImageDraw.Draw(canvas)

        cx = SLIDE_WIDTH // 2
        kicker_font = _load_font(26, "semibold", self._fonts_dir)
        title_font = _load_font(92, "impact", self._fonts_dir)
        sub_font = _load_font(54, "impact", self._fonts_dir)
        pill_font = _load_font(24, "display", self._fonts_dir)
        wm_font = _load_font(28, "semibold", self._fonts_dir)

        block_h = 46 + 104 + 78 + 90 + 46 + 44
        y = (SLIDE_HEIGHT - block_h) // 2

        k_txt = f"CALENDRIER · {year}"
        kw = _measure_tracked_width(draw, k_txt, kicker_font, tracking=5)
        _draw_tracked_text(draw, (cx - kw // 2, y), k_txt, kicker_font, (*_VIVID_RED, 255), tracking=5, shadow=True)
        y += 46

        main_title = f"ATTENTES {year}"
        draw.text((cx + 5, y + 5), main_title, font=title_font, fill=(0, 0, 0, 225), anchor="mt")
        draw.text((cx, y), main_title, font=title_font, fill=(255, 255, 255, 255), anchor="mt")
        y += 104

        sub_title = f"LES {len(items)} ANIMES À SURVEILLER"
        draw.text((cx + 4, y + 4), sub_title, font=sub_font, fill=(0, 0, 0, 220), anchor="mt")
        draw.text((cx, y), sub_title, font=sub_font, fill=(255, 255, 255, 248), anchor="mt")
        y += 88

        badge = "OFFICIELS & DATES ANNONCÉES"
        bbox = draw.textbbox((0, 0), badge, font=pill_font)
        bw = int(bbox[2] - bbox[0]) + 46
        draw.rounded_rectangle([cx - bw // 2, y, cx + bw // 2, y + 54], radius=12, fill=(*_VIVID_RED, 252))
        draw.text((cx, y + 27), badge, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")
        y += 96

        draw.text((cx, y), self._handle, font=wm_font, fill=(255, 255, 255, 225), anchor="mt")
        y += 46
        sw = _measure_tracked_width(draw, "SWIPE →", kicker_font, tracking=3)
        _draw_tracked_text(draw, (cx - sw // 2, y), "SWIPE →", kicker_font, (*_VIVID_RED, 255), tracking=3, shadow=True)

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
        try:
            with Image.open(io.BytesIO(item.image_bytes)) as raw:
                hero = ImageOps.fit(
                    raw.convert("RGB"),
                    (SLIDE_WIDTH, SLIDE_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.22),
                )
                hero = ImageEnhance.Color(hero).enhance(1.12)
                hero = ImageEnhance.Contrast(hero).enhance(1.07)
                canvas = hero.convert("RGBA")
        except OSError:
            pass

        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(430):
            t = 1.0 - y / 430
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(218 * (t**1.2))))
        for y in range(820, SLIDE_HEIGHT):
            t = min(1.0, (y - 820) / 540)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=item.rank * 37, intensity=5)
        )
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(23, "semibold", self._fonts_dir)
        badge_font = _load_font(20, "semibold", self._fonts_dir)
        date_font = _load_font(34, "display", self._fonts_dir)
        title_font = _load_font(78, "impact", self._fonts_dir)
        meta_font = _load_font(22, "semibold", self._fonts_dir)
        body_font = _load_font(36, "semibold", self._fonts_dir)
        ghost_font = _load_font(280, "display", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        # Top safe bar
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            f"ATTENTES {year} · #{item.rank}",
            kicker_font,
            (255, 255, 255, 245),
            tracking=3,
            shadow=True,
        )
        status_label = "OFFICIEL" if item.is_official else "ANNONCÉ"
        status_col = _EMERALD if item.is_official else _AMBER
        sbox = draw.textbbox((0, 0), status_label, font=badge_font)
        sw = int(sbox[2] - sbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle([px2 - sw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38], radius=19, fill=(*status_col, 245))
        draw.text((px2 - sw // 2, _SAFE_TOP + 17), status_label, font=badge_font, fill=(10, 12, 18, 255), anchor="mm")

        title_lines = _wrap_to_pixel_width(draw, item.title.upper(), title_font, _CONTENT_W)
        if len(title_lines) > 2:
            title_font = _load_font(60, "impact", self._fonts_dir)
            title_lines = _wrap_to_pixel_width(draw, item.title.upper(), title_font, _CONTENT_W)[:3]
        title_h = _measure_block_height(draw, title_lines, title_font, 8)
        pitch_lines = _wrap_to_pixel_width(draw, item.pitch_fr, body_font, _CONTENT_W)[:3]
        pitch_h = _measure_block_height(draw, pitch_lines, body_font, 11)

        stack_h = 58 + 20 + title_h + 16 + 34 + 18 + pitch_h + 30 + 54
        y = max(_SAFE_TOP + 380, _SAFE_BOTTOM - stack_h)

        # Oversized translucent rank number behind title
        ghost = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(ghost).text(
            (SLIDE_WIDTH - _SAFE_RIGHT + 14, y - 80),
            f"{item.rank:02d}",
            font=ghost_font,
            fill=(255, 255, 255, 20),
            anchor="rt",
        )
        canvas = Image.alpha_composite(canvas, ghost)
        draw = ImageDraw.Draw(canvas)

        date_txt = f"SORTIE · {item.date_label}"
        dbox = draw.textbbox((0, 0), date_txt, font=date_font)
        dw = int(dbox[2] - dbox[0]) + 42
        draw.rounded_rectangle([_SAFE_LEFT, y, _SAFE_LEFT + dw, y + 58], radius=12, fill=(*_VIVID_RED, 250))
        draw.text((_SAFE_LEFT + dw // 2, y + 29), date_txt, font=date_font, fill=(255, 255, 255, 255), anchor="mm")
        y += 78

        for ln in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), ln, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), ln, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), ln, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        meta_parts = [item.format_label]
        if item.studio:
            meta_parts.append(item.studio.upper())
        if item.has_trailer:
            meta_parts.append("TRAILER DISPO")
        y += 10
        _draw_tracked_text(
            draw, (_SAFE_LEFT, y), "  •  ".join(meta_parts), meta_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )
        y += 40

        for ln in pitch_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), ln, font=body_font)
            draw.text((_SAFE_LEFT + 2, y + 2), ln, font=body_font, fill=(0, 0, 0, 195))
            draw.text((_SAFE_LEFT, y), ln, font=body_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 11

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "ABONNE-TOI" if slide_index >= total_slides else "SWIPE →"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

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
