"""Multi-source monthly anime releases fetcher (AniList + Kitsu) with leak/date rules."""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Final

import httpx

from bot.services.anime_sources import (
    ANILIST_GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    _franchise_key,
)
from bot.services.image_enhancer import enhance_image_bytes

logger = logging.getLogger(__name__)

KITSU_ANIME_URL: Final[str] = "https://kitsu.io/api/edge/anime"
RELEASES_PER_SLIDE: Final[int] = 4

_MONTHLY_ANILIST_QUERY: Final[str] = """
query ($page: Int, $perPage: Int, $startGreater: FuzzyDateInt, $startLesser: FuzzyDateInt) {
  Page(page: $page, perPage: $perPage) {
    pageInfo {
      hasNextPage
    }
    media(
      type: ANIME
      isAdult: false
      format_in: [TV, TV_SHORT, ONA]
      status_in: [RELEASING, FINISHED, NOT_YET_RELEASED]
      startDate_greater: $startGreater
      startDate_lesser: $startLesser
      sort: [START_DATE, POPULARITY_DESC]
    ) {
      id
      title {
        english
        romaji
        native
      }
      synonyms
      format
      status
      startDate {
        year
        month
        day
      }
      siteUrl
      coverImage {
        extraLarge
        large
      }
      bannerImage
      studios(isMain: true) {
        nodes {
          name
        }
      }
      trailer {
        id
        site
      }
    }
  }
}
"""

_SEASON_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:season\s*(\d+)|(\d+)(?:st|nd|rd|th)\s+season|part\s*(\d+)|cour\s*(\d+))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ReleaseEntry:
    """Single anime release item ready for the monthly carousel."""

    title: str
    release_date: date | None
    season_label: str
    is_official: bool
    source: str
    image_url: str | None = None
    source_url: str | None = None
    image_bytes: bytes | None = None
    studio: str | None = None
    has_trailer: bool = False
    alt_titles: tuple[str, ...] = ()


def infer_season_label(title: str, fmt: str | None = None) -> str:
    """Infer a compact French badge like `SAISON 2`, `PARTIE 2`, or `NOUVEAU`."""
    match = _SEASON_RE.search(title)
    if match:
        if match.group(1) or match.group(2):
            num = match.group(1) or match.group(2)
            return f"SAISON {num}"
        if match.group(3):
            return f"PARTIE {match.group(3)}"
        if match.group(4):
            return f"COUR {match.group(4)}"
    if fmt and fmt.upper() == "ONA":
        return "ONA"
    return "NOUVEAU"


def _season_name_for_month(month: int) -> str:
    if month in {12, 1, 2}:
        return "winter"
    if month in {3, 4, 5}:
        return "spring"
    if month in {6, 7, 8}:
        return "summer"
    return "fall"


def _safe_date(year: int | None, month: int | None, day: int | None) -> date | None:
    if not year or not month or not day:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _fuzzy_bounds(year: int, month: int) -> tuple[int, int]:
    """Return exclusive (startGreater, startLesser) FuzzyDateInt bounds for a month."""
    last_day = calendar.monthrange(year, month)[1]
    start_gt = year * 10000 + month * 100
    start_lt = year * 10000 + month * 100 + last_day + 1
    return start_gt, start_lt


async def fetch_month_releases_anilist(
    year: int,
    month: int,
    *,
    max_pages: int = 4,
    http_client: httpx.AsyncClient | None = None,
) -> list[ReleaseEntry]:
    """Fetch all AniList anime releases starting in the given `(year, month)`."""
    start_gt, start_lt = _fuzzy_bounds(year, month)
    entries: list[ReleaseEntry] = []

    for page in range(1, max_pages + 1):
        body = {
            "query": _MONTHLY_ANILIST_QUERY,
            "variables": {
                "page": page,
                "perPage": 50,
                "startGreater": start_gt,
                "startLesser": start_lt,
            },
        }
        try:
            if http_client is not None:
                resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
            else:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("AniList monthly fetch failed (page %s): %s", page, exc)
            break

        page_data = (payload.get("data") or {}).get("Page") or {}
        media_list = page_data.get("media") or []
        if not isinstance(media_list, list):
            break

        for item in media_list:
            if not isinstance(item, dict):
                continue
            titles = item.get("title") or {}
            title = str(titles.get("english") or titles.get("romaji") or "").strip()
            if not title:
                continue
            raw_alts: list[str] = []
            for key_name in ("english", "romaji", "native"):
                val = titles.get(key_name)
                if isinstance(val, str) and val.strip():
                    raw_alts.append(val.strip())
            syns = item.get("synonyms")
            if isinstance(syns, list):
                for s_val in syns:
                    if isinstance(s_val, str) and s_val.strip():
                        raw_alts.append(s_val.strip())
            alt_titles = tuple(dict.fromkeys(raw_alts))
            sd = item.get("startDate") or {}
            rel_date = _safe_date(sd.get("year"), sd.get("month"), sd.get("day"))
            # Exact day confirmed on AniList => official; missing day => unconfirmed/leak
            is_official = rel_date is not None
            cover = item.get("coverImage") or {}
            img_url = str(cover.get("extraLarge") or cover.get("large") or item.get("bannerImage") or "").strip() or None
            studios_obj = item.get("studios") or {}
            studio_nodes = studios_obj.get("nodes") if isinstance(studios_obj, dict) else None
            studio_name: str | None = None
            if isinstance(studio_nodes, list) and studio_nodes:
                first_studio = studio_nodes[0]
                if isinstance(first_studio, dict) and first_studio.get("name"):
                    studio_name = str(first_studio["name"]).strip()
            trailer_obj = item.get("trailer")
            has_trailer = isinstance(trailer_obj, dict) and bool(trailer_obj.get("id"))
            entries.append(
                ReleaseEntry(
                    title=title,
                    release_date=rel_date,
                    season_label=infer_season_label(title, str(item.get("format") or "")),
                    is_official=is_official,
                    source="anilist",
                    image_url=img_url,
                    source_url=str(item.get("siteUrl")).strip() if item.get("siteUrl") else None,
                    studio=studio_name,
                    has_trailer=has_trailer,
                    alt_titles=alt_titles,
                )
            )

        has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
        if not has_next:
            break
    return entries


