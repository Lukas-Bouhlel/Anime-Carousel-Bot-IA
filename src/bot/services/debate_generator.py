"""Viral diagonal split-screen VS Debate poster generator ('Tu choisis qui ?')."""

from __future__ import annotations

import io
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.anime_sources import ANILIST_GRAPHQL_URL, MAX_IMAGE_BYTES, _franchise_key
from bot.services.history_tracker import HistoryTracker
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

_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 106
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)

_DEBATE_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(type: ANIME, isAdult: false, sort: [POPULARITY_DESC], status_in: [FINISHED, RELEASING]) {
      title { english romaji }
      siteUrl
      characters(sort: [ROLE, FAVOURITES_DESC], perPage: 1) {
        edges {
          node {
            name { full }
            image { large }
          }
        }
      }
      coverImage { extraLarge large }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class DebateContender:
    """Single anime character/franchise contender for a VS debate slide."""

    name: str
    anime_title: str
    image_bytes: bytes
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class DebateMatchup:
    """Pair of contenders facing off on one diagonal split-screen VS slide."""

    left: DebateContender
    right: DebateContender
    question: str = "TU CHOISIS QUI ?"


async def fetch_debate_matchups(
    count: int = 3,
    *,
    history: HistoryTracker | None = None,
) -> list[DebateMatchup]:
    """Fetch `count` hype anime character VS matchups from AniList with Real-ESRGAN HD art."""
    tracker = history or HistoryTracker()
    body = {"query": _DEBATE_QUERY, "variables": {"perPage": 32}}
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
            resp.raise_for_status()
            nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Debate AniList fetch failed: %s", exc)
        return []

    seen: set[str] = set()
    seeds: list[tuple[str, str, str, str | None]] = []
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        anime_title = str(titles.get("english") or titles.get("romaji") or "").strip()
        fkey = _franchise_key(anime_title) or anime_title.lower()
        if not anime_title or fkey in seen:
            continue
        edges = ((entry.get("characters") or {}).get("edges")) or []
        char_name = anime_title
        img_url = ""
        if isinstance(edges, list) and edges and isinstance(edges[0], dict):
            cnode = edges[0].get("node") or {}
            if isinstance(cnode, dict):
                cname = str(((cnode.get("name") or {}).get("full")) or "").strip()
                cimg = str(((cnode.get("image") or {}).get("large")) or "").strip()
                if cname and cimg.startswith("https://") and "/default." not in cimg.lower():
                    char_name = cname
                    img_url = cimg
        if not img_url:
            cover = entry.get("coverImage") or {}
            img_url = str(cover.get("extraLarge") or cover.get("large") or "").strip()
        if not img_url:
            continue
        seen.add(fkey)
        seeds.append((char_name, anime_title, img_url, str(entry.get("siteUrl") or "").strip() or None))

    needed = count * 2
    if len(seeds) < 2:
        return []
    picked = tracker.pick_fresh(seeds, lambda s: _franchise_key(s[1]) or s[1], bucket="debate", count=needed)

    contenders: list[DebateContender] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        for char_name, anime_title, img_url, source_url in picked:
            try:
                r = await client.get(img_url, timeout=15.0)
                if r.status_code != 200 or len(r.content) > MAX_IMAGE_BYTES:
                    continue
            except httpx.HTTPError:
                continue
            hd, _ = await enhance_image_bytes(r.content, mode="anime", min_width=1080)
            contenders.append(
                DebateContender(
                    name=char_name,
                    anime_title=anime_title,
                    image_bytes=hd,
                    source_url=source_url,
                )
            )

    matchups: list[DebateMatchup] = []
    questions = ("QUI GAGNE EN 1V1 ?", "QUI PRÉFÈRES-TU ?", "MEILLEUR PERSONNAGE ?")
    for idx in range(0, len(contenders) - 1, 2):
        matchups.append(
            DebateMatchup(
                left=contenders[idx],
                right=contenders[idx + 1],
                question=questions[(idx // 2) % len(questions)],
            )
        )
    return matchups


class DebateSlideRenderer:
    """Renders dramatic diagonal split-screen VS debate posters (1080x1920)."""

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

    def render_matchup_bytes(
        self,
        matchup: DebateMatchup,
        *,
        index: int,
        total: int,
    ) -> bytes:
        half_h = SLIDE_HEIGHT // 2 + 120
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 255))

        # Top contender (full width, cropped tightly around face)
        try:
            with Image.open(io.BytesIO(matchup.left.image_bytes)) as raw_a:
                top_art = ImageOps.fit(
                    raw_a.convert("RGB"),
                    (SLIDE_WIDTH, half_h),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.18),
                )
                top_art = ImageEnhance.Color(top_art).enhance(1.12)
                top_art = ImageEnhance.Contrast(top_art).enhance(1.08)
                canvas.paste(top_art.convert("RGBA"), (0, 0))
        except OSError:
            pass

        # Diagonal mask separating top & bottom halves sharply
        y_left = SLIDE_HEIGHT // 2 + 85
        y_right = SLIDE_HEIGHT // 2 - 115
        try:
            with Image.open(io.BytesIO(matchup.right.image_bytes)) as raw_b:
                bot_art = ImageOps.fit(
                    raw_b.convert("RGB"),
                    (SLIDE_WIDTH, SLIDE_HEIGHT - min(y_left, y_right) + 40),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.18),
                )
                bot_art = ImageEnhance.Color(bot_art).enhance(1.12)
                bot_art = ImageEnhance.Contrast(bot_art).enhance(1.08)
                mask = Image.new("L", (SLIDE_WIDTH, SLIDE_HEIGHT), 0)
                ImageDraw.Draw(mask).polygon(
                    [(0, y_left), (SLIDE_WIDTH, y_right), (SLIDE_WIDTH, SLIDE_HEIGHT), (0, SLIDE_HEIGHT)],
                    fill=255,
                )
                full_b = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
                full_b.paste(bot_art.convert("RGBA"), (0, min(y_left, y_right) - 40))
                canvas.paste(full_b, (0, 0), mask)
        except OSError:
            pass

        # Top & bottom dark vignettes for razor-sharp label legibility
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(440):
            t = 1.0 - y / 440
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(205 * (t**1.3))))
        for y in range(1180, SLIDE_HEIGHT):
            t = min(1.0, (y - 1180) / 420)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)

        # Glowing vivid red diagonal slash between the two halves
        glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(glow).line([(0, y_left), (SLIDE_WIDTH, y_right)], fill=(*_VIVID_RED, 220), width=28)
        canvas = Image.alpha_composite(canvas, glow.filter(ImageFilter.GaussianBlur(radius=18)))
        canvas = Image.alpha_composite(
            canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=index * 53, intensity=5)
        )

        draw = ImageDraw.Draw(canvas)
        draw.line([(0, y_left), (SLIDE_WIDTH, y_right)], fill=(*_VIVID_RED, 255), width=10)

        # Explosive central VS emblem
        cx, cy = SLIDE_WIDTH // 2, (y_left + y_right) // 2
        r = 78
        draw.ellipse([cx - r - 6, cy - r - 6, cx + r + 6, cy + r + 6], fill=(*_VIVID_RED, 255))
        draw.ellipse([cx - r + 2, cy - r + 2, cx + r - 2, cy + r - 2], fill=(*_BG_OBSIDIAN, 255))
        vs_font = _load_font(68, "impact", self._fonts_dir)
        draw.text((cx, cy - 2), "VS", font=vs_font, fill=(255, 255, 255, 255), anchor="mm")

        kicker_font = _load_font(25, "semibold", self._fonts_dir)
        pill_font = _load_font(22, "display", self._fonts_dir)
        name_font = _load_font(64, "impact", self._fonts_dir)
        sub_font = _load_font(24, "semibold", self._fonts_dir)
        wm_font = _load_font(26, "semibold", self._fonts_dir)

        # Top safe bar
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 11, _SAFE_TOP + 24], fill=(*_VIVID_RED, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 24, _SAFE_TOP + 4),
            matchup.question,
            kicker_font,
            (255, 255, 255, 245),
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
            fill=(12, 14, 22, 190),
            outline=(255, 255, 255, 85),
            width=1,
        )
        draw.text((px2 - pw // 2, _SAFE_TOP + 17), p_txt, font=pill_font, fill=(255, 255, 255, 248), anchor="mm")

        # Contender A label (upper left safe area)
        a_lines = _wrap_to_pixel_width(draw, matchup.left.name.upper(), name_font, 760)[:2]
        ay = _SAFE_TOP + 62
        for ln in a_lines:
            bbox = draw.textbbox((_SAFE_LEFT, ay), ln, font=name_font)
            draw.text((_SAFE_LEFT + 4, ay + 4), ln, font=name_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, ay), ln, font=name_font, fill=(255, 255, 255, 255))
            ay = int(bbox[3]) + 6
        _draw_tracked_text(
            draw, (_SAFE_LEFT, ay + 4), matchup.left.anime_title.upper()[:28], sub_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        # Contender B label (lower left safe area, right above hairline footer)
        b_lines = _wrap_to_pixel_width(draw, matchup.right.name.upper(), name_font, _CONTENT_W)[:2]
        fy = _SAFE_BOTTOM - 36
        by = fy - 62 - len(b_lines) * 66
        _draw_tracked_text(
            draw, (_SAFE_LEFT, by - 30), matchup.right.anime_title.upper()[:28], sub_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )
        for ln in b_lines:
            bbox = draw.textbbox((_SAFE_LEFT, by), ln, font=name_font)
            draw.text((_SAFE_LEFT + 4, by + 4), ln, font=name_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, by), ln, font=name_font, fill=(255, 255, 255, 255))
            by = int(bbox[3]) + 6

        draw.line([(_SAFE_LEFT, fy - 18), (_SAFE_LEFT + _CONTENT_W, fy - 18)], fill=(255, 255, 255, 55), width=1)
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(255, 255, 255, 215), anchor="lt")
        cta = "SWIPE →" if index < total else "VOTE EN COMM'"
        cw = _measure_tracked_width(draw, cta, wm_font, tracking=2)
        _draw_tracked_text(
            draw, (_SAFE_LEFT + _CONTENT_W - cw, fy), cta, wm_font, (*_VIVID_RED, 255), tracking=2, shadow=True
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_matchups_to_files(self, matchups: list[DebateMatchup]) -> list[str]:
        self._media_dir.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        total = len(matchups)
        paths: list[str] = []
        for idx, m in enumerate(matchups, start=1):
            out = self._media_dir / f"debate_{tag}_{idx}.png"
            out.write_bytes(self.render_matchup_bytes(m, index=idx, total=total))
            paths.append(str(out))
        return paths
