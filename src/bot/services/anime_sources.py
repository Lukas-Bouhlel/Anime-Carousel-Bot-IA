"""Async client for fetching real anime metadata and HD images (AniList GraphQL)."""

from __future__ import annotations

import asyncio
import html
import io
import logging
import random
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

import httpx
from PIL import Image, ImageStat

from bot.models.slide import Category

logger = logging.getLogger(__name__)

ANILIST_GRAPHQL_URL: Final[str] = "https://graphql.anilist.co"
MAX_IMAGE_BYTES: Final[int] = 10 * 1024 * 1024  # 10 MB safety cap
MAX_CANDIDATES_TO_PROBE: Final[int] = 6

_MEDIA_QUERY: Final[str] = """
query ($page: Int, $perPage: Int, $sort: [MediaSort]) {
  Page(page: $page, perPage: $perPage) {
    media(type: ANIME, sort: $sort, isAdult: false, status_in: [RELEASING, FINISHED]) {
      id
      title {
        english
        romaji
      }
      description(asHtml: false)
      averageScore
      seasonYear
      siteUrl
      coverImage {
        extraLarge
        large
      }
      bannerImage
      characters(sort: [ROLE, FAVOURITES_DESC], perPage: 3) {
        edges {
          role
          node {
            name {
              full
            }
            image {
              large
            }
          }
        }
      }
      relations {
        edges {
          relationType
          node {
            type
            seasonYear
            status
            coverImage {
              extraLarge
              large
            }
            relations {
              edges {
                relationType
                node {
                  type
                  seasonYear
                  status
                  coverImage {
                    extraLarge
                    large
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_SEASON_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d+(?:st|nd|rd|th)?\s+season|season\s+\d+|part\s+\d+|cour\s+\d+|final\s+season|movie|film|ova|special)\b.*$",
    re.IGNORECASE,
)


def _franchise_key(title: str) -> str:
    """Normalize an anime title to its base franchise name to avoid duplicates in a Top N."""
    base = title.split(":", 1)[0].split(" - ", 1)[0]
    base = _SEASON_SUFFIX_RE.sub("", base)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", base.lower()).split())


class AnimeSourceError(RuntimeError):
    """Raised when fetching anime data or images fails."""


@dataclass(frozen=True, slots=True)
class RawAnimeItem:
    """Raw anime entry and ranked HD image candidates fetched from an external source."""

    source: str
    title: str
    raw_description: str
    image_url: str | None
    source_url: str | None = None
    score: int | None = None
    year: int | None = None
    candidate_image_urls: tuple[str, ...] = ()
    main_character_name: str | None = None


_TMDB_SIZE_RE: Final[re.Pattern[str]] = re.compile(
    r"(https://image\.tmdb\.org/t/p/)w\d+(/)",
    re.IGNORECASE,
)


def upgrade_tmdb_url(url: str) -> str:
    """Rewrite resized TMDB URLs (e.g. `/w500/`) to full-resolution `/original/`."""
    return _TMDB_SIZE_RE.sub(r"\1original\2", url)


def _dedupe_urls(urls: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for url in urls:
        cleaned = upgrade_tmdb_url(url.strip())
        if cleaned and cleaned.startswith(("http://", "https://")) and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered)


def _collect_sequel_covers(relations_obj: Any, out: list[tuple[int, str]]) -> None:
    edges = relations_obj.get("edges") if isinstance(relations_obj, dict) else None
    if not isinstance(edges, list):
        return
    for edge in edges:
        if not isinstance(edge, dict) or edge.get("relationType") != "SEQUEL":
            continue
        node = edge.get("node")
        if not isinstance(node, dict) or node.get("type") != "ANIME":
            continue
        if node.get("status") not in {"RELEASING", "FINISHED", "NOT_YET_RELEASED", None}:
            continue
        cover = node.get("coverImage") or {}
        raw_img = cover.get("extraLarge") or cover.get("large")
        if raw_img:
            year = int(node["seasonYear"]) if isinstance(node.get("seasonYear"), int) else 0
            out.append((year, str(raw_img).strip()))
        # Follow nested SEQUEL hop so long-running series resolve to a newer arc
        if node.get("relations"):
            _collect_sequel_covers(node.get("relations"), out)


def _extract_latest_sequel_cover(entry: dict[str, Any]) -> str | None:
    """Return the cover image of the newest sequel anime arc (up to 2 hops)."""
    sequels: list[tuple[int, str]] = []
    _collect_sequel_covers(entry.get("relations"), sequels)
    if not sequels:
        return None
    sequels.sort(key=lambda pair: pair[0], reverse=True)
    return sequels[0][1]


def _extract_main_character(entry: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return `(name, portrait_url)` of the main character if available."""
    chars = entry.get("characters") or {}
    edges = chars.get("edges") if isinstance(chars, dict) else None
    if not isinstance(edges, list):
        return None, None

    fallback: tuple[str | None, str | None] = (None, None)
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node")
        if not isinstance(node, dict):
            continue
        name_obj = node.get("name") or {}
        name = str(name_obj.get("full") or "").strip() or None
        img_obj = node.get("image") or {}
        img_url = str(img_obj.get("large") or "").strip() or None
        if edge.get("role") == "MAIN" and img_url:
            return name, img_url
        if fallback == (None, None) and img_url:
            fallback = (name, img_url)
    return fallback