async def fetch_month_releases_kitsu(
    year: int,
    month: int,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> list[ReleaseEntry]:
    """Secondary source (Kitsu API) to catch missing releases & cross-check dates."""
    season = _season_name_for_month(month)
    params = {
        "filter[season]": season,
        "filter[seasonYear]": str(year),
        "page[limit]": "20",
        "sort": "popularityRank",
    }
    try:
        if http_client is not None:
            resp = await http_client.get(KITSU_ANIME_URL, params=params, timeout=20.0)
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.get(KITSU_ANIME_URL, params=params, timeout=20.0)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Kitsu monthly fetch failed: %s", exc)
        return []

    data_list = payload.get("data") or []
    if not isinstance(data_list, list):
        return []

    entries: list[ReleaseEntry] = []
    for item in data_list:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") or {}
        raw_start = attrs.get("startDate")
        rel_date: date | None = None
        if isinstance(raw_start, str) and len(raw_start) >= 10:
            try:
                rel_date = date.fromisoformat(raw_start[:10])
            except ValueError:
                rel_date = None
        if rel_date is None or rel_date.year != year or rel_date.month != month:
            continue

        titles = attrs.get("titles") or {}
        title = str(
            attrs.get("canonicalTitle")
            or titles.get("en")
            or titles.get("en_jp")
            or ""
        ).strip()
        if not title:
            continue
        k_alts: list[str] = []
        for raw_t in (
            attrs.get("canonicalTitle"),
            titles.get("en"),
            titles.get("en_us"),
            titles.get("en_jp"),
            titles.get("ja_jp"),
        ):
            if isinstance(raw_t, str) and raw_t.strip():
                k_alts.append(raw_t.strip())
        abbrevs = attrs.get("abbreviatedTitles")
        if isinstance(abbrevs, list):
            for ab in abbrevs:
                if isinstance(ab, str) and ab.strip():
                    k_alts.append(ab.strip())

        poster = attrs.get("posterImage") or {}
        img_url = str(poster.get("large") or poster.get("original") or "").strip() or None
        slug = attrs.get("slug")
        source_url = f"https://kitsu.io/anime/{slug}" if slug else None
        entries.append(
            ReleaseEntry(
                title=title,
                release_date=rel_date,
                season_label=infer_season_label(title, str(attrs.get("subtype") or "")),
                is_official=True,
                source="kitsu",
                image_url=img_url,
                source_url=source_url,
                alt_titles=tuple(dict.fromkeys(k_alts)),
            )
        )
    return entries


_CJK_RE: Final[re.Pattern[str]] = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_JP_SEASON_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:第\s*\d+\s*期|season\s*\d+|\d+(?:st|nd|rd|th)\s+season|part\s*\d+|cour\s*\d+|パート\s*\d+|その\d+)",
    re.IGNORECASE,
)


def _entry_rank(entry: ReleaseEntry) -> tuple[int, int, int, int]:
    return (
        1 if entry.is_official else 0,
        1 if entry.release_date is not None else 0,
        1 if entry.source == "anilist" else 0,
        1 if entry.image_url else 0,
    )


