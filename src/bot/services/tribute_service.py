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
    characters(sort: [FAVOURITES_DESC], perPage: 8) {
      nodes {
        name {
          full
        }
        image {
          large
        }
        media(sort: [POPULARITY_DESC], perPage: 1) {
          nodes {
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


def _extract_staff_works_and_urls(staff: dict[str, object]) -> tuple[list[str], list[str]]:
    """Extract up to 3 distinct iconic work/character images for mangaka AND seiyū."""
    work_urls: list[str] = []
    work_titles: list[str] = []
    seen_keys: set[str] = set()

    # 1. Mangaka / directors / composers -> staffMedia covers
    staff_media = staff.get("staffMedia")
    media_nodes = staff_media.get("nodes") if isinstance(staff_media, dict) else []
    if isinstance(media_nodes, list):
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
                return work_urls, work_titles

    # 2. Voice actors (seiyū) -> fallback to iconic voiced character portraits/covers
    chars_obj = staff.get("characters")
    char_nodes = chars_obj.get("nodes") if isinstance(chars_obj, dict) else []
    if isinstance(char_nodes, list):
        for cnode in char_nodes:
            if not isinstance(cnode, dict):
                continue
            c_name = str(((cnode.get("name") or {}).get("full")) or "").strip()
            if c_name.lower() in {"narrator", "announcer", "extra", "background"}:
                continue
            c_img = str(((cnode.get("image") or {}).get("large")) or "").strip()
            c_media_nodes = ((cnode.get("media") or {}).get("nodes")) or []
            media_title = ""
            media_cover = ""
            if isinstance(c_media_nodes, list) and c_media_nodes and isinstance(c_media_nodes[0], dict):
                mt = c_media_nodes[0].get("title") or {}
                media_title = str(mt.get("english") or mt.get("romaji") or "").strip()
                mc = c_media_nodes[0].get("coverImage") or {}
                media_cover = str(mc.get("extraLarge") or mc.get("large") or "").strip()
            label = media_title or c_name
            url = c_img or media_cover
            fkey = _franchise_key(label) or label.lower()
            if not label or not url or fkey in seen_keys:
                continue
            seen_keys.add(fkey)
            work_titles.append(label)
            work_urls.append(url)
            if len(work_urls) >= 3:
                break
    return work_urls, work_titles


_BLOCKED_PORTRAIT_HOSTS: Final[tuple[str, ...]] = ("fbsbx.com", "facebook.com", "instagram.com")


def _search_hd_portrait_urls(person_name: str, max_results: int = 6) -> list[str]:
    """Search the web for a high-resolution real portrait photo (skips blocked hosts & SVGs)."""
    try:
        from ddgs import DDGS  # type: ignore[import-not-found]
    except ImportError:
        return []
    try:
        results = list(DDGS().images(f"{person_name} japanese photo portrait", max_results=max_results))
    except Exception as exc:
        logger.debug("HD portrait search failed for %r: %s", person_name, exc)
        return []

    urls: list[str] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("image")
        if not isinstance(raw, str) or not raw.startswith(("http://", "https://")):
            continue
        lowered = raw.lower()
        if ".svg" in lowered or any(h in lowered for h in _BLOCKED_PORTRAIT_HOSTS):
            continue
        w = entry.get("width")
        h = entry.get("height")
        if isinstance(w, int) and isinstance(h, int) and (w < 450 or h < 400):
            continue
        urls.append(raw.strip())
    return urls


async def _pick_highest_res_portrait(
    person_name: str,
    anilist_bytes: bytes | None,
    client: httpx.AsyncClient,
) -> bytes | None:
    """Compare AniList Staff portrait with Wikipedia/web HD photos and keep the sharpest real photo."""
    def _pixel_score(raw: bytes) -> tuple[int, int]:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
                # Prefer portrait/square photos with higher real pixel resolution
                bonus = 1 if h >= w * 0.75 else 0
                return (bonus, w * h)
        except OSError:
            return (0, 0)

    best_bytes = anilist_bytes
    best_score = _pixel_score(anilist_bytes) if anilist_bytes else (0, 0)

    # Skip extra web requests if AniList already gave a genuinely HD portrait (>= 800x800)
    if best_score[1] >= 640_000:
        return best_bytes

    candidates: list[str] = []
    # 1. Wikipedia REST originalimage (fast, clean, never hallucinated)
    try:
        wiki_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{person_name.strip().replace(' ', '_')}"
        wr = await client.get(
            wiki_url,
            headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
            timeout=10.0,
        )
        if wr.status_code == 200:
            orig = wr.json().get("originalimage") or {}
            src = str(orig.get("source") or "").strip()
            if src.startswith("https://") and ".svg" not in src.lower() and "signature" not in src.lower():
                candidates.append(src)
    except (httpx.HTTPError, ValueError):
        pass

    # 2. High-res web portrait search via ddgs
    web_urls = await asyncio.to_thread(_search_hd_portrait_urls, person_name, 5)
    candidates.extend(web_urls[:3])

    for url in candidates:
        raw = await _download_bytes(client, url)
        if not raw:
            continue
        score = _pixel_score(raw)
        if score[1] > best_score[1] and score[1] >= 120_000:
            best_bytes = raw
            best_score = score
    return best_bytes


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
    work_urls, work_titles = _extract_staff_works_and_urls(staff)

    async with httpx.AsyncClient(follow_redirects=True) as dl_client:
        portrait_task = _download_bytes(dl_client, portrait_url) if portrait_url else asyncio.sleep(0, result=None)
        work_tasks = [_download_bytes(dl_client, u) for u in work_urls]
        results = await asyncio.gather(portrait_task, *work_tasks)

    portrait_bytes = results[0] if isinstance(results[0], bytes) else None
    async with httpx.AsyncClient(follow_redirects=True) as hd_client:
        portrait_bytes = await _pick_highest_res_portrait(person_name, portrait_bytes, hd_client)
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


_STAFF_PAGE_QUERY: Final[str] = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo {
      hasNextPage
    }
    staff(sort: [FAVOURITES_DESC]) {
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
      characters(sort: [FAVOURITES_DESC], perPage: 8) {
        nodes {
          name {
            full
          }
          image {
            large
          }
          media(sort: [POPULARITY_DESC], perPage: 1) {
            nodes {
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
    }
  }
}
"""


async def fetch_period_tributes(
    year: int,
    month: int | None = None,
    *,
    max_pages: int = 12,
    limit: int = 10,
    http_client: httpx.AsyncClient | None = None,
) -> list[TributeCandidate]:
    """Find notable mangaka/seiyū/directors who passed in `year` (and optional `month`)."""
    async def _fetch_page(client: httpx.AsyncClient, page: int) -> list[dict[str, object]]:
        try:
            r = await client.post(
                ANILIST_GRAPHQL_URL,
                json={"query": _STAFF_PAGE_QUERY, "variables": {"page": page}},
                timeout=20.0,
            )
            r.raise_for_status()
            nodes = ((r.json().get("data") or {}).get("Page") or {}).get("staff") or []
            return [n for n in nodes if isinstance(n, dict)]
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("AniList staff page %s skipped: %s", page, exc)
            return []

    if http_client is not None:
        pages = await asyncio.gather(*(_fetch_page(http_client, p) for p in range(1, max_pages + 1)))
    else:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            pages = await asyncio.gather(*(_fetch_page(client, p) for p in range(1, max_pages + 1)))

    matched: list[dict[str, object]] = []
    seen_names: set[str] = set()
    for page_nodes in pages:
        for node in page_nodes:
            dod = node.get("dateOfDeath")
            if not isinstance(dod, dict) or dod.get("year") != year:
                continue
            if month is not None and dod.get("month") != month:
                continue
            name_obj = node.get("name")
            full_name = str(name_obj.get("full") or "").strip() if isinstance(name_obj, dict) else ""
            if not full_name or full_name.lower() in seen_names:
                continue
            seen_names.add(full_name.lower())
            matched.append(node)
            if len(matched) >= limit:
                break
        if len(matched) >= limit:
            break

    candidates: list[TributeCandidate] = []
    async with httpx.AsyncClient(follow_redirects=True) as dl_client:
        for node in matched:
            name_obj = node.get("name")
            full_name = str(name_obj.get("full") or "").strip() if isinstance(name_obj, dict) else ""
            dob = node.get("dateOfBirth")
            birth_year = int(dob["year"]) if isinstance(dob, dict) and isinstance(dob.get("year"), int) else None
            dod = node.get("dateOfDeath")
            d_year = int(dod["year"]) if isinstance(dod, dict) and isinstance(dod.get("year"), int) else year
            d_month = int(dod["month"]) if isinstance(dod, dict) and isinstance(dod.get("month"), int) else (month or 1)
            d_day = int(dod["day"]) if isinstance(dod, dict) and isinstance(dod.get("day"), int) else 1
            try:
                pass_date = date(d_year, d_month, d_day)
            except ValueError:
                pass_date = date(year, month or 1, 1)

            img_obj = node.get("image")
            portrait_url = str(img_obj.get("large") or "").strip() if isinstance(img_obj, dict) else ""

            work_urls, work_titles = _extract_staff_works_and_urls(node)

            p_task = _download_bytes(dl_client, portrait_url) if portrait_url else asyncio.sleep(0, result=None)
            w_tasks = [_download_bytes(dl_client, u) for u in work_urls]
            dl_res = await asyncio.gather(p_task, *w_tasks)
            p_bytes = dl_res[0] if isinstance(dl_res[0], bytes) else None
            p_bytes = await _pick_highest_res_portrait(full_name, p_bytes, dl_client)
            w_bytes = tuple(b for b in dl_res[1:] if isinstance(b, bytes))

            summary = (
                f"Créateur et artiste derrière {', '.join(work_titles[:2])}, son œuvre restera éternelle."
                if work_titles
                else "Une grande figure de l'animation et du manga qui a marqué notre passion."
            )
            candidates.append(
                TributeCandidate(
                    person_name=full_name,
                    headline=f"Hommage à {full_name}",
                    summary=summary,
                    passing_date=pass_date,
                    image_bytes=p_bytes,
                    birth_year=birth_year,
                    work_images=w_bytes,
                    work_titles=tuple(work_titles),
                )
            )
    candidates.sort(key=lambda c: c.passing_date, reverse=True)
    return candidates


def _make_poster_card(
    image_bytes: bytes,
    width: int = 196,
    height: int = 246,
    *,
    angle: float = 0.0,
    highlight: bool = False,
) -> Image.Image | None:
    """Create a sleek glass-rimmed rounded mini-poster card that blends softly into the B&W scene."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            fitted = ImageOps.fit(
                raw.convert("RGB"),
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.22),
            )
            # Slightly desaturate so color honors the sober B&W tribute without clashing
            fitted = ImageEnhance.Color(fitted).enhance(0.82)
            fitted = ImageEnhance.Contrast(fitted).enhance(1.10)
            fitted = fitted.filter(ImageFilter.UnsharpMask(radius=1.0, percent=125, threshold=2))
    except OSError:
        return None

    radius = 24
    card = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, height - 1], radius=radius, fill=255)
    card.paste(fitted.convert("RGBA"), (0, 0), mask)

    # Soft bottom fade inside the card so it melts organically into the dark backdrop
    fade = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    fdraw = ImageDraw.Draw(fade)
    start_y = int(height * 0.56)
    span = max(1, height - start_y)
    for i in range(span):
        t = i / span
        fdraw.line([(0, start_y + i), (width, start_y + i)], fill=(10, 10, 12, int(135 * (t**1.4))))
    fade.putalpha(Image.composite(fade.getchannel("A"), Image.new("L", (width, height), 0), mask))
    card = Image.alpha_composite(card, fade)

    # Delicate frosted hairline border (subtle red-tinted glow on center hero card)
    border_col = (255, 255, 255, 200) if highlight else (255, 255, 255, 130)
    ImageDraw.Draw(card).rounded_rectangle(
        [1, 1, width - 2, height - 2],
        radius=radius,
        outline=border_col,
        width=3 if highlight else 2,
    )

    # Soft floating shadow padded before rotation
    pad = 24
    composed = Image.new("RGBA", (width + pad * 2, height + pad * 2), (0, 0, 0, 0))
    sh = Image.new("RGBA", (width + pad * 2, height + pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        [pad, pad + 10, pad + width, pad + height + 10],
        radius=radius,
        fill=(0, 0, 0, 175),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(radius=14))
    composed = Image.alpha_composite(composed, sh)
    composed.alpha_composite(card, dest=(pad, pad))

    if angle != 0.0:
        composed = composed.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    return composed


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
                    orig_w, _orig_h = raw.size
                    gray = ImageOps.grayscale(raw.convert("RGB"))
                    gray = ImageEnhance.Contrast(gray).enhance(1.18)
                    gray = ImageEnhance.Sharpness(gray).enhance(1.38)
                    bw = gray.convert("RGB")

                    if orig_w >= 520:
                        # True HD portrait: crisp full-frame 1080x1920!
                        portrait = ImageOps.fit(
                            bw,
                            (SLIDE_WIDTH, SLIDE_HEIGHT),
                            method=Image.Resampling.LANCZOS,
                            centering=(0.5, 0.16),
                        ).filter(ImageFilter.UnsharpMask(radius=1.15, percent=138, threshold=2))
                        canvas = portrait.convert("RGBA")
                    else:
                        # Small archival photo (< 520px): soft blurred B&W backdrop + crisp bounded portrait
                        # (avoids blurry 4x–5x stretching while keeping the portrait commanding & ultra-sharp)
                        ambient = ImageOps.fit(
                            bw,
                            (SLIDE_WIDTH, SLIDE_HEIGHT),
                            method=Image.Resampling.BILINEAR,
                            centering=(0.5, 0.25),
                        ).filter(ImageFilter.GaussianBlur(radius=34))
                        canvas = Image.alpha_composite(
                            ambient.convert("RGBA"),
                            Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 8, 10, 145)),
                        )
                        target_w = min(SLIDE_WIDTH, max(680, orig_w * 3))
                        target_h = 1120
                        sharp_hero = ImageOps.fit(
                            bw,
                            (target_w, target_h),
                            method=Image.Resampling.LANCZOS,
                            centering=(0.5, 0.18),
                        ).filter(ImageFilter.UnsharpMask(radius=1.15, percent=145, threshold=2))
                        # Smoothly feather ALL 4 edges (left/right/top/bottom) — zero rectangular seam
                        hmask = Image.new("L", (target_w, target_h), 255)
                        h_pixels = hmask.load()
                        if h_pixels is not None:
                            edge_x = 130
                            edge_top = 110
                            edge_bot = 300
                            for py in range(target_h):
                                if py < edge_top:
                                    ay = (py / edge_top) ** 1.3
                                elif py >= target_h - edge_bot:
                                    ay = ((target_h - 1 - py) / edge_bot) ** 1.4
                                else:
                                    ay = 1.0
                                for px in range(target_w):
                                    if px < edge_x:
                                        ax = (px / edge_x) ** 1.3
                                    elif px >= target_w - edge_x:
                                        ax = ((target_w - 1 - px) / edge_x) ** 1.3
                                    else:
                                        ax = 1.0
                                    h_pixels[px, py] = int(255 * ax * ay)
                        sh_rgba = sharp_hero.convert("RGBA")
                        sh_rgba.putalpha(hmask)
                        canvas.alpha_composite(sh_rgba, dest=((SLIDE_WIDTH - target_w) // 2, 110))
            except OSError:
                pass

        # Soft monochrome bottom gradient (keeps photo visible right behind the text & pill)
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(240):
            t = 1.0 - y / 240
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 8, 10, int(115 * (t**1.3))))
        for y in range(1060, SLIDE_HEIGHT):
            t = min(1.0, (y - 1060) / 680)
            smooth = t * t * (3.0 - 2.0 * t)
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(10, 10, 12, int(205 * smooth)))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=19, intensity=12))

        draw = ImageDraw.Draw(canvas)
        center_x = SLIDE_WIDTH // 2

        rip_font = _load_font(62, "title", self._fonts_dir)
        name_font = _load_font(86, "title", self._fonts_dir)
        pill_font = _load_font(62, "title", self._fonts_dir)  # Same scale as REPOSE EN PAIX
        sub_font = _load_font(36, "semibold", self._fonts_dir)
        wm_font = _load_font(28, "semibold", self._fonts_dir)

        # Centered monumental composition inside TikTok safe zone
        upper_name = person_name.strip().upper()
        name_lines = _wrap_to_pixel_width(draw, upper_name, name_font, 960)
        if len(name_lines) > 1:
            name_font = _load_font(70, "title", self._fonts_dir)
            name_lines = _wrap_to_pixel_width(draw, upper_name, name_font, 960)[:2]

        # Fan of up to 3 angled mini-poster cards that integrate seamlessly with the B&W scene
        imgs = list(work_images[:3])
        med_y = 852
        if len(imgs) == 3:
            left_card = _make_poster_card(imgs[1], 190, 236, angle=7.5, highlight=False)
            right_card = _make_poster_card(imgs[2], 190, 236, angle=-7.5, highlight=False)
            center_card = _make_poster_card(imgs[0], 212, 264, angle=0.0, highlight=True)
            if left_card is not None:
                canvas.alpha_composite(left_card, dest=(center_x - 318, med_y + 24))
            if right_card is not None:
                canvas.alpha_composite(right_card, dest=(center_x + 318 - right_card.width, med_y + 24))
            if center_card is not None:
                canvas.alpha_composite(center_card, dest=(center_x - center_card.width // 2, med_y))
            draw = ImageDraw.Draw(canvas)
            y = med_y + 292
        elif imgs:
            cards = [
                _make_poster_card(wb, 210, 260, angle=(4.0 if i == 0 else -4.0) if len(imgs) == 2 else 0.0, highlight=(i == 0))
                for i, wb in enumerate(imgs)
            ]
            valid_cards = [c for c in cards if c is not None]
            spacing = 220
            start_x = center_x - ((len(valid_cards) - 1) * spacing) // 2
            for i, c in enumerate(valid_cards):
                canvas.alpha_composite(c, dest=(start_x + i * spacing - c.width // 2, med_y))
            draw = ImageDraw.Draw(canvas)
            y = med_y + 292
        else:
            y = 1040

        # Bold "REPOSE EN PAIX" almost matching the name's scale
        rip_txt = "REPOSE EN PAIX"
        rw = _measure_tracked_width(draw, rip_txt, rip_font, tracking=2)
        _draw_tracked_text(
            draw,
            (center_x - rw // 2, y),
            rip_txt,
            rip_font,
            (255, 255, 255, 250),
            tracking=2,
            shadow=True,
        )
        y += 82

        # HUGE centered white uppercase name
        for line in name_lines:
            bbox = draw.textbbox((0, 0), line, font=name_font)
            draw.text((center_x + 4, y + 4), line, font=name_font, fill=(0, 0, 0, 215), anchor="mt")
            draw.text((center_x, y), line, font=name_font, fill=(255, 255, 255, 255), anchor="mt")
            y += int(bbox[3] - bbox[1]) + 22

        # Large crimson date pill matching REPOSE EN PAIX scale (no dash)
        y += 14
        date_pill = f"{birth_year} · {passing_date.year}" if birth_year else format_french_date(passing_date)
        pbox = draw.textbbox((0, 0), date_pill, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 68
        ph = 86
        draw.rounded_rectangle(
            [center_x - pw // 2, y, center_x + pw // 2, y + ph],
            radius=10,
            fill=(*_CRIMSON_PILL, 252),
        )
        draw.text((center_x, y + ph // 2), date_pill, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")
        y += ph + 30

        # Larger, cleaner flowing sentence (no em-dash/hyphen) with generous spacing
        if tribute_message.strip():
            clean_msg = re.sub(r"\s*[—–-]\s*", ", ", tribute_message.strip()).strip(", ")
            msg_lines = _wrap_to_pixel_width(draw, clean_msg, sub_font, 940)[:2]
            for ln in msg_lines:
                draw.text((center_x + 2, y + 2), ln, font=sub_font, fill=(0, 0, 0, 210), anchor="mt")
                draw.text((center_x, y), ln, font=sub_font, fill=(244, 244, 248, 250), anchor="mt")
                y += 48

        # Clean centered watermark strictly BELOW the paragraph (never overlaps)
        wm_y = y + 24
        draw.text((center_x + 2, wm_y + 2), self._handle, font=wm_font, fill=(0, 0, 0, 180), anchor="mt")
        draw.text((center_x, wm_y), self._handle, font=wm_font, fill=(255, 255, 255, 205), anchor="mt")

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_cover_bytes(
        self,
        *,
        period_label: str,
        total_people: int,
        portrait_images: tuple[bytes, ...] = (),
    ) -> bytes:
        """Render a moving poetic B&W cover slide introducing monthly/yearly tributes."""
        canvas = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 8, 10, 255))

        # Subtle monochrome portrait mosaic / atmospheric backdrop
        usable = list(portrait_images[:4])
        if usable:
            cols = 2 if len(usable) >= 2 else 1
            rows = 2 if len(usable) >= 3 else 1
            cell_w = SLIDE_WIDTH // cols
            cell_h = SLIDE_HEIGHT // rows
            for idx, raw_bytes in enumerate(usable[: cols * rows]):
                try:
                    with Image.open(io.BytesIO(raw_bytes)) as raw:
                        gray = ImageOps.grayscale(raw.convert("RGB"))
                        gray = ImageEnhance.Contrast(gray).enhance(1.12)
                        tile = ImageOps.fit(
                            gray.convert("RGB"),
                            (cell_w, cell_h),
                            method=Image.Resampling.LANCZOS,
                            centering=(0.5, 0.2),
                        )
                        cx = (idx % cols) * cell_w
                        cy = (idx // cols) * cell_h
                        canvas.alpha_composite(tile.convert("RGBA"), dest=(cx, cy))
                except OSError:
                    continue

        # Deep sober veil so typography commands full emotional focus
        veil = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 8, 10, 178))
        canvas = Image.alpha_composite(canvas, veil)
        vig = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for y in range(SLIDE_HEIGHT):
            dist = abs((y / SLIDE_HEIGHT) - 0.5) * 2.0
            alpha = int(120 * (dist**1.6))
            vdraw.line([(0, y), (SLIDE_WIDTH, y)], fill=(5, 5, 7, alpha))
        canvas = Image.alpha_composite(canvas, vig)
        canvas = Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=55, intensity=13))

        draw = ImageDraw.Draw(canvas)
        center_x = SLIDE_WIDTH // 2
        kicker_font = _load_font(26, "semibold", self._fonts_dir)
        title_font = _load_font(74, "title", self._fonts_dir)
        sub_font = _load_font(35, "body", self._fonts_dir)
        pill_font = _load_font(30, "title", self._fonts_dir)
        wm_font = _load_font(28, "semibold", self._fonts_dir)

        kicker = "EN MÉMOIRE"
        headline = f"Ceux qui nous ont quittés {period_label}"
        t_lines = _wrap_to_pixel_width(draw, headline.upper(), title_font, 920)[:3]
        badge_txt = f"{total_people} HOMMAGE" if total_people == 1 else f"{total_people} HOMMAGES"
        poetic = (
            "Leurs mondes, leurs traits et leurs voix continueront de vivre "
            "à jamais dans nos mémoires. Merci pour tout."
        )
        p_lines = _wrap_to_pixel_width(draw, poetic, sub_font, 860)[:3]

        # Measure full block height to center EVERY element vertically as one cohesive unit
        title_h = sum(int(draw.textbbox((0, 0), ln, font=title_font)[3]) + 18 for ln in t_lines)
        ph = 60
        poetic_h = len(p_lines) * 48
        block_h = 46 + title_h + 22 + ph + 34 + poetic_h + 44 + 42 + 44
        y = (SLIDE_HEIGHT - block_h) // 2

        kw = _measure_tracked_width(draw, kicker, kicker_font, tracking=6)
        _draw_tracked_text(draw, (center_x - kw // 2, y), kicker, kicker_font, (220, 220, 226, 240), tracking=6, shadow=True)
        y += 46

        for line in t_lines:
            bbox = draw.textbbox((center_x, y), line, font=title_font)
            draw.text((center_x + 4, y + 4), line, font=title_font, fill=(0, 0, 0, 220), anchor="mt")
            draw.text((center_x, y), line, font=title_font, fill=(255, 255, 255, 255), anchor="mt")
            y += int(bbox[3] - bbox[1]) + 20

        # Crimson tribute count badge
        y += 18
        pbox = draw.textbbox((0, 0), badge_txt, font=pill_font)
        pw = int(pbox[2] - pbox[0]) + 52
        draw.rounded_rectangle([center_x - pw // 2, y, center_x + pw // 2, y + ph], radius=8, fill=(*_CRIMSON_PILL, 250))
        draw.text((center_x, y + ph // 2), badge_txt, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")
        y += ph + 34

        for ln in p_lines:
            draw.text((center_x + 2, y + 2), ln, font=sub_font, fill=(0, 0, 0, 200), anchor="mt")
            draw.text((center_x, y), ln, font=sub_font, fill=(235, 235, 240, 245), anchor="mt")
            y += 48

        y += 44
        draw.text((center_x, y), self._handle, font=wm_font, fill=(255, 255, 255, 205), anchor="mt")
        y += 44
        sw = _measure_tracked_width(draw, "SWIPE →", kicker_font, tracking=3)
        _draw_tracked_text(draw, (center_x - sw // 2, y), "SWIPE →", kicker_font, (220, 220, 226, 225), tracking=3)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def render_cover_to_file(
        self,
        *,
        period_label: str,
        total_people: int,
        portrait_images: tuple[bytes, ...] = (),
    ) -> str:
        png = self.render_cover_bytes(
            period_label=period_label,
            total_people=total_people,
            portrait_images=portrait_images,
        )
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"tribute_cover_{uuid.uuid4().hex[:8]}.png"
        out_path.write_bytes(png)
        return str(out_path)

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
