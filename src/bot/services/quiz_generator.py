"""Viral 'Devinez l'Anime' Quiz carousel generator (blurred clue -> crisp 4K reveal)."""

from __future__ import annotations

import io
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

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

_QUIZ_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(type: ANIME, isAdult: false, sort: [POPULARITY_DESC], status_in: [FINISHED, RELEASING]) {
      title { english romaji }
      seasonYear
      episodes
      averageScore
      genres
      siteUrl
      studios(isMain: true) { nodes { name } }
      coverImage { extraLarge large }
    }
  }
}
"""

_GENRE_FR: Final[dict[str, str]] = {
    "Action": "Action",
    "Adventure": "Aventure",
    "Comedy": "Comédie",
    "Drama": "Drame",
    "Fantasy": "Fantaisie",
    "Horror": "Horreur",
    "Mystery": "Mystère",
    "Psychological": "Psychologique",
    "Romance": "Romance",
    "Sci-Fi": "Sci-Fi",
    "Slice of Life": "Tranche de vie",
    "Sports": "Sport",
    "Supernatural": "Surnaturel",
    "Thriller": "Thriller",
}


@dataclass(frozen=True, slots=True)
class QuizRound:
    """Single verified AniList anime round (Question clue slide + 4K Reveal slide)."""

    title: str
    year: int | None
    studio: str | None
    episodes: int | None
    score: int | None
    genre_label: str
    source_url: str | None
    image_bytes: bytes


@dataclass(frozen=True, slots=True)
class _QuizSeed:
    title: str
    year: int | None
    studio: str | None
    episodes: int | None
    score: int | None
    genre_label: str
    source_url: str | None
    image_url: str | None


async def _fetch_quiz_seeds(
    *,
    limit: int = 30,
    http_client: httpx.AsyncClient | None = None,
) -> list[_QuizSeed]:
    body = {"query": _QUIZ_QUERY, "variables": {"perPage": limit}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Quiz AniList fetch failed: %s", exc)
        return []

    seen: set[str] = set()
    seeds: list[_QuizSeed] = []
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        fkey = _franchise_key(title) or title.lower()
        if not title or fkey in seen:
            continue
        cover = entry.get("coverImage") or {}
        img_url = str(cover.get("extraLarge") or cover.get("large") or "").strip() or None
        if not img_url:
            continue
        seen.add(fkey)
        studios = (entry.get("studios") or {}).get("nodes") or []
        studio = (
            str(studios[0]["name"]).strip()
            if isinstance(studios, list) and studios and isinstance(studios[0], dict) and studios[0].get("name")
            else None
        )
        genres = entry.get("genres") or []
        g_fr = _GENRE_FR.get(str(genres[0]), str(genres[0])) if isinstance(genres, list) and genres else "Anime"
        seeds.append(
            _QuizSeed(
                title=title,
                year=int(entry["seasonYear"]) if isinstance(entry.get("seasonYear"), int) else None,
                studio=studio,
                episodes=int(entry["episodes"]) if isinstance(entry.get("episodes"), int) else None,
                score=int(entry["averageScore"]) if isinstance(entry.get("averageScore"), int) else None,
                genre_label=g_fr,
                source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
                image_url=img_url,
            )
        )
    return seeds


async def fetch_quiz_rounds(
    rounds: int = 3,
    *,
    history: HistoryTracker | None = None,
) -> list[QuizRound]:
    """Fetch `rounds` fresh iconic anime with HD posters (Kitsu + Real-ESRGAN) for the quiz."""
    tracker = history or HistoryTracker()
    seeds = await _fetch_quiz_seeds(limit=30)
    if not seeds:
        return []
    picked = tracker.pick_fresh(seeds, lambda s: _franchise_key(s.title) or s.title, bucket="quiz", count=rounds)
    built: list[QuizRound] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        for seed in picked:
            kitsu = await fetch_kitsu_poster_url(seed.title, year=seed.year, http_client=client)
            img_bytes: bytes | None = None
            for url in (kitsu, seed.image_url):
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
            hd_bytes, _ = await enhance_image_bytes(img_bytes, mode="anime", min_width=1080)
            built.append(
                QuizRound(
                    title=seed.title,
                    year=seed.year,
                    studio=seed.studio,
                    episodes=seed.episodes,
                    score=seed.score,
                    genre_label=seed.genre_label,
                    source_url=seed.source_url,
                    image_bytes=hd_bytes,
                )
            )
    return built


class QuizSlideRenderer:
    """Renders high-retention blurred-clue -> crisp-4K-reveal quiz slides (1080x1920)."""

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

    def _base_bg(self, image_bytes: bytes, *, blur_radius: float) -> Image.Image:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (SLIDE_WIDTH, SLIDE_HEIGHT),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.22),
            )
            if blur_radius > 0:
                fitted = fitted.filter(ImageFilter.GaussianBlur(radius=blur_radius))
                fitted = ImageEnhance.Brightness(fitted).enhance(0.76)
            else:
                fitted = ImageEnhance.Color(fitted).enhance(1.12)
                fitted = ImageEnhance.Contrast(fitted).enhance(1.07)
            return fitted.convert("RGBA")

    def render_question_bytes(
        self,
        rnd: QuizRound,
        *,
        round_index: int,
        total_rounds: int,
        slide_index: int,
        total_slides: int,
    ) -> bytes:
        canvas = self._base_bg(rnd.image_bytes, blur_radius=28.0)

        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(175 * (t**1.2))))
        for y in range(720, SLIDE_HEIGHT):
            t = min(1.0, (y - 720) / 560)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(238 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=round_index * 19, intensity=6)
        )
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(25, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        qmark_font = _load_font(340, "impact", self._fonts_dir)
        title_font = _load_font(82, "impact", self._fonts_dir)
        clue_lbl_font = _load_font(19, "semibold", self._fonts_dir)
        clue_val_font = _load_font(30, "semibold", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        # Giant iconic mystery "?" centered over the blurred artwork
        qm_layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        qm_draw = ImageDraw.Draw(qm_layer)
        qm_draw.text((SLIDE_WIDTH // 2 + 6, 566), "?", font=qmark_font, fill=(0, 0, 0, 150), anchor="mm")
        qm_draw.text((SLIDE_WIDTH // 2, 560), "?", font=qmark_font, fill=(*_VIVID_RED, 230), anchor="mm")
        canvas = Image.alpha_composite(canvas, qm_layer)
        draw = ImageDraw.Draw(canvas)

        # Top safe bar
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            f"QUIZ ANIME · #{round_index}/{total_rounds}",
            kicker_font,
            (255, 255, 255, 240),
            tracking=3,
            shadow=True,
        )
        p_txt = f"{slide_index:02d} / {total_slides:02d}"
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

        # Clue stack inside safe zone
        clues = [
            ("GENRE", rnd.genre_label),
            ("ANNÉE", str(rnd.year) if rnd.year else "Culte"),
            ("STUDIO", (rnd.studio or "Célèbre").upper()[:14]),
        ]
        y = 890
        _draw_tracked_text(
            draw, (_SAFE_LEFT, y), "DEVINE L'ANIME !", kicker_font, (*_VIVID_RED, 255), tracking=4, shadow=True
        )
        y += 42
        for line in _wrap_to_pixel_width(draw, "TU RECONNAIS CETTE AFFICHE ?", title_font, _CONTENT_W)[:2]:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8

        # 3 clean clue cards side-by-side
        y += 28
        gap = 18
        card_w = (_CONTENT_W - gap * 2) // 3
        card_h = 104
        for idx, (lbl, val) in enumerate(clues):
            cx = _SAFE_LEFT + idx * (card_w + gap)
            draw.rounded_rectangle(
                [cx, y, cx + card_w, y + card_h],
                radius=14,
                fill=(18, 20, 30, 225),
                outline=(*_VIVID_RED, 165),
                width=2,
            )
            _draw_tracked_text(draw, (cx + 18, y + 18), lbl, clue_lbl_font, (*_VIVID_RED, 255), tracking=2)
            draw.text((cx + 18, y + 48), val, font=clue_val_font, fill=(255, 255, 255, 255))

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "RÉPONSE →"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_answer_bytes(
        self,
        rnd: QuizRound,
        *,
        round_index: int,
        total_rounds: int,
        slide_index: int,
        total_slides: int,
    ) -> bytes:
        canvas = self._base_bg(rnd.image_bytes, blur_radius=0.0)

        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(300):
            t = 1.0 - y / 300
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(218 * (t**1.15))))
        for y in range(860, SLIDE_HEIGHT):
            t = min(1.0, (y - 860) / 540)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=round_index * 31, intensity=5)
        )
        draw = ImageDraw.Draw(canvas)

        kicker_font = _load_font(25, "semibold", self._fonts_dir)
        badge_font = _load_font(24, "display", self._fonts_dir)
        title_font = _load_font(84, "impact", self._fonts_dir)
        meta_font = _load_font(30, "semibold", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_EMERALD, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            f"RÉPONSE · #{round_index}/{total_rounds}",
            kicker_font,
            (255, 255, 255, 250),
            tracking=3,
            shadow=True,
        )
        p_txt = f"{slide_index:02d} / {total_slides:02d}"
        pbox = draw.textbbox((0, 0), p_txt, font=badge_font)
        pw = int(pbox[2] - pbox[0]) + 34
        px2 = SLIDE_WIDTH - _SAFE_RIGHT
        draw.rounded_rectangle(
            [px2 - pw, _SAFE_TOP - 4, px2, _SAFE_TOP + 38],
            radius=19,
            fill=(*_EMERALD, 240),
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), p_txt, font=badge_font, fill=(10, 14, 18, 255), anchor="mm")

        title_upper = rnd.title.strip().upper()
        title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)
        if len(title_lines) > 2:
            title_font = _load_font(64, "impact", self._fonts_dir)
            title_lines = _wrap_to_pixel_width(draw, title_upper, title_font, _CONTENT_W)[:3]
        title_h = _measure_block_height(draw, title_lines, title_font, 8)
        meta_parts = [p for p in (
            f"NOTE {rnd.score}/100" if rnd.score else None,
            str(rnd.year) if rnd.year else None,
            f"{rnd.episodes} ÉP." if rnd.episodes else None,
            rnd.studio.upper() if rnd.studio else None,
        ) if p]
        meta_txt = "  •  ".join(meta_parts)
        is_last = slide_index >= total_slides
        challenge = f"Commente ton score /{total_rounds} !" if is_last else "Prêt pour la manche suivante ?"
        stack_h = 44 + title_h + 26 + 44 + 44 + 54
        y = max(_SAFE_TOP + 440, _SAFE_BOTTOM - stack_h)

        _draw_tracked_text(
            draw, (_SAFE_LEFT, y), "C'ÉTAIT...", kicker_font, (*_EMERALD, 255), tracking=4, shadow=True
        )
        y += 42
        for line in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 4, y + 4), line, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 8
        y += 16
        if meta_txt:
            draw.text((_SAFE_LEFT, y), meta_txt, font=meta_font, fill=(242, 245, 250, 250))
            y += 44
        draw.text((_SAFE_LEFT, y), challenge, font=meta_font, fill=(*_VIVID_RED, 255))

        fy = _SAFE_BOTTOM - 36
        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 52), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "ABONNE-TOI" if is_last else "SWIPE →"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_rounds_to_files(self, rounds: list[QuizRound]) -> list[tuple[QuizRound, str, str]]:
        """Render each round's `(question_path, answer_path)` PNG pair under `media_dir`."""
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        total_rounds = len(rounds)
        total_slides = total_rounds * 2
        out: list[tuple[QuizRound, str, str]] = []
        for idx, rnd in enumerate(rounds, start=1):
            q_idx = idx * 2 - 1
            a_idx = idx * 2
            qp = self._media_dir / f"quiz_{tag}_{idx}q.png"
            ap = self._media_dir / f"quiz_{tag}_{idx}a.png"
            qp.write_bytes(
                self.render_question_bytes(
                    rnd, round_index=idx, total_rounds=total_rounds, slide_index=q_idx, total_slides=total_slides
                )
            )
            ap.write_bytes(
                self.render_answer_bytes(
                    rnd, round_index=idx, total_rounds=total_rounds, slide_index=a_idx, total_slides=total_slides
                )
            )
            out.append((rnd, str(qp), str(ap)))
        return out
