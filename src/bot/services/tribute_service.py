"""Daily obituary checker (ANN RSS), AniList Staff portrait/works fetcher & B&W Tribute renderer."""

from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import re
import unicodedata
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

ANN_RSS_URL: Final[str] = "https://www.animenewsnetwork.com/all/rss.xml?ann-edition=w"
WIKIPEDIA_API_URL: Final[str] = "https://en.wikipedia.org/w/api.php"
_WIKI_USER_AGENT: Final[str] = "AnimeCarouselBotIA/1.0 (https://github.com/Lukas-Bouhlel/Anime-Carousel-Bot-IA)"
_SAFE_TOP: Final[int] = 205
_SAFE_BOTTOM: Final[int] = 1500
_CRIMSON_PILL: Final[tuple[int, int, int]] = (196, 30, 42)

_EN_MONTH_MAP: Final[dict[str, int]] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_JP_ROLE_RE: Final[re.Pattern[str]] = re.compile(
    r"\bJapanese\b.{0,90}?\b("
    r"manga\s+(?:artist|author|creator)|mangaka|"
    r"voice\s+(?:actor|actress)|seiy[uū]|"
    r"anime\s+director|director|animator|"
    r"screenwriter|scriptwriter|composer|character\s+designer|"
    r"illustrator|lyricist|art\s+director"
    r")\b",
    re.IGNORECASE,
)
_REF_BLOCK_RE: Final[re.Pattern[str]] = re.compile(r"<ref[^>]*>.*?</ref>|<ref[^>]*/>", re.S | re.I)
_WIKILINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
_ITALIC_WORK_RE: Final[re.Pattern[str]] = re.compile(r"''(?!')(.+?)(?<!')''")
_DATE_BULLET_RE: Final[re.Pattern[str]] = re.compile(
    r"^'''(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\s*:?'''\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_DEATHS_HEADER_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"^===\s*(\d{1,2})\s*===$"
)
_DEATHS_HEADER_MONTH_RE: Final[re.Pattern[str]] = re.compile(
    r"^==\s*(January|February|March|April|May|June|July|August|September|October|November|December)\s*==$",
    re.IGNORECASE,
)
_AGE_RE: Final[re.Pattern[str]] = re.compile(r"\bage\s+(\d{2,3})\b|\b,\s*(\d{2,3})\s*,\s*Japanese", re.IGNORECASE)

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
    staffMedia(sort: [POPULARITY_DESC], perPage: 10) {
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
    characters(sort: [FAVOURITES_DESC], perPage: 12) {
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
        r = await client.get(
            url,
            headers={"User-Agent": _WIKI_USER_AGENT},
            timeout=15.0,
        )
        if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
            return r.content
    except httpx.HTTPError:
        pass
    return None


def _is_placeholder_url(url: str) -> bool:
    low = url.lower()
    return (
        not low.startswith(("http://", "https://"))
        or "/default." in low
        or "default.jpg" in low
        or "default.png" in low
        or ".svg" in low
        or "signature" in low
    )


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
            if not t or _is_placeholder_url(c_url) or fkey in seen_keys:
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
            if _is_placeholder_url(c_img):
                c_img = ""
            c_media_nodes = ((cnode.get("media") or {}).get("nodes")) or []
            media_title = ""
            media_cover = ""
            if isinstance(c_media_nodes, list) and c_media_nodes and isinstance(c_media_nodes[0], dict):
                mt = c_media_nodes[0].get("title") or {}
                media_title = str(mt.get("english") or mt.get("romaji") or "").strip()
                mc = c_media_nodes[0].get("coverImage") or {}
                raw_mc = str(mc.get("extraLarge") or mc.get("large") or "").strip()
                media_cover = "" if _is_placeholder_url(raw_mc) else raw_mc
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


def _names_match(expected: str, actual: str) -> bool:
    exp_toks = set(_normalize_person_key(expected).split())
    act_toks = set(_normalize_person_key(actual).split())
    return bool(exp_toks and act_toks and exp_toks == act_toks)


async def _fetch_wiki_portrait_url(
    person_name: str,
    client: httpx.AsyncClient,
) -> tuple[str | None, int | None]:
    """Check en.wikipedia AND ja.wikipedia (via langlinks) for a verified portrait & birth year."""
    encoded = person_name.strip().replace(" ", "_")
    wiki_title = person_name.strip()
    birth_year: int | None = None
    best_url: str | None = None

    try:
        wr = await client.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}",
            headers={"User-Agent": _WIKI_USER_AGENT},
            timeout=10.0,
        )
        if wr.status_code == 200:
            payload = wr.json()
            wiki_title = str(payload.get("title") or wiki_title)
            orig = payload.get("originalimage") or {}
            src = str(orig.get("source") or "").strip()
            if not _is_placeholder_url(src):
                best_url = src
            extract = str(payload.get("extract") or "")
            ym = re.search(
                r"\b(19\d{2})\s*[–-]\s*(?:19|20)\d{2}\b|\bborn\b[^.]{0,35}?\b(19\d{2}|20\d{2})\b",
                extract,
            )
            if ym:
                birth_year = int(ym.group(1) or ym.group(2))
    except (httpx.HTTPError, ValueError):
        pass

    if best_url is not None:
        return best_url, birth_year

    # Fallback: Japanese Wikipedia often has real archival photos missing on en.wikipedia
    try:
        lr = await client.get(
            WIKIPEDIA_API_URL,
            params={
                "action": "query",
                "titles": wiki_title,
                "prop": "langlinks",
                "lllang": "ja",
                "redirects": "1",
                "format": "json",
                "formatversion": "2",
            },
            headers={"User-Agent": _WIKI_USER_AGENT},
            timeout=10.0,
        )
        pages = (lr.json().get("query") or {}).get("pages") or []
        lls = pages[0].get("langlinks") if pages and isinstance(pages[0], dict) else None
        if isinstance(lls, list) and lls and isinstance(lls[0], dict):
            ja_title = str(lls[0].get("title") or "").strip()
            if ja_title:
                jr = await client.get(
                    f"https://ja.wikipedia.org/api/rest_v1/page/summary/{ja_title}",
                    headers={"User-Agent": _WIKI_USER_AGENT},
                    timeout=10.0,
                )
                if jr.status_code == 200:
                    jorig = jr.json().get("originalimage") or {}
                    jsrc = str(jorig.get("source") or "").strip()
                    if not _is_placeholder_url(jsrc):
                        best_url = jsrc
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        pass
    return best_url, birth_year


