"""Daily obituary checker (ANN RSS), AniList Staff portrait/works fetcher & B&W Tribute renderer."""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.anime_sources import ANILIST_GRAPHQL_URL, MAX_IMAGE_BYTES, _franchise_key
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

ANN_RSS_URL: Final[str] = "https://www.animenewsnetwork.com/all/rss.xml?ann-edition=w"
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1500
_CRIMSON_PILL: Final[tuple[int, int, int]] = (196, 30, 42)

_DEATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(passes away|passed away|dies at|dead at|obituary|mourns|death of)\b",
    re.IGNORECASE,
)
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")

_STAFF_SEARCH_QUERY: Final[str] = """
query ($search: String) {
  Staff(search: $search) {
    name {
      full
    }
    image {
      large
    }
    dateOfBirth {
      year
    }
    dateOfDeath {
      year
      month
      day
    }
    staffMedia(sort: [POPULARITY_DESC], perPage: 6) {
      nodes {
        type
        title {
          english
          romaji
        }
        coverImage {
          large
          extraLarge
        }
      }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class TributeCandidate:
    """Verified news item about a mangaka, director, or seiyū passing."""

    person_name: str
    headline: str
    summary: str
    passing_date: date
    source_url: str | None = None
    image_bytes: bytes | None = None
    birth_year: int | None = None
    work_images: tuple[bytes, ...] = ()
    work_titles: tuple[str, ...] = ()


def _extract_person_name(headline: str) -> str:
    """Extract a clean person name from typical ANN obituary headlines."""
    cleaned = html.unescape(headline).strip()
    for sep in (" Passes Away", " passes away", " Dies ", " dies ", " Dead ", ","):
        if sep in cleaned:
            candidate = cleaned.split(sep, 1)[0].strip()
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

        if not _DEATH_RE.search(f"{raw_title} {raw_desc}"):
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


async def _download_bytes(client: httpx.AsyncClient, url: str) -> bytes | None:
    if not url.startswith(("http://", "https://")):
        return None
    try:
        r = await client.get(url, timeout=15.0)
        if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
            return r.content
    except httpx.HTTPError:
        pass
    return None


async def fetch_staff_tribute_assets(
    person_name: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[bytes | None, int | None, date | None, tuple[bytes, ...], tuple[str, ...]]:
    """Fetch real mangaka/seiyū photo, birth/death year, and top 3 iconic works via AniList Staff."""
    body = {"query": _STAFF_SEARCH_QUERY, "variables": {"search": person_name}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=15.0)
            resp.raise_for_status()
            payload = resp.json()
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=15.0)
                resp.raise_for_status()
                payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("AniList Staff search failed for %r: %s", person_name, exc)
        return None, None, None, (), ()

    staff = (payload.get("data") or {}).get("Staff")
    if not isinstance(staff, dict):
        return None, None, None, (), ()

    dob = staff.get("dateOfBirth") or {}
    birth_year = int(dob["year"]) if isinstance(dob.get("year"), int) else None

    dod = staff.get("dateOfDeath") or {}
    death_date: date | None = None
    if isinstance(dod.get("year"), int) and isinstance(dod.get("month"), int) and isinstance(dod.get("day"), int):
        try:
            death_date = date(dod["year"], dod["month"], dod["day"])
        except ValueError:
            death_date = None

    portrait_url = str(((staff.get("image") or {}).get("large")) or "").strip() or None
    media_nodes = ((staff.get("staffMedia") or {}).get("nodes")) or []

    # Collect up to 3 distinct franchises (deduped with _franchise_key)
    work_urls: list[str] = []
    work_titles: list[str] = []
    seen_keys: set[str] = set()
    for node in media_nodes:
        if not isinstance(node, dict):
            continue
        titles = node.get("title") or {}
        t = str(titles.get("english") or titles.get("romaji") or "").strip()
        cover = node.get("coverImage") or {}
        c_url = str(cover.get("extraLarge") or cover.get("large") or "").strip()
        fkey = _franchise_key(t) or t.lower()
        if not t or not c_url or fkey in seen_keys:
            continue
        seen_keys.add(fkey)
        work_titles.append(t)
        work_urls.append(c_url)
        if len(work_urls) >= 3:
            break

    async with httpx.AsyncClient(follow_redirects=True) as dl_client:
        portrait_task = _download_bytes(dl_client, portrait_url) if portrait_url else asyncio.sleep(0, result=None)
        work_tasks = [_download_bytes(dl_client, u) for u in work_urls]
        results = await asyncio.gather(portrait_task, *work_tasks)

    portrait_bytes = results[0] if isinstance(results[0], bytes) else None
    work_bytes = tuple(b for b in results[1:] if isinstance(b, bytes))
    return portrait_bytes, birth_year, death_date, work_bytes, tuple(work_titles)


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


def _make_circular_medallion(image_bytes: bytes, size: int = 236, ring: int = 7) -> Image.Image | None:
    """Create a crisp circular color work medallion with a clean white border ring."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (size, size),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.25),
            )
            fitted = ImageEnhance.Contrast(fitted).enhance(1.08)
            fitted = fitted.filter(ImageFilter.UnsharpMask(radius=1.0, percent=125, threshold=2))
    except OSError:
        return None

    total = size + ring * 2
    out = Image.new("RGBA", (total, total), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(out)
    # Soft drop shadow ring
    odraw.ellipse([0, 0, total - 1, total - 1], fill=(255, 255, 255, 255))

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, size - 1, size - 1], fill=255)
    out.paste(fitted.convert("RGBA"), (ring, ring), mask)
    return out