def score_image_quality(width: int, height: int) -> float:
    """Score an image candidate for a crisp 9:16 vertical TikTok/Telegram slide."""
    if width <= 0 or height <= 0:
        return -1.0
    pixels = float(width * height)
    # Strongly favor sharper HD assets while capping runaway sizes
    res_score = min(pixels / 1_000_000.0, 2.5) * 40.0

    # Ideal ratio is portrait (around 0.6–0.75 for covers/characters, 0.5625 for 9:16)
    ratio = width / height
    if ratio <= 0.85:
        aspect_score = 45.0 - abs(ratio - 0.65) * 35.0
    elif ratio <= 1.1:
        aspect_score = 22.0
    else:
        aspect_score = max(0.0, 10.0 - (ratio - 1.1) * 15.0)

    # Penalize low-res thumbnails (460px AniList covers lose clarity in full-screen 1080x1920)
    if width < 400 or height < 350:
        penalty = 90.0
    elif width < 650:
        penalty = 20.0
    else:
        penalty = 0.0
    return res_score + aspect_score - penalty


def score_pil_image(img: Image.Image) -> float:
    """Score an actual image, penalizing white-background logos and flat/blank art."""
    base = score_image_quality(*img.size)
    # Analyze a small RGB thumbnail for fast white-ratio & contrast checks
    thumb = img.convert("RGB")
    thumb.thumbnail((96, 96))
    raw_bytes = thumb.tobytes()
    total_pixels = max(1, len(raw_bytes) // 3)
    near_white = 0
    for i in range(0, len(raw_bytes), 3):
        if raw_bytes[i] > 235 and raw_bytes[i + 1] > 235 and raw_bytes[i + 2] > 235:
            near_white += 1
    white_ratio = near_white / total_pixels

    stat = ImageStat.Stat(thumb.convert("L"))
    stddev = float(stat.stddev[0]) if stat.stddev else 0.0

    # Penalize title-on-white-background cards (e.g. >40% white pixels)
    white_penalty = 85.0 if white_ratio > 0.40 else (30.0 if white_ratio > 0.25 else 0.0)
    # Penalize very flat/washed-out images
    flat_penalty = 40.0 if stddev < 28.0 else 0.0
    return base - white_penalty - flat_penalty


def _clean_description(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    stripped = _TAG_RE.sub(" ", unescaped)
    return " ".join(stripped.split())


def _parse_anilist_media(payload: dict[str, Any]) -> list[RawAnimeItem]:
    try:
        media_list = payload["data"]["Page"]["media"]
    except (KeyError, TypeError) as exc:
        raise AnimeSourceError("Unexpected AniList GraphQL response shape.") from exc

    if not isinstance(media_list, list):
        raise AnimeSourceError("AniList media list is missing.")

    items: list[RawAnimeItem] = []
    for entry in media_list:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        if not title:
            continue

        cover = entry.get("coverImage") or {}
        latest_sequel_img = _extract_latest_sequel_cover(entry)
        main_char_name, main_char_img = _extract_main_character(entry)

        # Priority order: latest arc cover -> extraLarge cover -> main character portrait -> large cover
        raw_candidates: list[str] = []
        if latest_sequel_img:
            raw_candidates.append(latest_sequel_img)
        if cover.get("extraLarge"):
            raw_candidates.append(str(cover["extraLarge"]))
        if main_char_img:
            raw_candidates.append(main_char_img)
        if cover.get("large"):
            raw_candidates.append(str(cover["large"]))
        if entry.get("bannerImage"):
            raw_candidates.append(str(entry["bannerImage"]))

        candidates = _dedupe_urls(raw_candidates)
        image_url = candidates[0] if candidates else None
        source_url = str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None
        score = int(entry["averageScore"]) if isinstance(entry.get("averageScore"), int) else None
        year = int(entry["seasonYear"]) if isinstance(entry.get("seasonYear"), int) else None

        items.append(
            RawAnimeItem(
                source="anilist",
                title=title,
                raw_description=_clean_description(entry.get("description")),
                image_url=image_url,
                source_url=source_url,
                score=score,
                year=year,
                candidate_image_urls=candidates,
                main_character_name=main_char_name,
            )
        )
    return items


_TRUSTED_ANIME_DOMAINS: Final[tuple[str, ...]] = (
    "anilist.co",
    "myanimelist.net",
    "kitsu.io",
    "crunchyroll.com",
    "anitrendz.net",
    "animenewsnetwork.com",
    "gamerantimages.com",
    "cbrimages.com",
    "screenrantimages.com",
    "alphacoders.com",
    "zerochan.net",
    "wikia.nocookie.net",
    "fandom.com",
)


_FUNNY_ANIME_DOMAINS: Final[tuple[str, ...]] = (
    *_TRUSTED_ANIME_DOMAINS,
    "srcdn.com",
    "oricon-group.com",
    "i.pinimg.com",
)


def _is_trusted_anime_image(url: str) -> bool:
    lowered = url.lower()
    return any(domain in lowered for domain in _TRUSTED_ANIME_DOMAINS)


def score_funny_pil_image(img: Image.Image) -> float:
    """Score a funny anime reaction/screenshot (accepts 16:9, square & vertical cleanly)."""
    w, h = img.size
    if w < 420 or h < 320:
        return -90.0
    pixels = float(w * h)
    res_score = min(pixels / 1_000_000.0, 2.0) * 40.0
    ratio = w / h
    # Strongly prefer well-framed single-frame close-ups (near square / 4:3 / soft portrait)
    # that won't crop heads or split characters when fitted into the 1080px hero poster.
    if 0.72 <= ratio <= 1.50:
        aspect_score = 52.0
    elif 1.50 < ratio <= 1.85:
        aspect_score = 32.0
    elif 0.50 <= ratio < 0.72:
        aspect_score = 16.0
    else:
        aspect_score = -35.0

    thumb = img.convert("RGB")
    thumb.thumbnail((96, 96))
    raw_bytes = thumb.tobytes()
    total_pixels = max(1, len(raw_bytes) // 3)
    near_white = sum(
        1 for i in range(0, len(raw_bytes), 3)
        if raw_bytes[i] > 235 and raw_bytes[i + 1] > 235 and raw_bytes[i + 2] > 235
    )
    white_ratio = near_white / total_pixels
    stat = ImageStat.Stat(thumb.convert("L"))
    stddev = float(stat.stddev[0]) if stat.stddev else 0.0
    white_penalty = 85.0 if white_ratio > 0.42 else (25.0 if white_ratio > 0.28 else 0.0)
    flat_penalty = 40.0 if stddev < 28.0 else 0.0
    return res_score + aspect_score - white_penalty - flat_penalty


def search_funny_anime_urls(title: str, max_results: int = 8) -> list[str]:
    """Search DuckDuckGo for verified funny reaction/scene screenshots of a specific anime."""
    try:
        from ddgs import DDGS  # type: ignore[import-not-found]
    except ImportError:
        logger.debug("ddgs is not installed; skipping funny anime screenshot search.")
        return []

    query = f"{title} funny face closeup anime screenshot -edit -cosplay -subtitles -meme"
    try:
        results = list(DDGS().images(query, max_results=max_results))
    except Exception as exc:
        logger.warning("Funny anime image search failed for %r: %s", title, exc)
        return []

    key_tokens = [tok for tok in _franchise_key(title).split() if len(tok) >= 3]
    urls: list[str] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        raw_url = str(entry.get("image") or "").strip()
        if not raw_url.startswith(("http://", "https://")):
            continue
        low_url = raw_url.lower()
        if not any(domain in low_url for domain in _FUNNY_ANIME_DOMAINS):
            continue
        # Reject unrelated wallpapers/cars by requiring all distinctive anime title tokens in metadata
        meta = f"{entry.get('title') or ''} {low_url}".lower()
        if key_tokens and not all(tok in meta for tok in key_tokens):
            continue
        raw_w = entry.get("width")
        raw_h = entry.get("height")
        if isinstance(raw_w, int) and raw_w > 0 and raw_w < 420:
            continue
        if isinstance(raw_h, int) and raw_h > 0 and raw_h < 320:
            continue
        urls.append(raw_url)
    return urls


def search_key_visual_urls(query: str, max_results: int = 6) -> list[str]:
    """Search the web for official anime key visual image URLs via DuckDuckGo (ddgs)."""
    try:
        from ddgs import DDGS
    except ImportError:
        logger.debug("ddgs is not installed; skipping web key visual search.")
        return []

    try:
        results = list(DDGS().images(query, max_results=max_results))
    except Exception as exc:
        logger.warning("Key visual search failed for %r: %s", query, exc)
        return []

    urls: list[str] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("image")
        if (
            isinstance(raw, str)
            and raw.startswith(("http://", "https://"))
            and _is_trusted_anime_image(raw)
        ):
            urls.append(raw.strip())
    return urls


def build_aesthetic_art_query(item: RawAnimeItem) -> str:
    """Build a query for the most aesthetic, iconic vertical HD artwork of an anime."""
    return f"{item.title} aesthetic wallpaper art HD vertical anime"


def build_key_visual_query(item: RawAnimeItem) -> str:
    """Build a targeted query prioritizing the latest arc key visual."""
    current_year = datetime.now(timezone.utc).year
    if item.year is not None and item.year < current_year - 2:
        return f"{item.title} latest arc key visual {current_year} anime official"
    return f"{item.title} key visual anime official"


async def fetch_kitsu_poster_url(
    title: str,
    *,
    year: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> str | None:
    """Look up a matching official high-resolution Kitsu `posterImage.original` URL."""
    cleaned = title.strip()
    if not cleaned:
        return None
    target_key = _franchise_key(cleaned) or cleaned.lower()
    params = {"filter[text]": cleaned, "page[limit]": "5"}
    try:
        if http_client is not None:
            resp = await http_client.get("https://kitsu.io/api/edge/anime", params=params, timeout=12.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get("https://kitsu.io/api/edge/anime", params=params, timeout=12.0)
        resp.raise_for_status()
        data = resp.json().get("data") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("Kitsu HD poster lookup skipped for %r: %s", title, exc)
        return None

    best_url: str | None = None
    best_rank = -1
    for entry in data:
        if not isinstance(entry, dict):
            continue
        attrs = entry.get("attributes") or {}
        titles = attrs.get("titles") or {}
        candidates = [
            str(attrs.get("canonicalTitle") or ""),
            str(titles.get("en") or ""),
            str(titles.get("en_jp") or ""),
        ]
        if not any((_franchise_key(c) or c.lower()) == target_key for c in candidates if c.strip()):
            continue
        orig = str(((attrs.get("posterImage") or {}).get("original")) or "").strip()
        if not orig.startswith(("http://", "https://")):
            continue
        rank = 1
        start_str = str(attrs.get("startDate") or "")
        if year is not None and len(start_str) >= 4 and start_str[:4].isdigit():
            diff = abs(int(start_str[:4]) - year)
            if diff == 0:
                rank = 4
            elif diff == 1:
                rank = 2
        if cleaned.lower() in {c.lower().strip() for c in candidates if c.strip()}:
            rank += 2
        if rank > best_rank:
            best_rank = rank
            best_url = orig
    return best_url


class AniListClient:
    """Lightweight async AniList GraphQL client + Kitsu HD poster + web key visual search."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        key_visual_search: Callable[[str, int], list[str]] | None = None,
        funny_image_search: Callable[[str, int], list[str]] | None = None,
        enable_kitsu_hd: bool | None = None,
    ) -> None:
        self._external_client = http_client
        self._key_visual_search = key_visual_search or search_key_visual_urls
        self._funny_image_search = funny_image_search or search_funny_anime_urls
        # Enabled automatically in production; off by default when mock http_client is injected.
        self._enable_kitsu_hd = (http_client is None) if enable_kitsu_hd is None else enable_kitsu_hd

    async def _post_graphql(self, variables: dict[str, Any]) -> dict[str, Any]:
        body = {"query": _MEDIA_QUERY, "variables": variables}
        try:
            if self._external_client is not None:
                response = await self._external_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
            else:
                async with httpx.AsyncClient() as client:
                    response = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise AnimeSourceError(f"AniList HTTP error: {exc}") from exc
        data = response.json()
        if not isinstance(data, dict):
            raise AnimeSourceError("Unexpected non-object JSON payload from AniList.")
        return data

    async def fetch_by_sort(self, sort: list[str], limit: int = 5) -> list[RawAnimeItem]:
        """Fetch non-adult anime entries deduplicated by franchise (no duplicate seasons)."""
        safe_limit = max(1, min(limit, 10))
        fetch_count = min(max(safe_limit * 3, 10), 25)
        payload = await self._post_graphql({"page": 1, "perPage": fetch_count, "sort": sort})
        raw_items = _parse_anilist_media(payload)

        seen_franchises: set[str] = set()
        unique: list[RawAnimeItem] = []
        for item in raw_items:
            key = _franchise_key(item.title)
            if key and key in seen_franchises:
                continue
            if key:
                seen_franchises.add(key)
            unique.append(item)
            if len(unique) >= safe_limit:
                break
        return unique

    async def fetch_trending(self, limit: int = 5) -> list[RawAnimeItem]:
        """Fetch currently trending anime with HD cover images."""
        return await self.fetch_by_sort(["TRENDING_DESC"], limit=limit)

    async def fetch_popular(self, limit: int = 5) -> list[RawAnimeItem]:
        """Fetch top-rated popular anime with HD cover images."""
        return await self.fetch_by_sort(["SCORE_DESC", "POPULARITY_DESC"], limit=limit)

    async def download_image(self, url: str) -> tuple[bytes, str]:
        """Download a remote image and return `(bytes, mime_type)`."""
        if not url.startswith(("http://", "https://")):
            raise AnimeSourceError(f"Refusing non-http(s) image URL: {url!r}")
        try:
            if self._external_client is not None:
                response = await self._external_client.get(url, timeout=20.0)
            else:
                async with httpx.AsyncClient(
                    follow_redirects=True,
                    headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
                ) as client:
                    response = await client.get(url, timeout=20.0)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise AnimeSourceError(f"Failed to download image {url!r}: {exc}") from exc
        content = response.content
        if len(content) > MAX_IMAGE_BYTES:
            raise AnimeSourceError("Downloaded image exceeds 10 MB safety limit.")
        content_type = response.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        if not content_type.startswith("image/"):
            content_type = "image/jpeg"
        return content, content_type

    async def select_best_image(
        self,
        item: RawAnimeItem,
        *,
        use_key_visual_search: bool = True,
        prefer_aesthetic_art: bool = False,
    ) -> tuple[bytes, str]:
        """Select the best HD image: iconic aesthetic art for Anecdotes, official/latest-arc for News."""
        current_year = datetime.now(timezone.utc).year
        is_long_running = item.year is not None and item.year < current_year - 2

        base_urls = list(item.candidate_image_urls) or ([item.image_url] if item.image_url else [])
        if self._enable_kitsu_hd:
            kitsu_url = await fetch_kitsu_poster_url(item.title, year=item.year)
            if kitsu_url:
                base_urls = [kitsu_url, *base_urls]
        best_score = -999.0
        best_result: tuple[bytes, str] | None = None
        last_error: AnimeSourceError | None = None

        async def _probe(urls: list[str]) -> None:
            nonlocal best_score, best_result, last_error
            for url in urls:
                try:
                    raw_bytes, mime_type = await self.download_image(url)
                except AnimeSourceError as exc:
                    last_error = exc
                    continue
                try:
                    with Image.open(io.BytesIO(raw_bytes)) as img:
                        img_score = score_pil_image(img)
                except OSError:
                    img_score = 0.0
                if best_result is None or img_score > best_score:
                    best_score = img_score
                    best_result = (raw_bytes, mime_type)

        if prefer_aesthetic_art:
            # Anecdotes: prioritize verified funny reaction/scene screenshots of THIS anime first,
            # falling back cleanly to authentic AniList/Kitsu HD artwork if none pass validation.
            if use_key_visual_search and self._external_client is None:
                funny_urls = await asyncio.to_thread(self._funny_image_search, item.title, 8)
                for url in list(_dedupe_urls(funny_urls)[:MAX_CANDIDATES_TO_PROBE]):
                    try:
                        raw_bytes, mime_type = await self.download_image(url)
                    except AnimeSourceError as exc:
                        last_error = exc
                        continue
                    try:
                        with Image.open(io.BytesIO(raw_bytes)) as img:
                            f_score = score_funny_pil_image(img)
                    except OSError:
                        continue
                    if f_score >= 25.0 and (best_result is None or f_score > best_score):
                        best_score = f_score
                        best_result = (raw_bytes, mime_type)
            if best_result is None:
                await _probe(list(_dedupe_urls(base_urls)[:MAX_CANDIDATES_TO_PROBE]))
        elif is_long_running and use_key_visual_search:
            # Long-running shows (e.g. One Piece 1999): fetch latest arc key visual first
            query = build_key_visual_query(item)
            searched = await asyncio.to_thread(self._key_visual_search, query, 5)
            ordered = _dedupe_urls(searched + base_urls)
            await _probe(list(ordered[:MAX_CANDIDATES_TO_PROBE]))
        else:
            # Recent anime: keep the authentic official AniList key visual untouched!
            await _probe(list(_dedupe_urls(base_urls)[:MAX_CANDIDATES_TO_PROBE]))
            # Fallback to web search ONLY if AniList cover was missing or scored poorly (e.g. white logo/low-res)
            if use_key_visual_search and (best_result is None or best_score < 20.0):
                query = build_key_visual_query(item)
                searched = await asyncio.to_thread(self._key_visual_search, query, 4)
                await _probe(list(_dedupe_urls(searched)[:4]))

        if best_result is None:
            raise last_error or AnimeSourceError(f"Failed to download any image for {item.title!r}.")
        return best_result


async def fetch_raw_items(
    category: Category,
    limit: int = 3,
    *,
    client: AniListClient | None = None,
) -> list[RawAnimeItem]:
    """Select the best AniList sort strategy for a carousel category."""
    anilist = client or AniListClient()
    if category in {Category.TOP_MOIS, Category.ACTUS}:
        return await anilist.fetch_trending(limit=limit)
    if category is Category.ANECDOTE:
        # Pick fresh, varied ultra-famous franchises from the top 25 most popular anime
        pool = await anilist.fetch_by_sort(["POPULARITY_DESC"], limit=10)
        if len(pool) <= limit:
            return pool
        return random.sample(pool, k=limit)
    return await anilist.fetch_popular(limit=limit)