async def _pick_highest_res_portrait(
    person_name: str,
    anilist_bytes: bytes | None,
    client: httpx.AsyncClient,
) -> tuple[bytes | None, int | None]:
    """Only use identity-verified portraits (AniList Staff, en/ja Wikipedia) — NEVER wrong person."""
    def _pixel_score(raw: bytes) -> tuple[int, int]:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
                bonus = 1 if h >= w * 0.75 else 0
                return (bonus, w * h)
        except OSError:
            return (0, 0)

    best_bytes = anilist_bytes
    best_score = _pixel_score(anilist_bytes) if anilist_bytes else (0, 0)

    wiki_src, wiki_birth = await _fetch_wiki_portrait_url(person_name, client)
    if wiki_src:
        raw = await _download_bytes(client, wiki_src)
        if raw:
            score = _pixel_score(raw)
            if best_bytes is None or (score[1] > best_score[1] and score[1] >= 60_000):
                best_bytes = raw
                best_score = score
    return best_bytes, wiki_birth


async def _fetch_fallback_work_cover_urls(
    work_titles: tuple[str, ...],
    existing_keys: set[str],
    needed: int,
    client: httpx.AsyncClient,
) -> list[tuple[str, str]]:
    """Fetch official anime/manga covers from AniList Media / Kitsu for known work titles."""
    if needed <= 0 or not work_titles:
        return []
    found: list[tuple[str, str]] = []
    media_q = """
    query ($search: String) {
      Page(page: 1, perPage: 1) {
        media(search: $search, sort: [POPULARITY_DESC]) {
          title { english romaji }
          coverImage { extraLarge large }
        }
      }
    }
    """
    for raw_title in work_titles:
        if len(found) >= needed:
            break
        cleaned = raw_title.strip()
        fkey = _franchise_key(cleaned) or cleaned.lower()
        if not cleaned or fkey in existing_keys:
            continue
        cover_url: str | None = None
        # 1. Try Kitsu first (zero AniList 429 pressure & often higher native resolution)
        try:
            kr = await client.get(
                "https://kitsu.io/api/edge/anime",
                params={"filter[text]": cleaned, "page[limit]": "2"},
                timeout=10.0,
            )
            if kr.status_code == 200:
                for entry in kr.json().get("data") or []:
                    attrs = entry.get("attributes") or {}
                    c_url = str(((attrs.get("posterImage") or {}).get("original")) or "").strip()
                    if not _is_placeholder_url(c_url):
                        cover_url = c_url
                        break
        except (httpx.HTTPError, ValueError):
            pass
        # 2. Fallback to AniList Media search (covers manga-only works too)
        if cover_url is None:
            try:
                ar = await client.post(
                    ANILIST_GRAPHQL_URL,
                    json={"query": media_q, "variables": {"search": cleaned}},
                    timeout=10.0,
                )
                if ar.status_code == 200:
                    nodes = ((ar.json().get("data") or {}).get("Page") or {}).get("media") or []
                    if nodes and isinstance(nodes[0], dict):
                        ci = nodes[0].get("coverImage") or {}
                        c_url = str(ci.get("extraLarge") or ci.get("large") or "").strip()
                        if not _is_placeholder_url(c_url):
                            cover_url = c_url
            except (httpx.HTTPError, ValueError):
                pass
        if cover_url:
            existing_keys.add(fkey)
            found.append((cleaned, cover_url))
    return found


