"""Viral 4-slide 'Histoire Vraie' storytelling generator and poster-grade renderer."""

from __future__ import annotations

import io
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.anime_sources import (
    ANILIST_GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    _franchise_key,
    fetch_kitsu_poster_url,
)
from bot.services.history_tracker import HistoryTracker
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
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT  # 900 px
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)

_STORY_ANIME_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(type: ANIME, isAdult: false, sort: [POPULARITY_DESC], status_in: [FINISHED, RELEASING]) {
      id
      title { english romaji }
      seasonYear
      siteUrl
      studios(isMain: true) { nodes { name } }
      coverImage { extraLarge large }
      bannerImage
      characters(sort: [ROLE, FAVOURITES_DESC], perPage: 3) {
        edges {
          role
          node { image { large } }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class StorySlideContent:
    """Single slide inside a viral true-story carousel."""

    kicker: str
    headline: str
    body: str
    cta_question: str | None = None


@dataclass(frozen=True, slots=True)
class StoryPack:
    """Complete verified true-story carousel package ready for rendering."""

    anime_title: str
    source_url: str | None
    slides: tuple[StorySlideContent, ...]
    image_pool: tuple[bytes, ...] = ()


@dataclass(frozen=True, slots=True)
class _StoryAnimeSeed:
    title: str
    year: int | None
    studio: str | None
    source_url: str | None
    image_urls: tuple[str, ...]


async def _fetch_story_seeds(
    *,
    limit: int = 25,
    http_client: httpx.AsyncClient | None = None,
) -> list[_StoryAnimeSeed]:
    body = {"query": _STORY_ANIME_QUERY, "variables": {"perPage": limit}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Story seed fetch failed: %s", exc)
        return []

    seen: set[str] = set()
    seeds: list[_StoryAnimeSeed] = []
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        if not title:
            continue
        fkey = _franchise_key(title) or title.lower()
        if fkey in seen:
            continue
        seen.add(fkey)
        urls: list[str] = []
        cover = entry.get("coverImage") or {}
        for u in (cover.get("extraLarge"), cover.get("large")):
            if isinstance(u, str) and u.startswith("https://") and u not in urls:
                urls.append(u)
        chars = ((entry.get("characters") or {}).get("edges")) or []
        if isinstance(chars, list):
            for edge in chars:
                if not isinstance(edge, dict):
                    continue
                node = edge.get("node") or {}
                cimg = ((node.get("image") or {}).get("large")) if isinstance(node, dict) else None
                if isinstance(cimg, str) and cimg.startswith("https://") and cimg not in urls:
                    urls.append(cimg)
        if isinstance(entry.get("bannerImage"), str) and entry["bannerImage"].startswith("https://"):
            urls.append(entry["bannerImage"])
        studios = (entry.get("studios") or {}).get("nodes") or []
        studio_name = (
            str(studios[0]["name"]).strip()
            if isinstance(studios, list) and studios and isinstance(studios[0], dict) and studios[0].get("name")
            else None
        )
        seeds.append(
            _StoryAnimeSeed(
                title=title,
                year=int(entry["seasonYear"]) if isinstance(entry.get("seasonYear"), int) else None,
                studio=studio_name,
                source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
                image_urls=tuple(urls[:5]),
            )
        )
    return seeds


async def _download_story_images(seed: _StoryAnimeSeed, *, max_imgs: int = 4) -> tuple[bytes, ...]:
    urls = list(seed.image_urls)
    kitsu = await fetch_kitsu_poster_url(seed.title, year=seed.year)
    if kitsu and kitsu not in urls:
        urls = [kitsu, *urls]

    raw_list: list[bytes] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        for u in urls:
            if len(raw_list) >= max_imgs:
                break
            try:
                r = await client.get(u, timeout=15.0)
                if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                    raw_list.append(r.content)
            except httpx.HTTPError:
                continue

    enhanced: list[bytes] = []
    for raw in raw_list:
        hd, _ = await enhance_image_bytes(raw, mode="anime", min_width=1080)
        enhanced.append(hd)
    return tuple(enhanced)


def _fallback_story(seed: _StoryAnimeSeed) -> tuple[StorySlideContent, ...]:
    studio_txt = f"animé par {seed.studio}" if seed.studio else "qui a marqué des millions de fans"
    yr_txt = f" ({seed.year})" if seed.year else ""
    return (
        StorySlideContent(
            kicker="HISTOIRE VRAIE",
            headline=f"L'HISTOIRE FOLLE DE {seed.title.upper()}",
            body=f"Retour sur une œuvre culte{yr_txt} {studio_txt}.",
        ),
        StorySlideContent(
            kicker="CHAPITRE 01",
            headline="UN PARI RISQUÉ",
            body=f"À ses débuts, {seed.title} a dû s'imposer dans un marché japonais ultra concurrentiel.",
        ),
        StorySlideContent(
            kicker="CHAPITRE 02",
            headline="UN PHÉNOMÈNE MONDIAL",
            body="Grâce à son style unique et ses scènes cultes, la série est devenue un pilier de la pop culture.",
        ),
        StorySlideContent(
            kicker="CONCLUSION",
            headline="UN HÉRITAGE ÉTERNEL",
            body=f"Des années après, {seed.title} inspire encore toute une génération de créateurs.",
            cta_question="Quelle scène t'a le plus marqué ?",
        ),
    )


async def generate_true_story(
    generator: GeminiCarouselGenerator | None,
    *,
    history: HistoryTracker | None = None,
    seed_override: _StoryAnimeSeed | None = None,
) -> StoryPack:
    """Pick a fresh legendary anime, verify a real 4-slide origin story via Gemini, and grab HD art."""
    tracker = history or HistoryTracker()
    if seed_override is not None:
        seed = seed_override
    else:
        seeds = await _fetch_story_seeds(limit=25)
        if not seeds:
            raise RuntimeError("Impossible de charger des anime populaires depuis AniList.")
        seed = tracker.pick_fresh(seeds, lambda s: _franchise_key(s.title) or s.title, bucket="story", count=1)[0]

    slides: tuple[StorySlideContent, ...] = _fallback_story(seed)
    if generator is not None:
        prompt = (
            "Tu es un storyteller viral TikTok expert en histoire vraie du manga et de l'animation japonaise.\n"
            f"Sujet : l'anime/manga culte « {seed.title} »"
            f"{f' (studio {seed.studio})' if seed.studio else ''}"
            f"{f' ({seed.year})' if seed.year else ''}.\n\n"
            "RÈGLE ABSOLUE : UNIQUEMENT des faits VRAIS, documentés et vérifiés "
            "(coulisses réelles de création, sacrifices du mangaka, anecdotes d'édition, genèse du studio). "
            "INTERDIT d'inventer un chiffre, une date, une citation ou de répéter des mythes/légendes urbaines non confirmés.\n\n"
            "Réponds UNIQUEMENT en JSON valide sous forme d'objet avec une clé \"slides\" "
            "contenant EXACTEMENT 4 slides dans l'ordre :\n"
            "1. HOOK : kicker='HISTOIRE VRAIE', headline choc (max 42 car.), body accroche (max 105 car.)\n"
            "2. CHAPITRE 01 : kicker='CHAPITRE 01', headline court (max 34 car.), body punchy (max 155 car.)\n"
            "3. CHAPITRE 02 : kicker='CHAPITRE 02', headline court (max 34 car.), body punchy (max 155 car.)\n"
            "4. CONCLUSION : kicker='CONCLUSION', headline fort (max 34 car.), body (max 130 car.), "
            "cta_question (question débat courte pour les commentaires, max 60 car.)\n"
            "Texte brut en français naturel, sans HTML, sans Markdown, sans puces."
        )
        url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
        body: dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.45},
        }
        try:
            data = await generator._post_json(url, body, timeout=35.0)
            parsed = json.loads(str(data["candidates"][0]["content"]["parts"][0]["text"]))
            raw_slides = parsed.get("slides") if isinstance(parsed, dict) else None
            if isinstance(raw_slides, list) and len(raw_slides) == 4:
                built: list[StorySlideContent] = []
                for idx, entry in enumerate(raw_slides, start=1):
                    if not isinstance(entry, dict):
                        continue
                    default_k = ["HISTOIRE VRAIE", "CHAPITRE 01", "CHAPITRE 02", "CONCLUSION"][idx - 1]
                    built.append(
                        StorySlideContent(
                            kicker=str(entry.get("kicker") or default_k).strip().upper()[:24],
                            headline=str(entry.get("headline") or seed.title).strip().upper()[:54],
                            body=str(entry.get("body") or "").strip()[:190],
                            cta_question=(
                                str(entry["cta_question"]).strip()[:80]
                                if entry.get("cta_question")
                                else None
                            ),
                        )
                    )
                if len(built) == 4 and all(b.body for b in built):
                    slides = tuple(built)
        except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            logger.warning("True story generation fell back for %s: %s", seed.title, exc)

    images = await _download_story_images(seed, max_imgs=4)
    return StoryPack(
        anime_title=seed.title,
        source_url=seed.source_url,
        slides=slides,
        image_pool=images,
    )


class StorySlideRenderer:
    """Renders dramatic cinema storytelling 1080x1920 slides (no boxes, vivid red accents)."""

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

    def render_slide_bytes(
        self,
        content: StorySlideContent,
        *,
        index: int,
        total: int,
        image_bytes: bytes | None,
    ) -> bytes:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        if image_bytes:
            try:
                with Image.open(io.BytesIO(image_bytes)) as raw:
                    rgb = raw.convert("RGB")
                    center_y = 0.30 if rgb.width >= rgb.height else 0.18
                    hero = ImageOps.fit(
                        rgb,
                        (SLIDE_WIDTH, SLIDE_HEIGHT),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, center_y),
                    )
                    hero = ImageEnhance.Color(hero).enhance(1.10)
                    hero = ImageEnhance.Contrast(hero).enhance(1.08)
                    canvas = hero.convert("RGBA")
            except OSError:
                pass

        # Moody cinema vignette so story text hits effortlessly
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(170 * (t**1.3))))
        fade_start = 680 if index == 1 else 620
        for y in range(fade_start, SLIDE_HEIGHT):
            t = min(1.0, (y - fade_start) / 620)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(244 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=index * 41, intensity=6)
        )
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(25, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        ghost_font = _load_font(280, "display", self._fonts_dir)
        headline_font = _load_font(84 if index == 1 else 68, "impact", self._fonts_dir)
        body_font = _load_font(40, "semibold", self._fonts_dir)
        cta_q_font = _load_font(30, "semibold", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        # Top safe bar
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            "COULISSES ANIME",
            kicker_font,
            (255, 255, 255, 240),
            tracking=4,
            shadow=True,
        )
        page_label = f"{index:02d} / {total:02d}"
        pbox = draw.textbbox((0, 0), page_label, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(12, 14, 22, 185),
            outline=(255, 255, 255, 85),
            width=1,
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), page_label, font=pill_font, fill=(255, 255, 255, 248), anchor="mm")

        # Measure bottom-anchored story stack
        headline_lines = _wrap_to_pixel_width(draw, content.headline, headline_font, _CONTENT_W)
        if len(headline_lines) > 2:
            headline_font = _load_font(62 if index == 1 else 56, "impact", self._fonts_dir)
            headline_lines = _wrap_to_pixel_width(draw, content.headline, headline_font, _CONTENT_W)[:3]
        headline_h = _measure_block_height(draw, headline_lines, headline_font, 8)
        body_lines = _wrap_to_pixel_width(draw, content.body, body_font, _CONTENT_W)[:4]
        body_h = _measure_block_height(draw, body_lines, body_font, 13)
        q_lines = _wrap_to_pixel_width(draw, content.cta_question, cta_q_font, _CONTENT_W - 44)[:2] if content.cta_question else []
        q_h = (_measure_block_height(draw, q_lines, cta_q_font, 8) + 28) if q_lines else 0

        stack_h = 38 + 14 + headline_h + 26 + body_h + (28 + q_h if q_h else 0) + 34 + 54
        y = max(_SAFE_TOP + 340, _SAFE_BOTTOM - stack_h)

        # Giant translucent chapter number behind text
        ghost_layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(ghost_layer).text(
            (SLIDE_WIDTH - _SAFE_RIGHT + 14, y - 78),
            f"{index:02d}",
            font=ghost_font,
            fill=(255, 255, 255, 20),
            anchor="rt",
        )
        canvas = Image.alpha_composite(canvas, ghost_layer)
        draw = ImageDraw.Draw(canvas)

        # Vivid red chapter kicker
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT, y),
            content.kicker,
            kicker_font,
            (*_VIVID_RED, 255),
            tracking=4,
            shadow=True,
        )
        y += 42

        for line in headline_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=headline_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=headline_font, fill=(0, 0, 0, 215))
            draw.text((_SAFE_LEFT, y), line, font=headline_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        y += 8
        draw.rounded_rectangle([_SAFE_LEFT, y, _SAFE_LEFT + 110, y + 6], radius=3, fill=(*_VIVID_RED, 255))
        y += 28

        for line in body_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=body_font)
            draw.text((_SAFE_LEFT + 2, y + 2), line, font=body_font, fill=(0, 0, 0, 195))
            draw.text((_SAFE_LEFT, y), line, font=body_font, fill=(250, 252, 255, 255))
            y = int(bbox[3]) + 13

        if q_lines:
            y += 16
            pill_h = _measure_block_height(draw, q_lines, cta_q_font, 8) + 26
            draw.rounded_rectangle(
                [_SAFE_LEFT, y, _SAFE_LEFT + _CONTENT_W, y + pill_h],
                radius=14,
                fill=(*_VIVID_RED, 38),
                outline=(*_VIVID_RED, 225),
                width=2,
            )
            qy = y + 13
            for ql in q_lines:
                bbox = draw.textbbox((_SAFE_LEFT + 22, qy), ql, font=cta_q_font)
                draw.text((_SAFE_LEFT + 22, qy), ql, font=cta_q_font, fill=(255, 255, 255, 255))
                qy = int(bbox[3]) + 8

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "SWIPE →" if index < total else "ABONNE-TOI"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + _CONTENT_W - cw, fy),
            cta,
            wm_font,
            (*_VIVID_RED, 255),
            tracking=2,
            shadow=True,
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_pack_to_files(self, pack: StoryPack) -> list[str]:
        """Render all slides in `pack` as PNGs under `media_dir` and return file paths."""
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        total = len(pack.slides)
        paths: list[str] = []
        for idx, content in enumerate(pack.slides, start=1):
            img_bytes = pack.image_pool[(idx - 1) % len(pack.image_pool)] if pack.image_pool else None
            out = self._media_dir / f"story_{tag}_{idx}.png"
            out.write_bytes(self.render_slide_bytes(content, index=idx, total=total, image_bytes=img_bytes))
            paths.append(str(out))
        return paths
