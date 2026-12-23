"""Daily obituary checker (Anime News Network RSS) and black-and-white Tribute slide renderer."""

from __future__ import annotations

import html
import io
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.slide_renderer import (
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    _add_subtle_film_grain,
    _draw_tracked_text,
    _load_font,
    _measure_block_height,
    _wrap_to_pixel_width,
)

logger = logging.getLogger(__name__)

ANN_RSS_URL: Final[str] = "https://www.animenewsnetwork.com/all/rss.xml?ann-edition=w"
_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 106
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1495

_DEATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(passes away|passed away|dies at|dead at|obituary|mourns|death of)\b",
    re.IGNORECASE,
)
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class TributeCandidate:
    """Verified news item about a mangaka, director, or seiyū passing."""

    person_name: str
    headline: str
    summary: str
    passing_date: date
    source_url: str | None = None
    image_bytes: bytes | None = None


def _extract_person_name(headline: str) -> str:
    """Extract a clean person name from typical ANN obituary headlines."""
    cleaned = html.unescape(headline).strip()
    for sep in (" Passes Away", " passes away", " Dies ", " dies ", " Dead ", ","):
        if sep in cleaned:
            candidate = cleaned.split(sep, 1)[0].strip()
            # Strip role prefixes like "Voice Actor " or "Manga Creator "
            candidate = re.sub(
                r"^(?:Veteran\s+)?(?:Voice Actor|Voice Actress|Manga Creator|Mangaka|Anime Director|Director|Composer|Illustrator|Author)\s+",
                "",
                candidate,
                flags=re.IGNORECASE,
            ).strip()
            if candidate:
                return candidate[:60]
    return cleaned[:60]


def parse_ann_tributes(
    rss_xml: str,
    *,
    target_date: date | None = None,
    max_age_days: int = 2,
) -> list[TributeCandidate]:
    """Parse Anime News Network RSS XML and keep only recent obituary items."""
    ref_date = target_date or date.today()
    try:
        root = ET.fromstring(rss_xml)
    except ET.ParseError as exc:
        logger.warning("Failed to parse ANN RSS XML: %s", exc)
        return []

    found: list[TributeCandidate] = []
    for item in root.findall(".//item"):
        raw_title = (item.findtext("title") or "").strip()
        raw_desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip() or None
        pub_raw = (item.findtext("pubDate") or "").strip()

        combined = f"{raw_title} {raw_desc}"
        if not _DEATH_RE.search(combined):
            continue

        item_date = ref_date
        if pub_raw:
            try:
                parsed_dt = parsedate_to_datetime(pub_raw)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                item_date = parsed_dt.astimezone(timezone.utc).date()
            except (TypeError, ValueError):
                item_date = ref_date

        if abs((ref_date - item_date).days) > max_age_days:
            continue

        clean_summary = " ".join(_TAG_RE.sub(" ", html.unescape(raw_desc)).split())
        found.append(
            TributeCandidate(
                person_name=_extract_person_name(raw_title),
                headline=html.unescape(raw_title),
                summary=clean_summary[:320],
                passing_date=item_date,
                source_url=link,
            )
        )
    return found