async def restore_portrait_with_ai(
    image_bytes: bytes,
    *,
    api_key: str | None = None,
    model: str = "gemini-3.1-flash-image",
    http_client: httpx.AsyncClient | None = None,
) -> bytes:
    """Upscale verified archival portrait locally via Real-ESRGAN photo (preserves exact identity).

    Falls back to Gemini image restoration only if the local binary is unavailable.
    """
    enhanced, new_mime = await enhance_image_bytes(image_bytes, mode="photo", min_width=1000)
    if new_mime is not None:
        return enhanced
    if not api_key or not api_key.strip():
        return image_bytes
    prompt = (
        "Restore and upscale this archival portrait photograph into crisp high-resolution "
        "black-and-white studio photography. STRICTLY preserve the exact person, identical face, "
        "eyes, nose, mouth, wrinkles, expression, hair, shirt and jacket. Only remove blur and "
        "JPEG artifacts and enhance natural sharp detail."
    )
    b64 = base64.b64encode(image_bytes).decode("ascii")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key.strip(), "Content-Type": "application/json"}
    body = {
        "contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64}}]}],
        "generationConfig": {"responseModalities": ["IMAGE"]},
    }
    try:
        if http_client is not None:
            resp = await http_client.post(url, headers=headers, json=body, timeout=45.0)
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, headers=headers, json=body, timeout=45.0)
        if resp.status_code != 200:
            logger.debug("AI portrait restoration skipped (%s); using original verified photo.", resp.status_code)
            return image_bytes
        parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
        for part in parts:
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                return base64.b64decode(str(inline["data"]))
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.debug("AI portrait restoration failed (%s); keeping original verified photo.", exc)
    return image_bytes