def _dedup_keys(entry: ReleaseEntry) -> set[str]:
    """Build cross-language dedup keys across English, romaji, Japanese native & synonym titles."""
    keys: set[str] = set()
    for raw in (entry.title, *entry.alt_titles):
        txt = raw.strip()
        if not txt:
            continue
        fk = _franchise_key(txt)
        if fk and len(fk) >= 3:
            keys.add(f"fk:{fk}")
        # Normalized CJK native title (matches AniList `native` ↔ Kitsu `ja_jp` across EN/JP names)
        if _CJK_RE.search(txt):
            jp_base = _JP_SEASON_RE.sub("", txt.lower())
            jp_norm = re.sub(r"[\s:：・!！?？「」『』()（）\-–—〜~、。×x]+", "", jp_base)
            if len(jp_norm) >= 3:
                keys.add(f"jp:{jp_norm}")
        else:
            # Strip season/part/cour tokens and trailing digits (e.g. `One Punch Man 3 Part 2` == `Season 3 Part 2`)
            lat_base = _JP_SEASON_RE.sub(" ", txt.lower())
            lat_base = re.sub(r"\b\d+\b", " ", lat_base)
            lat_norm = re.sub(r"[^a-z0-9]+", "", lat_base)
            if len(lat_norm) >= 6:
                keys.add(f"lt:{lat_norm}")
    if not keys:
        fallback = entry.title.lower().strip()
        if fallback:
            keys.add(f"fb:{fallback}")
    return keys


def merge_and_filter_releases(
    entries: Sequence[ReleaseEntry],
    *,
    today: date,
) -> list[ReleaseEntry]:
    """Deduplicate across EN/JP/romaji/native/synonyms and enforce official-vs-leak date rules.

    Rule:
    - Official entries (`is_official=True`) are always kept.
    - Unconfirmed/leak entries (`is_official=False`) are kept ONLY if
      `release_date is None` or `release_date > today`. Past leaks are dropped.
    """
    groups: dict[int, ReleaseEntry] = {}
    key_to_group: dict[str, int] = {}
    next_gid = 0

    for entry in entries:
        if not entry.is_official and entry.release_date is not None and entry.release_date <= today:
            continue
        keys = _dedup_keys(entry)
        matched_gids = {key_to_group[k] for k in keys if k in key_to_group}
        if not matched_gids:
            gid = next_gid
            next_gid += 1
            groups[gid] = entry
        else:
            gid = min(matched_gids)
            winner = groups[gid]
            for other_gid in matched_gids:
                other = groups.pop(other_gid) if other_gid != gid else winner
                if _entry_rank(other) > _entry_rank(winner):
                    winner = other
            if _entry_rank(entry) > _entry_rank(winner):
                winner = entry
            groups[gid] = winner
            # Repoint all keys belonging to merged groups to canonical `gid`
            for k_old, g_old in list(key_to_group.items()):
                if g_old in matched_gids:
                    key_to_group[k_old] = gid
        for k in keys:
            key_to_group[k] = gid

    result = list(groups.values())
    result.sort(
        key=lambda e: (
            e.release_date is None,
            e.release_date or date.max,
            e.title.lower(),
        )
    )
    return result


def paginate_releases(
    entries: Sequence[ReleaseEntry],
    per_page: int = RELEASES_PER_SLIDE,
) -> list[list[ReleaseEntry]]:
    """Split monthly releases into pages of `per_page` (default 6)."""
    if per_page <= 0:
        raise ValueError("per_page must be positive.")
    return [list(entries[i : i + per_page]) for i in range(0, len(entries), per_page)]


async def download_release_images(
    entries: Sequence[ReleaseEntry],
    *,
    http_client: httpx.AsyncClient | None = None,
) -> list[ReleaseEntry]:
    """Concurrently download poster images for a page of releases."""
    sem = asyncio.Semaphore(6)

    async def _fetch_one(entry: ReleaseEntry) -> ReleaseEntry:
        if not entry.image_url or not entry.image_url.startswith(("http://", "https://")):
            return entry
        async with sem:
            try:
                if http_client is not None:
                    resp = await http_client.get(entry.image_url, timeout=15.0)
                else:
                    async with httpx.AsyncClient(follow_redirects=True) as client:
                        resp = await client.get(entry.image_url, timeout=15.0)
                resp.raise_for_status()
                if len(resp.content) <= MAX_IMAGE_BYTES:
                    hd_bytes, _ = await enhance_image_bytes(
                        resp.content,
                        mode="anime",
                        min_width=460,
                    )
                    return replace(entry, image_bytes=hd_bytes)
            except httpx.HTTPError as exc:
                logger.debug("Release image skipped (%s): %s", entry.title, exc)
            return entry

    return list(await asyncio.gather(*(_fetch_one(e) for e in entries)))


async def fetch_all_month_releases(
    year: int,
    month: int,
    *,
    today: date | None = None,
) -> list[ReleaseEntry]:
    """Query AniList + Kitsu concurrently, deduplicate, and apply leak filtering."""
    ref_today = today or date.today()
    anilist_res, kitsu_res = await asyncio.gather(
        fetch_month_releases_anilist(year, month),
        fetch_month_releases_kitsu(year, month),
    )
    return merge_and_filter_releases([*anilist_res, *kitsu_res], today=ref_today)