async def fetch_today_tributes(
    *,
    target_date: date | None = None,
    max_age_days: int = 2,
    http_client: httpx.AsyncClient | None = None,
) -> list[TributeCandidate]:
    """Check Anime News Network RSS for verified mangaka/seiyū passing news."""
    try:
        if http_client is not None:
            resp = await http_client.get(ANN_RSS_URL, timeout=15.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(ANN_RSS_URL, timeout=15.0)
        resp.raise_for_status()
        return parse_ann_tributes(resp.text, target_date=target_date, max_age_days=max_age_days)
    except httpx.HTTPError as exc:
        logger.warning("ANN RSS fetch failed: %s", exc)
        return []


_FR_MONTHS_LOWER: Final[dict[int, str]] = {
    1: "janvier",
    2: "février",
    3: "mars",
    4: "avril",
    5: "mai",
    6: "juin",
    7: "juillet",
    8: "août",
    9: "septembre",
    10: "octobre",
    11: "novembre",
    12: "décembre",
}


def format_french_date(d: date) -> str:
    return f"{d.day} {_FR_MONTHS_LOWER.get(d.month, str(d.month))} {d.year}"


class TributeSlideRenderer:
    """Sober, respectful 100% black-and-white 1080x1920 tribute poster (1 slide per person)."""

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

    def render_bytes(
        self,
        *,
        person_name: str,
        tribute_message: str,
        passing_date: date,
        image_bytes: bytes | None = None,
    ) -> bytes:
        """Render a single black-and-white tribute slide as PNG bytes."""
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 8, 10, 255))

        if image_bytes:
            try:
                with Image.open(io.BytesIO(image_bytes)) as raw:
                    gray = ImageOps.grayscale(raw.convert("RGB"))
                    gray = ImageEnhance.Contrast(gray).enhance(1.12)
                    bw = gray.convert("RGB")

                    hero_h = 1040
                    hero = ImageOps.fit(
                        bw,
                        (SLIDE_WIDTH, hero_h),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.22),
                    ).filter(ImageFilter.UnsharpMask(radius=1.0, percent=120, threshold=2))

                    hero_rgba = hero.convert("RGBA")
                    mask = Image.new("L", (SLIDE_WIDTH, hero_h), 255)
                    mdraw = ImageDraw.Draw(mask)
                    fade_start = int(hero_h * 0.42)
                    span = max(1, hero_h - fade_start)
                    for i in range(span):
                        t = i / span
                        smooth = t * t * (3.0 - 2.0 * t)
                        mdraw.line([(0, fade_start + i), (SLIDE_WIDTH, fade_start + i)], fill=int(255 * (1.0 - smooth)))
                    hero_rgba.putalpha(mask)
                    canvas.alpha_composite(hero_rgba, dest=(0, 0))
            except OSError:
                pass

        # Soft pure black top/bottom vignette + subtle silver film grain
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(280):
            t = 1.0 - y / 280
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(6, 6, 8, int(170 * (t**1.4))))
        for y in range(680, SLIDE_HEIGHT):
            t = min(1.0, (y - 680) / 480)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(6, 6, 8, int(242 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=7, intensity=12))

        draw = ImageDraw.Draw(canvas)
        kicker_font = _load_font(22, "semibold", self._fonts_dir)
        title_font = _load_font(60, "title", self._fonts_dir)
        body_font = _load_font(33, "body", self._fonts_dir)
        date_font = _load_font(32, "semibold", self._fonts_dir)
        wm_font = _load_font(24, "semibold", self._fonts_dir)

        # Minimal top label strictly inside TikTok safe zone
        draw.ellipse([_SAFE_LEFT, _SAFE_TOP + 13, _SAFE_LEFT + 9, _SAFE_TOP + 22], fill=(215, 215, 220, 255))
        _draw_tracked_text(
            draw,
            (_SAFE_LEFT + 22, _SAFE_TOP + 4),
            "EN MÉMOIRE",
            kicker_font,
            (225, 225, 230, 220),
            tracking=5,
            shadow=True,
        )

        # Bottom-anchored sober B&W tribute block
        headline = f"Hommage à {person_name.strip()}"
        title_lines = _wrap_to_pixel_width(draw, headline, title_font, _CONTENT_W)
        body_lines = _wrap_to_pixel_width(draw, tribute_message.strip(), body_font, _CONTENT_W)
        date_str = format_french_date(passing_date)

        title_h = _measure_block_height(draw, title_lines, title_font, 10)
        body_h = _measure_block_height(draw, body_lines, body_font, 11)
        stack_h = 34 + 14 + title_h + 24 + body_h + 32 + 46 + 44 + 44
        y = max(_SAFE_TOP + 360, _SAFE_BOTTOM - stack_h)

        _draw_tracked_text(
            draw,
            (_SAFE_LEFT, y),
            "HOMMAGE",
            kicker_font,
            (185, 185, 192, 240),
            tracking=6,
            shadow=True,
        )
        y += 42

        for line in title_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=title_font)
            draw.text((_SAFE_LEFT + 3, y + 3), line, font=title_font, fill=(0, 0, 0, 220))
            draw.text((_SAFE_LEFT, y), line, font=title_font, fill=(255, 255, 255, 255))
            y = int(bbox[3]) + 10

        # Sober silver hairline rule
        y += 10
        draw.line([(_SAFE_LEFT, y), (_SAFE_LEFT + 110, y)], fill=(210, 210, 215, 230), width=4)
        y += 28

        for line in body_lines:
            bbox = draw.textbbox((_SAFE_LEFT, y), line, font=body_font)
            draw.text((_SAFE_LEFT, y), line, font=body_font, fill=(230, 230, 235, 248))
            y = int(bbox[3]) + 11

        # Date of passing
        y += 22
        draw.text((_SAFE_LEFT, y), f"†  {date_str}", font=date_font, fill=(195, 195, 202, 245))
        y += 58

        # Hairline footer
        draw.line([(_SAFE_LEFT, y), (_SAFE_LEFT + _CONTENT_W, y)], fill=(255, 255, 255, 48), width=1)
        fy = y + 18
        draw.text((_SAFE_LEFT, fy), self._handle, font=wm_font, fill=(220, 220, 225, 195), anchor="lt")
        draw.text(
            (_SAFE_LEFT + _CONTENT_W, fy),
            "REPOSE EN PAIX",
            font=wm_font,
            fill=(190, 190, 198, 210),
            anchor="rt",
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_to_file(
        self,
        *,
        person_name: str,
        tribute_message: str,
        passing_date: date,
        image_bytes: bytes | None = None,
    ) -> str:
        png = self.render_bytes(
            person_name=person_name,
            tribute_message=tribute_message,
            passing_date=passing_date,
            image_bytes=image_bytes,
        )
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"tribute_{uuid.uuid4().hex[:8]}.png"
        out_path.write_bytes(png)
        return str(out_path)