async def fetch_staff_tribute_assets(
    person_name: str,
    *,
    fallback_work_titles: tuple[str, ...] = (),
    http_client: httpx.AsyncClient | None = None,
) -> tuple[bytes | None, int | None, date | None, tuple[bytes, ...], tuple[str, ...]]:
    """Fetch verified portrait (AniList + en/ja Wikipedia) and up to 3 real work medallions."""
    search_name = _normalize_person_key(person_name) or person_name
    body = {"query": _STAFF_SEARCH_QUERY, "variables": {"search": search_name}}
    staff: dict[str, object] | None = None
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=15.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=15.0)
        if resp.status_code == 200:
            candidate_staff = (resp.json().get("data") or {}).get("Staff")
            if isinstance(candidate_staff, dict):
                ret_name = str(((candidate_staff.get("name") or {}).get("full")) or "")
                if _names_match(person_name, ret_name):
                    staff = candidate_staff
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("AniList Staff search skipped for %r: %s", person_name, exc)

    birth_year: int | None = None
    death_date: date | None = None
    portrait_url: str | None = None
    work_urls: list[str] = []
    work_titles: list[str] = []

    if staff is not None:
        dob = staff.get("dateOfBirth") or {}
        if isinstance(dob, dict) and isinstance(dob.get("year"), int):
            birth_year = int(dob["year"])
        dod = staff.get("dateOfDeath") or {}
        if (
            isinstance(dod, dict)
            and isinstance(dod.get("year"), int)
            and isinstance(dod.get("month"), int)
            and isinstance(dod.get("day"), int)
        ):
            try:
                death_date = date(dod["year"], dod["month"], dod["day"])
            except ValueError:
                death_date = None
        img_obj = staff.get("image")
        raw_p_url = str(img_obj.get("large") or "").strip() if isinstance(img_obj, dict) else ""
        portrait_url = None if _is_placeholder_url(raw_p_url) else raw_p_url
        work_urls, work_titles = _extract_staff_works_and_urls(staff)

    async with httpx.AsyncClient(follow_redirects=True) as dl_client:
        # Fill missing medallions up to 3 using known Wikipedia work titles (Kitsu / AniList Media)
        if len(work_urls) < 3 and fallback_work_titles:
            existing_keys = {_franchise_key(t) or t.lower() for t in work_titles}
            extras = await _fetch_fallback_work_cover_urls(
                fallback_work_titles,
                existing_keys,
                3 - len(work_urls),
                dl_client,
            )
            for etitle, eurl in extras:
                work_titles.append(etitle)
                work_urls.append(eurl)

        portrait_task = _download_bytes(dl_client, portrait_url) if portrait_url else asyncio.sleep(0, result=None)
        work_tasks = [_download_bytes(dl_client, u) for u in work_urls]
        results = await asyncio.gather(portrait_task, *work_tasks)

        anilist_portrait = results[0] if isinstance(results[0], bytes) else None
        portrait_bytes, wiki_birth = await _pick_highest_res_portrait(person_name, anilist_portrait, dl_client)
        birth_year = birth_year or wiki_birth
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


def _normalize_person_key(name: str) -> str:
    """Fold accents, parentheticals and spacing so cross-source names deduplicate reliably."""
    base = re.sub(r"\([^)]*\)", "", name)
    folded = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded.lower()).split())


def _strip_wikitext(raw: str) -> str:
    txt = _REF_BLOCK_RE.sub("", raw)
    txt = _WIKILINK_RE.sub(r"\1", txt)
    txt = txt.replace("'''", "").replace("''", "")
    txt = _TAG_RE.sub(" ", html.unescape(txt))
    return " ".join(txt.split())


def _role_to_french(role_en: str) -> str:
    low = role_en.lower()
    if "manga" in low or "mangaka" in low:
        return "Mangaka"
    if "voice actress" in low:
        return "Seiyū"
    if "voice actor" in low or "seiy" in low:
        return "Seiyū"
    if "art director" in low:
        return "Directeur artistique"
    if "anime director" in low or "director" in low:
        return "Réalisateur anime"
    if "animator" in low:
        return "Animateur"
    if "character designer" in low:
        return "Character designer"
    if "screenwriter" in low or "scriptwriter" in low:
        return "Scénariste"
    if "composer" in low:
        return "Compositeur"
    if "lyricist" in low:
        return "Parolier"
    if "illustrator" in low:
        return "Illustrateur"
    return "Artiste anime"


def _extract_notable_works(raw_line: str) -> tuple[str, ...]:
    """Pull up to 2 clean italicized anime/manga titles from a Wikipedia bullet."""
    # Strip <ref> blocks and bold markers first so paired ''...'' never leak citations or prose.
    no_refs = _REF_BLOCK_RE.sub("", raw_line).replace("'''", "")
    works: list[str] = []
    seen: set[str] = set()
    for match in _ITALIC_WORK_RE.finditer(no_refs):
        inner = _WIKILINK_RE.sub(r"\1", match.group(1))
        title = _TAG_RE.sub(" ", html.unescape(inner)).strip(" ,.;:()[]{}")
        title = re.sub(
            r"\s*\([^)]*(?:TV series|film|manga|video game)[^)]*\)\s*$",
            "",
            title,
            flags=re.I,
        ).strip()
        if not title or len(title) < 2 or len(title) > 46 or "[[" in title or "]]" in title:
            continue
        key = title.lower()
        if key in seen or key in {"voice of", "dies", "manga", "series"}:
            continue
        seen.add(key)
        works.append(title)
        if len(works) >= 2:
            break
    return tuple(works)