class TributeSlideRenderer:
    """Sober iconic 1080x1920 memorial poster: real B&W portrait + circular work medallions + red year pill."""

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
        birth_year: int | None = None,
        work_images: tuple[bytes, ...] = (),
    ) -> bytes:
        """Render the iconic B&W tribute poster inspired by editorial memorial covers."""
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (12, 12, 14, 255))

        if image_bytes:
            try:
                with Image.open(io.BytesIO(image_bytes)) as raw:
                    gray = ImageOps.grayscale(raw.convert("RGB"))
                    gray = ImageEnhance.Contrast(gray).enhance(1.16)
                    bw = gray.convert("RGB")
                    # Keep the real portrait sharp in the upper 1120px melting smoothly into pure black
                    hero_h = 1120
                    portrait = ImageOps.fit(
                        bw,
                        (SLIDE_WIDTH, hero_h),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.22),
                    ).filter(ImageFilter.UnsharpMask(radius=1.0, percent=125, threshold=2))
                    p_rgba = portrait.convert("RGBA")
                    pmask = Image.new("L", (SLIDE_WIDTH, hero_h), 255)
                    pmdraw = ImageDraw.Draw(pmask)
                    fade_start = int(hero_h * 0.62)
                    span = max(1, hero_h - fade_start)
                    for i in range(span):
                        t = i / span
                        smooth = t * t * (3.0 - 2.0 * t)
                        pmdraw.line([(0, fade_start + i), (SLIDE_WIDTH, fade_start + i)], fill=int(255 * (1.0 - smooth)))
                    p_rgba.putalpha(pmask)
                    canvas.alpha_composite(p_rgba, dest=(0, 0))
            except OSError:
                pass

        # Soft monochrome dark vignette so text & medallions pop cleanly
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(250):
            t = 1.0 - y / 250
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 8, 10, int(130 * (t**1.3))))
        for y in range(880, SLIDE_HEIGHT):
            t = min(1.0, (y - 880) / 420)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(10, 10, 12, int(238 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=19, intensity=12))

        draw = ImageDraw.Draw(canvas)
        center_x = SLIDE_WIDTH // 2

        rip_font = _load_font(38, "title", self._fonts_dir)
        name_font = _load_font(82, "title", self._fonts_dir)
        pill_font = _load_font(40, "title", self._fonts_dir)
        sub_font = _load_font(26, "body", self._fonts_dir)
        wm_font = _load_font(24, "semibold", self._fonts_dir)

        # Up to 3 circular color medallions showcasing their distinct iconic works (below the face!)
        medallions: list[Image.Image] = []
        med_size = 216 if len(work_images) >= 3 else (246 if len(work_images) == 2 else 264)
        for wb in work_images[:3]:
            med = _make_circular_medallion(wb, size=med_size, ring=6)
            if med is not None:
                medallions.append(med)

        # Bottom-anchored centered composition strictly inside TikTok safe zone
        upper_name = person_name.strip().upper()
        name_lines = _wrap_to_pixel_width(draw, upper_name, name_font, 940)
        if len(name_lines) > 1:
            name_font = _load_font(64, "title", self._fonts_dir)
            name_lines = _wrap_to_pixel_width(draw, upper_name, name_font, 940)[:2]

        med_y = 925
        if medallions:
            overlap = 12
            total_w = sum(m.width for m in medallions) - overlap * (len(medallions) - 1)
            mx = center_x - total_w // 2
            for med in medallions:
                sh = Image.new("RGBA", (med.width + 24, med.height + 24), (0, 0, 0, 0))
                ImageDraw.Draw(sh).ellipse([12, 16, 12 + med.width, 16 + med.height], fill=(0, 0, 0, 145))
                sh = sh.filter(ImageFilter.GaussianBlur(radius=10))
                canvas.alpha_composite(sh, dest=(mx - 12, med_y - 12))
                canvas.alpha_composite(med, dest=(mx, med_y))
                mx += med.width - overlap
            draw = ImageDraw.Draw(canvas)
            y = med_y + medallions[0].height + 26
        else:
            y = 1040

        # Tracked "REPOSE EN PAIX"
        rip_txt = "REPOSE EN PAIX"
        rw = _measure_tracked_width(draw, rip_txt, rip_font, tracking=4)
        _draw_tracked_text(
            draw,
            (center_x - rw // 2, y),
            rip_txt,
            rip_font,
            (255, 255, 255, 245),
            tracking=4,
            shadow=True,
        )
        y += 50

        # HUGE centered white uppercase name
        for line in name_lines:
            bbox = draw.textbbox((0, 0), line, font=name_font)
            draw.text((center_x + 4, y + 4), line, font=name_font, fill=(0, 0, 0, 210), anchor="mt")
            draw.text((center_x, y), line, font=name_font, fill=(255, 255, 255, 255), anchor="mt")
            y += int(bbox[3] - bbox[1]) + 16

        # Crimson date pill: "1966 - 2021" (or "† 23 décembre 2026")
        y += 10
        date_pill = f"{birth_year} - {passing_date.year}" if birth_year else f"† {format_french_date(passing_date)}"
        pbox = draw.textbbox((0, 0), date_pill, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 52
        ph = 60
        draw.rounded_rectangle(
            [center_x - pw // 2, y, center_x + pw // 2, y + ph],
            radius=8,
            fill=(*_CRIMSON_PILL, 250),
        )
        draw.text((center_x, y + ph // 2), date_pill, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")
        y += ph + 20

        # Concise 1-2 line sober tribute line (e.g. "Auteur de Berserk")
        if tribute_message.strip():
            msg_lines = _wrap_to_pixel_width(draw, tribute_message.strip(), sub_font, 860)[:2]
            for ln in msg_lines:
                draw.text((center_x + 2, y + 2), ln, font=sub_font, fill=(0, 0, 0, 195), anchor="mt")
                draw.text((center_x, y), ln, font=sub_font, fill=(235, 235, 240, 245), anchor="mt")
                y += 34

        # Subtle centered watermark cleanly tucked right beneath the tribute line
        wm_y = min(_SAFE_BOTTOM - 8, y + 18)
        draw.text((center_x, wm_y), self._handle, font=wm_font, fill=(255, 255, 255, 175), anchor="mt")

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
        birth_year: int | None = None,
        work_images: tuple[bytes, ...] = (),
    ) -> str:
        png = self.render_bytes(
            person_name=person_name,
            tribute_message=tribute_message,
            passing_date=passing_date,
            image_bytes=image_bytes,
            birth_year=birth_year,
            work_images=work_images,
        )
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"tribute_{uuid.uuid4().hex[:8]}.png"
        out_path.write_bytes(png)
        return str(out_path)
