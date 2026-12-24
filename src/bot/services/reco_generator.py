"""Viral '3 Anime à Voir' mood-based recommendation carousel (Cover + 3 HD cards)."""

from __future__ import annotations

import html
import io
import logging
import re
import uuid
from dataclasses import dataclass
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
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_EMERALD: Final[tuple[int, int, int]] = (52, 211, 153)
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class RecoMood:
    code: str
    emoji: str
    label: str
    cover_headline: str
    anilist_genres: tuple[str, ...]


RECO_MOODS: Final[dict[str, RecoMood]] = {
    "cry": RecoMood("cry", "😭", "Pour pleurer", "3 ANIME QUI VONT TE BRISER", ("Drama",)),
    "mind": RecoMood("mind", "🧠", "Mindgame", "3 THRILLERS GÉNIAUX À VOIR", ("Psychological", "Thriller")),
    "act": RecoMood("act", "🔥", "Action pure", "3 ANIME D'ACTION INCROYABLES", ("Action",)),
    "com": RecoMood("com", "😂", "Comédie culte", "3 ANIME HILARANTS À BINGER", ("Comedy",)),
    "fan": RecoMood("fan", "✨", "Fantaisie", "3 MONDES FANTASY SUBLIMES", ("Fantasy",)),
}

_RECO_QUERY: Final[str] = """
query ($genres: [String], $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(
      type: ANIME
      isAdult: false
      genre_in: $genres
      averageScore_greater: 78
      status_in: [FINISHED, RELEASING]
      sort: [SCORE_DESC, POPULARITY_DESC]
    ) {
      title { english romaji }
      description(asHtml: false)
      seasonYear
      episodes
      averageScore
      siteUrl
      studios(isMain: true) { nodes { name } }
      coverImage { extraLarge large }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class RecoAnime:
    title: str
    pitch_fr: str
    year: int | None
    episodes: int | None
    score: int | None
    studio: str | None
    source_url: str | None
    image_bytes: bytes


def _clean_short(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = " ".join(_TAG_RE.sub(" ", html.unescape(raw)).split())
    if len(cleaned) > 155:
        cut = cleaned[:154].rsplit(" ", 1)[0].rstrip(".,;: ")
        return f"{cut}…"
    return cleaned


async def fetch_reco_pack(
    mood_code: str,
    *,
    count: int = 3,
    generator: GeminiCarouselGenerator | None = None,
    history: HistoryTracker | None = None,
) -> tuple[RecoMood, list[RecoAnime]]:
    """Fetch `count` top-rated anime for `mood_code` with HD art & punchy French pitch."""
    mood = RECO_MOODS.get(mood_code, RECO_MOODS["act"])
    tracker = history or HistoryTracker()
    body = {"query": _RECO_QUERY, "variables": {"genres": list(mood.anilist_genres), "perPage": 30}}
    async with httpx.AsyncClient(follow_redirects=True) as client:
        resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []

    seen: set[str] = set()
    seeds: list[dict[str, Any]] = []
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
        seeds.append({"title": title, "entry": entry, "img_url": img_url, "fkey": fkey})

    chosen = tracker.pick_fresh(seeds, lambda s: str(s["fkey"]), bucket=f"reco_{mood.code}", count=count)
    results: list[RecoAnime] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        for item in chosen:
            entry = item["entry"]
            title = str(item["title"])
            year = int(entry["seasonYear"]) if isinstance(entry.get("seasonYear"), int) else None
            kitsu = await fetch_kitsu_poster_url(title, year=year, http_client=client)
            img_bytes: bytes | None = None
            for url in (kitsu, str(item["img_url"])):
                if not url:
                    continue
                try:
                    r = await client.get(url, timeout=15.0)
                    if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                        img_bytes = r.content
                        break
                except httpx.HTTPError:
                    continue
            if img_bytes is None:
                continue
            hd, _ = await enhance_image_bytes(img_bytes, mode="anime", min_width=1080)
            raw_desc = _clean_short(entry.get("description"))
            pitch = raw_desc or f"Une référence incontournable du genre {mood.label.lower()}."
            if generator is not None and raw_desc:
                prompt = (
                    f"Résume et traduis en français cet anime ({title}, ambiance {mood.label}) "
                    "en UNE seule phrase hyper accrocheuse qui donne envie de le regarder "
                    f"(max 125 caractères, texte brut sans HTML) :\n{raw_desc}"
                )
                try:
                    data = await generator._post_json(
                        f"{GEMINI_API_BASE}/{generator._text_model}:generateContent",
                        {"contents": [{"parts": [{"text": prompt}]}]},
                        timeout=20.0,
                    )
                    fr = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
                    if fr:
                        pitch = fr[:145]
                except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError):
                    pass

            studios = (entry.get("studios") or {}).get("nodes") or []
            studio = (
                str(studios[0]["name"]).strip()
                if isinstance(studios, list) and studios and isinstance(studios[0], dict) and studios[0].get("name")
                else None
            )
            results.append(
                RecoAnime(
                    title=title,
                    pitch_fr=pitch,
                    year=year,
                    episodes=int(entry["episodes"]) if isinstance(entry.get("episodes"), int) else None,
                    score=int(entry["averageScore"]) if isinstance(entry.get("averageScore"), int) else None,
                    studio=studio,
                    source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
                    image_bytes=hd,
                )
            )
    return mood, results


class RecoSlideRenderer:
    """Renders 1 triptych mosaic cover + N full-bleed HD recommendation cards (1080x1920)."""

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

    def render_cover_bytes(self, mood: RecoMood, items: list[RecoAnime]) -> bytes:
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))
        cols = max(1, min(3, len(items)))
        col_w = SLIDE_WIDTH // cols
        for idx, item in enumerate(items[:cols]):
            try:
                with Image.open(io.BytesIO(item.image_bytes)) as raw:
                    tile = ImageOps.fit(
                        raw.convert("RGB"),
                        (col_w, SLIDE_HEIGHT),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.25),
                    )
                    tile = ImageEnhance.Color(tile).enhance(1.12)
                    canvas.paste(tile.convert("RGBA"), (idx * col_w, 0))
            except OSError:
                continue

        # Rich dark veil so centered title, handle & CTA stay crystal-clear over bright posters
        veil = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 192))
        canvas = Image.alpha_composite(canvas, veil)
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(SLIDE_HEIGHT):
            dist = abs((y / SLIDE_HEIGHT) - 0.5) * 2.0
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(130 * (dist**1.4))))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=71, intensity=6)
        )
        draw = ImageDraw.Draw(canvas)

        cx = SLIDE_WIDTH // 2
        kicker_font = _load_font(26, "semibold", self._fonts_dir)
        title_font = _load_font(82, "impact", self._fonts_dir)
        pill_font = _load_font(28, "display", self._fonts_dir)
        wm_font = _load_font(28, "semibold", self._fonts_dir)

        lines = _wrap_to_pixel_width(draw, mood.cover_headline, title_font, 920)[:3]
        title_h = _measure_block_height(draw, lines, title_font, 10)
        block_h = 46 + title_h + 34 + 62 + 46 + 44
        y = (SLIDE_HEIGHT - block_h) // 2

        k_txt = f"SÉLECTION · {mood.label.upper()}"
        kw = _measure_tracked_width(draw, k_txt, kicker_font, tracking=4)
        _draw_tracked_text(draw, (cx - kw // 2, y), k_txt, kicker_font, (*_VIVID_RED, 255), tracking=4, shadow=True)
        y += 46
        for ln in lines:
            bbox = draw.textbbox((cx, y), ln, font=title_font)
            draw.text((cx + 5, y + 5), ln, font=title_font, fill=(0, 0, 0, 225), anchor="mt")
            draw.text((cx, y), ln, font=title_font, fill=(255, 255, 255, 255), anchor="mt")
            y += int(bbox[3] - bbox[1]) + 18

        y += 22
        b_txt = "ENREGISTRE POUR PLUS TARD"
        bbox = draw.textbbox((0, 0), b_txt, font=pill_font)
        bw = int(bbox[2] - bbox[0]) + 48
        draw.rounded_rectangle([cx - bw // 2, y, cx + bw // 2, y + 60], radius=12, fill=(*_VIVID_RED, 250))
        draw.text((cx, y + 30), b_txt, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")
        y += 96
        draw.text((cx, y), self._handle, font=wm_font, fill=(255, 255, 255, 225), anchor="mt")
        y += 46
        sw = _measure_tracked_width(draw, "SWIPE →", kicker_font, tracking=3)
        _draw_tracked_text(draw, (cx - sw // 2, y), "SWIPE →", kicker_font, (*_VIVID_RED, 255), tracking=3, shadow=True)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_item_bytes(self, item: RecoAnime, mood: RecoMood, *, index: int, total: int) -> bytes:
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
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(165 * (t**1.3))))
        for y in range(840, SLIDE_HEIGHT):
            t = min(1.0, (y - 840) / 520)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=index * 29, intensity=5)
        )
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(24, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        title_font = _load_font(78, "impact", self._fonts_dir)
        body_font = _load_font(38, "semibold", self._fonts_dir)
        meta_font = _load_font(24, "semibold", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            f"RECO · {mood.label.upper()}",
            kicker_font,
            (255, 255, 255, 240),
            tracking=3,
            shadow=True,
        )
        p_txt = f"{index:02d} / {total:02d}"
        pbox = draw.textbbox((0, 0), p_txt, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(12, 14, 22, 185),
            outline=(255, 255, 255, 85),
            width=1,
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), p_txt, font=pill_font, fill=(255, 255, 255, 248), anchor="mm")

        title_lines = _wrap_to_pixel_width(draw, item.title.upper(), title_font, _CONTENT_W)
        if len(title_lines) > 2:
            title_font = _load_font(60, "impact", self._fonts_dir)
            title_lines = _wrap_to_pixel_width(draw, item.title.upper(), title_font, _CONTENT_W)[:3]
        title_h = _measure_block_height(draw, title_lines, title_font, 8)
        pitch_lines = _wrap_to_pixel_width(draw, item.pitch_fr, body_font, _CONTENT_W)[:3]
        pitch_h = _measure_block_height(draw, pitch_lines, body_font, 12)
        stack_h = 56 + 18 + title_h + 18 + 38 + 20 + pitch_h + 30 + 54
        y = max(_SAFE_TOP + 380, _SAFE_BOTTOM - stack_h)

        # Real AniList score badge
        score_txt = f"NOTE ANILIST · {item.score}/100" if item.score else "À DÉCOUVRIR"
        sbox = draw.textbbox((0, 0), score_txt, font=pill_font)
        sw = int(sbox[2] - sbox[0]) + 38
        draw.rounded_rectangle([_SAFE_LEFT, y, _SAFE_LEFT + sw, y + 48], radius=10, fill=(*_EMERALD, 245))
        draw.text((_SAFE_LEFT + sw // 2, y + 24), score_txt, font=pill_font, fill=(10, 14, 18, 255), anchor="mm")
        y += 66

        for ln in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), ln, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), ln, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), ln, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        meta_parts = [p for p in (
            str(item.year) if item.year else None,
            f"{item.episodes} ÉP." if item.episodes else None,
            item.studio.upper() if item.studio else None,
        ) if p]
        if meta_parts:
            y += 10
            _draw_tracked_text(
                draw, (_SAFE_LEFT, y), "  •  ".join(meta_parts), meta_font, (*_VIVID_RED, 255), tracking=2, shadow=True
            )
            y += 38

        y += 14
        for ln in pitch_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), ln, font=body_font)
            draw.text((_SAFE_LEFT + 2, y + 2), ln, font=body_font, fill=(0, 0, 0, 195))
            draw.text((_SAFE_LEFT, y), ln, font=body_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 12

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "ABONNE-TOI" if index >= total else "SWIPE →"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_pack_to_files(self, mood: RecoMood, items: list[RecoAnime]) -> tuple[str, list[str]]:
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        total = 1 + len(items)
        cover_path = self._media_dir / f"reco_{tag}_cover.png"
        cover_path.write_bytes(self.render_cover_bytes(mood, items))
        item_paths: list[str] = []
        for idx, item in enumerate(items, start=2):
            out = self._media_dir / f"reco_{tag}_{idx}.png"
            out.write_bytes(self.render_item_bytes(item, mood, index=idx, total=total))
            item_paths.append(str(out))
        return str(cover_path), item_paths