def _build_wiki_tribute_entry(
    raw_content: str,
    pass_date: date,
    source_url: str,
) -> TributeCandidate | None:
    role_match = _JP_ROLE_RE.search(_strip_wikitext(raw_content))
    if role_match is None:
        return None
    cleaned = _strip_wikitext(raw_content)
    person_name = cleaned.split(",", 1)[0].strip()[:60]
    if not person_name or len(person_name.split()) > 5:
        return None
    role_fr = _role_to_french(role_match.group(1))
    works = _extract_notable_works(raw_content)
    age_match = _AGE_RE.search(cleaned)
    age_str = (age_match.group(1) or age_match.group(2)) if age_match else None

    if works and age_str:
        summary = f"{role_fr} ({', '.join(works)}), nous a quittés à {age_str} ans."
    elif works:
        summary = f"{role_fr} célèbre pour {', '.join(works)}."
    elif age_str:
        summary = f"{role_fr}, nous a quittés à {age_str} ans."
    else:
        summary = f"{role_fr} ayant marqué l'animation et le manga."

    return TributeCandidate(
        person_name=person_name,
        headline=f"{role_fr} : {person_name}",
        summary=summary,
        passing_date=pass_date,
        source_url=source_url,
        work_titles=works,
    )


def parse_wikipedia_anime_deaths(
    wikitext: str,
    year: int,
    month: int | None = None,
) -> list[TributeCandidate]:
    """Parse Wikipedia's curated `YYYY_in_anime` Deaths section for verified Japanese creators/seiyū."""
    sec_match = re.search(r"==\s*Deaths\s*==\s*(.*?)(?:\n==[^=]|\Z)", wikitext, re.S | re.I)
    if sec_match is None:
        return []
    section = sec_match.group(1)
    source_url = f"https://en.wikipedia.org/wiki/{year}_in_anime#Deaths"

    results: list[TributeCandidate] = []
    current_date: date | None = None
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line.startswith("*"):
            continue
        is_sub = line.startswith("**")
        body = line.lstrip("*").strip()

        if not is_sub:
            if body.lower().startswith("'''date unknown"):
                current_date = None
                continue
            dmatch = _DATE_BULLET_RE.match(body)
            if dmatch is None:
                current_date = None
                continue
            m_num = _EN_MONTH_MAP[dmatch.group(1).lower()]
            day_num = int(dmatch.group(2))
            try:
                current_date = date(year, m_num, day_num)
            except ValueError:
                current_date = None
                continue
            entry_text = dmatch.group(3).strip()
            if not entry_text:
                continue
        else:
            if current_date is None:
                continue
            entry_text = body

        if month is not None and current_date.month != month:
            continue
        cand = _build_wiki_tribute_entry(entry_text, current_date, source_url)
        if cand is not None:
            results.append(cand)
    return results


def parse_wikipedia_general_deaths(
    wikitext: str,
    year: int,
    month: int | None = None,
) -> list[TributeCandidate]:
    """Cross-check Wikipedia `Deaths_in_YYYY` for Japanese mangaka/seiyū/anime staff."""
    source_url = f"https://en.wikipedia.org/wiki/Deaths_in_{year}"
    results: list[TributeCandidate] = []
    cur_month: int | None = None
    cur_day: int | None = None

    for raw_line in wikitext.splitlines():
        line = raw_line.strip()
        m_hdr = _DEATHS_HEADER_MONTH_RE.match(line)
        if m_hdr:
            cur_month = _EN_MONTH_MAP[m_hdr.group(1).lower()]
            cur_day = None
            continue
        d_hdr = _DEATHS_HEADER_DATE_RE.match(line)
        if d_hdr:
            cur_day = int(d_hdr.group(1))
            continue
        if not line.startswith("*") or cur_month is None or cur_day is None:
            continue
        if month is not None and cur_month != month:
            continue
        cleaned_check = _strip_wikitext(line[1:])
        if not re.search(
            r"\bJapanese\b.{0,50}?\b(manga\s+artist|mangaka|voice\s+(?:actor|actress)|anime\s+director|animator)\b",
            cleaned_check,
            re.I,
        ):
            continue
        try:
            pass_date = date(year, cur_month, cur_day)
        except ValueError:
            continue
        cand = _build_wiki_tribute_entry(line[1:].strip(), pass_date, source_url)
        if cand is not None:
            results.append(cand)
    return results


async def _fetch_wikipedia_wikitext(title: str, client: httpx.AsyncClient) -> str | None:
    try:
        resp = await client.get(
            WIKIPEDIA_API_URL,
            params={
                "action": "query",
                "titles": title,
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "redirects": "1",
                "format": "json",
                "formatversion": "2",
            },
            headers={"User-Agent": _WIKI_USER_AGENT},
            timeout=15.0,
        )
        resp.raise_for_status()
        pages = (resp.json().get("query") or {}).get("pages") or []
        if not pages or pages[0].get("missing"):
            return None
        content = pages[0]["revisions"][0]["slots"]["main"]["content"]
        return str(content) if content else None
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.debug("Wikipedia wikitext fetch skipped for %s: %s", title, exc)
        return None


def _merge_tribute_sources(*source_lists: list[TributeCandidate]) -> list[TributeCandidate]:
    """Deduplicate tribute entries across sources, keeping the first (highest-priority) entry."""
    merged: dict[str, TributeCandidate] = {}
    for entries in source_lists:
        for cand in entries:
            key = _normalize_person_key(cand.person_name)
            if not key or key in merged:
                continue
            merged[key] = cand
    result = list(merged.values())
    result.sort(key=lambda c: c.passing_date, reverse=True)
    return result


def _is_mangaka_or_seiyu(cand: TributeCandidate) -> bool:
    return cand.summary.startswith(("Mangaka", "Seiyū"))


async def rank_tributes_by_popularity(
    candidates: list[TributeCandidate],
    client: httpx.AsyncClient,
) -> list[TributeCandidate]:
    """Prioritize mangaka & seiyū first, ranked by Wikipedia global language count (0.5s, no key)."""
    if len(candidates) <= 1:
        return candidates
    counts: dict[str, int] = {}
    for offset in range(0, len(candidates), 45):
        chunk = candidates[offset : offset + 45]
        titles = "|".join(c.person_name for c in chunk)
        try:
            resp = await client.get(
                WIKIPEDIA_API_URL,
                params={
                    "action": "query",
                    "titles": titles,
                    "prop": "langlinkscount",
                    "redirects": "1",
                    "format": "json",
                    "formatversion": "2",
                },
                headers={"User-Agent": _WIKI_USER_AGENT},
                timeout=12.0,
            )
            resp.raise_for_status()
            qdata = resp.json().get("query") or {}
            norm = {str(n["from"]): str(n["to"]) for n in qdata.get("normalized", []) if isinstance(n, dict)}
            redir = {str(n["from"]): str(n["to"]) for n in qdata.get("redirects", []) if isinstance(n, dict)}
            page_counts = {
                str(p["title"]): int(p.get("langlinkscount") or 0)
                for p in qdata.get("pages", [])
                if isinstance(p, dict) and not p.get("missing")
            }
            for c in chunk:
                resolved = redir.get(norm.get(c.person_name, c.person_name), norm.get(c.person_name, c.person_name))
                counts[c.person_name] = page_counts.get(resolved, 0)
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("Wikipedia popularity ranking skipped: %s", exc)

    return sorted(
        candidates,
        key=lambda c: (
            1 if _is_mangaka_or_seiyu(c) else 0,
            counts.get(c.person_name, 0),
            c.passing_date.toordinal(),
        ),
        reverse=True,
    )


async def fetch_period_tributes(
    year: int,
    month: int | None = None,
    *,
    max_pages: int = 0,
    limit: int = 50,
    prioritize_popular: bool = True,
    hydrate_assets: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> list[TributeCandidate]:
    """Multi-source verified tributes for `year` (and optional `month`).

    Cross-checks:
    1. Wikipedia `{year}_in_anime#Deaths` (curated, exact death date + notable works)
    2. Wikipedia `Deaths_in_{year}` (catches newest breaking deaths not yet moved)
    3. Anime News Network RSS (catches announcements from the last days)
    Sorted by popularity (mangaka & seiyū first) via Wikipedia `langlinkscount`.
    """
    del max_pages  # Kept only for backwards-compatible signature.

    async def _collect(
        client: httpx.AsyncClient,
    ) -> list[TributeCandidate]:
        wiki_anime_task = _fetch_wikipedia_wikitext(f"{year}_in_anime", client)
        wiki_gen_task = _fetch_wikipedia_wikitext(f"Deaths_in_{year}", client)
        ann_task = fetch_today_tributes(
            target_date=date.today(),
            max_age_days=31 if month is not None else 366,
            http_client=client,
        )
        wiki_anime_txt, wiki_gen_txt, ann_entries = await asyncio.gather(
            wiki_anime_task, wiki_gen_task, ann_task
        )
        anime_list = parse_wikipedia_anime_deaths(wiki_anime_txt, year, month) if wiki_anime_txt else []
        gen_list = parse_wikipedia_general_deaths(wiki_gen_txt, year, month) if wiki_gen_txt else []
        ann_filtered = [
            c for c in ann_entries
            if c.passing_date.year == year and (month is None or c.passing_date.month == month)
        ]
        merged_all = _merge_tribute_sources(anime_list, gen_list, ann_filtered)
        if prioritize_popular and merged_all:
            merged_all = await rank_tributes_by_popularity(merged_all, client)
        return merged_all[:limit]

    if http_client is not None:
        merged = await _collect(http_client)
    else:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            merged = await _collect(client)

    if not hydrate_assets or not merged:
        return merged

    sem = asyncio.Semaphore(4)

    async def _hydrate(cand: TributeCandidate) -> TributeCandidate:
        async with sem:
            p_bytes, byear, dod, w_imgs, w_titles = await fetch_staff_tribute_assets(cand.person_name)
        final_date = dod if (dod is not None and dod.year == year) else cand.passing_date
        merged_titles = cand.work_titles or w_titles
        return TributeCandidate(
            person_name=cand.person_name,
            headline=cand.headline,
            summary=cand.summary,
            passing_date=final_date,
            source_url=cand.source_url,
            image_bytes=p_bytes or cand.image_bytes,
            birth_year=byear or cand.birth_year,
            work_images=w_imgs or cand.work_images,
            work_titles=merged_titles,
        )

    return list(await asyncio.gather(*(_hydrate(c) for c in merged)))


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
                    gray = ImageOps.grayscale(raw.convert("RGB"))
                    gray = ImageEnhance.Contrast(gray).enhance(1.16)
                    gray = ImageEnhance.Sharpness(gray).enhance(1.22)
                    bw = gray.convert("RGB")
                    # ALWAYS fill the full 1080x1920 background with the verified portrait
                    portrait = ImageOps.fit(
                        bw,
                        (SLIDE_WIDTH, SLIDE_HEIGHT),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.16),
                    ).filter(ImageFilter.UnsharpMask(radius=0.85, percent=80, threshold=2))
                    canvas = portrait.convert("RGBA")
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
        canvas = Image.alpha_composite(canvas, _add_subtle_film_grain(SLIDE_WIDTH, SLIDE_HEIGHT, seed=19, intensity=8))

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
        title_font = _load_font(68, "title", self._fonts_dir)
        sub_font = _load_font(35, "body", self._fonts_dir)
        pill_font = _load_font(28, "title", self._fonts_dir)
        wm_font = _load_font(28, "semibold", self._fonts_dir)

        kicker = "EN MÉMOIRE"
        # Glue the final two tokens (e.g. "EN 2026" or "DÉCEMBRE 2026") so the year is never orphaned
        p_parts = period_label.strip().upper().split()
        if len(p_parts) >= 2:
            glued_period = " ".join([*p_parts[:-2], f"{p_parts[-2]}\u00a0{p_parts[-1]}"])
        else:
            glued_period = " ".join(p_parts)
        if total_people == 1:
            headline = f"1 GRAND ARTISTE NOUS A QUITTÉS {glued_period}"
        else:
            headline = f"{total_people} GRANDS ARTISTES NOUS ONT QUITTÉS {glued_period}"
        t_lines = _wrap_to_pixel_width(draw, headline, title_font, 940)[:4]
        badge_txt = "MANGAKA & SEIYŪ"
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
