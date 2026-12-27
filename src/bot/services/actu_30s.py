"""'1 Actu en 30s' — fast 4-beat breaking anime announcement video generator.

Exact 30-second editorial template (scales cleanly to actual ElevenLabs voice duration):
- 0–3 s   : Hook announcement — HD key visual + big title overlay ("ANNONCE CHOC")
- 3–20 s  : Verified details (date, studio, format) — 4 or 5 muted trailer/visual shots
- 20–26 s : Why it matters — official key visual / cover ("POURQUOI C'EST ÉNORME")
- 26–30 s : Audience question — darkened visual + bold "TON AVIS ?" CTA overlay
"""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import re
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

import httpx
from PIL import Image, ImageDraw

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.anime_sources import (
    ANILIST_GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    _franchise_key,
    fetch_kitsu_poster_url,
)
from bot.services.cleanup import cleanup_old_videos
from bot.services.elevenlabs_client import ElevenLabsClient
from bot.services.image_enhancer import enhance_image_bytes
from bot.services.music_sync import MusicAnalysis, analyze_music_track, snap_to_beat
from bot.services.narrated_video import (
    _DEFAULT_CLIPS_DIR,
    _DEFAULT_MUSIC_VOLUME,
    _DEFAULT_SONGS_DIR,
    _VIDEO_EXTS,
    _probe_audio_duration,
    find_local_clips,
    pick_background_music,
)
from bot.services.slide_renderer import (
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    _draw_tracked_text,
    _load_font,
    _measure_tracked_width,
    _wrap_to_pixel_width,
)
from bot.services.subtitle_builder import build_tiktok_ass, escape_ass_filter_path
from bot.services.trailer_extractor import (
    ensure_clean_trailer_reel,
    fetch_full_muted_trailer,
    fetch_longer_official_trailer,
    is_subtitled_upload,
    probe_clip_duration,
    probe_youtube_metadata,
)
from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH, VideoBuildError, resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

_SAFE_LEFT: Final[int] = 74
_SAFE_RIGHT: Final[int] = 106
_CONTENT_W: Final[int] = SLIDE_WIDTH - _SAFE_LEFT - _SAFE_RIGHT
_SAFE_TOP: Final[int] = 205
_BG_OBSIDIAN: Final[tuple[int, int, int]] = (7, 8, 13)
_VIVID_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_EMERALD: Final[tuple[int, int, int]] = (52, 211, 153)
_AMBER: Final[tuple[int, int, int]] = (251, 191, 36)
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")

_FR_MONTH_SHORT: Final[dict[int, str]] = {
    1: "JANV.",
    2: "FÉVR.",
    3: "MARS",
    4: "AVR.",
    5: "MAI",
    6: "JUIN",
    7: "JUIL.",
    8: "AOÛT",
    9: "SEPT.",
    10: "OCT.",
    11: "NOV.",
    12: "DÉC.",
}
_SEASON_FR: Final[dict[str, str]] = {
    "WINTER": "HIVER",
    "SPRING": "PRINTEMPS",
    "SUMMER": "ÉTÉ",
    "FALL": "AUTOMNE",
}

_HOT_ANNOUNCEMENTS_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(
      type: ANIME
      isAdult: false
      format_in: [TV, MOVIE, ONA]
      status_in: [NOT_YET_RELEASED]
      sort: [TRENDING_DESC, POPULARITY_DESC]
    ) {
      title { english romaji native }
      format
      season
      seasonYear
      startDate { year month day }
      description(asHtml: false)
      siteUrl
      studios(isMain: true) { nodes { name } }
      trailer { id site }
      coverImage { extraLarge large }
      bannerImage
      characters(sort: [ROLE, FAVOURITES_DESC], perPage: 4) {
        edges {
          node { image { large } }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class Actu30Candidate:
    """One verified trending anime announcement for '1 Actu en 30s'."""

    title: str
    format_label: str
    date_label: str
    is_official: bool
    studio: str | None
    has_trailer: bool
    description: str
    source_url: str | None
    cover_url: str
    banner_url: str | None = None
    character_urls: tuple[str, ...] = ()
    season_year: int | None = None
    trailer_id: str | None = None
    trailer_site: str | None = None
    native_title: str | None = None


@dataclass(frozen=True, slots=True)
class BeatSegment:
    """One visual shot inside the 4-beat Actu 30s timeline."""

    beat: int  # 1 (0-3s), 2 (3-20s), 3 (20-26s), 4 (26-30s)
    start_s: float
    duration_s: float
    asset_path: Path
    overlay_path: Path
    zoom_in: bool
    second_overlay_path: Path | None = None
    second_overlay_at_s: float = 0.0
    loop_clip: bool = True


@dataclass(frozen=True, slots=True)
class Actu30VideoResult:
    """Rendered 4-beat '1 Actu en 30s' MP4 and metadata."""

    mp4_path: Path
    title: str
    script_text: str
    duration_s: float
    voice_fallback_used: bool
    used_local_clips: bool
    body_shot_count: int
    music_name: str | None = None
    used_trailer_clips: bool = False
    music_bpm: float | None = None
    music_start_s: float = 0.0


def _clean_short(raw: str | None, max_len: int = 360) -> str:
    if not raw:
        return ""
    cleaned = " ".join(_TAG_RE.sub(" ", html.unescape(raw)).split())
    if len(cleaned) > max_len:
        cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(".,;: ")
        return f"{cut}…"
    return cleaned


def _format_release_label(sd: dict[str, object], season: str | None, season_year: int | None) -> tuple[str, bool]:
    y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
    year_val = y if isinstance(y, int) else season_year
    if isinstance(y, int) and isinstance(m, int) and isinstance(d, int):
        try:
            dt = date(y, m, d)
            return f"{dt.day:02d} {_FR_MONTH_SHORT.get(dt.month, '')} {dt.year}", True
        except ValueError:
            pass
    if isinstance(season, str) and season.upper() in _SEASON_FR and year_val:
        return f"{_SEASON_FR[season.upper()]} {year_val}", False
    if isinstance(m, int) and m in _FR_MONTH_SHORT and year_val:
        return f"{_FR_MONTH_SHORT[m]} {year_val}", False
    if year_val:
        return str(year_val), False
    return "DATE À VENIR", False


def compute_beat_durations(total_duration_s: float) -> tuple[float, float, float, float]:
    """Compute `(beat1, beat2, beat3, beat4)` summing exactly to `total_duration_s`.

    At `30.0s`, returns literally `(3.0, 17.0, 6.0, 4.0)` → `0–3 / 3–20 / 20–26 / 26–30s`.
    """
    d = max(4.0, float(total_duration_s))
    if d >= 24.0:
        b1, b3, b4 = 3.0, 6.0, 4.0
        b2 = d - b1 - b3 - b4
        return (b1, b2, b3, b4)
    b1 = round(d * (3.0 / 30.0), 3)
    b2 = round(d * (17.0 / 30.0), 3)
    b3 = round(d * (6.0 / 30.0), 3)
    b4 = max(0.5, round(d - b1 - b2 - b3, 3))
    return (b1, b2, b3, b4)


_SEARCH_ANNOUNCEMENTS_QUERY: Final[str] = """
query ($search: String, $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(
      type: ANIME
      isAdult: false
      search: $search
      format_in: [TV, MOVIE, ONA]
      sort: [STATUS_DESC, START_DATE_DESC, POPULARITY_DESC]
    ) {
      title { english romaji native }
      status
      format
      season
      seasonYear
      startDate { year month day }
      description(asHtml: false)
      siteUrl
      studios(isMain: true) { nodes { name } }
      trailer { id site }
      coverImage { extraLarge large }
      bannerImage
      characters(sort: [ROLE, FAVOURITES_DESC], perPage: 4) {
        edges {
          node { image { large } }
        }
      }
    }
  }
}
"""


def _parse_entry_to_candidate(entry: dict[str, Any]) -> Actu30Candidate | None:
    titles = entry.get("title") or {}
    if not isinstance(titles, dict):
        return None
    title = str(titles.get("english") or titles.get("romaji") or "").strip()
    if not title:
        return None
    cover = entry.get("coverImage") or {}
    if not isinstance(cover, dict):
        return None
    cover_url = str(cover.get("extraLarge") or cover.get("large") or "").strip()
    if not cover_url.startswith("https://"):
        return None

    sd = entry.get("startDate") or {}
    season = entry.get("season")
    sy = entry.get("seasonYear")
    season_year = sy if isinstance(sy, int) else None
    date_label, is_official = _format_release_label(
        sd if isinstance(sd, dict) else {},
        str(season) if isinstance(season, str) else None,
        season_year,
    )
    fmt_raw = str(entry.get("format") or "TV").upper()
    fmt_label = "FILM" if fmt_raw == "MOVIE" else ("ANIME" if fmt_raw in {"TV", "ONA"} else fmt_raw)
    studios_obj = entry.get("studios")
    studio_nodes = studios_obj.get("nodes") if isinstance(studios_obj, dict) else []
    studio = (
        str(studio_nodes[0]["name"]).strip()
        if isinstance(studio_nodes, list) and studio_nodes and isinstance(studio_nodes[0], dict) and studio_nodes[0].get("name")
        else None
    )
    trailer = entry.get("trailer")
    trailer_id = (
        str(trailer.get("id")).strip()
        if isinstance(trailer, dict) and trailer.get("id")
        else None
    )
    trailer_site = (
        str(trailer.get("site")).strip().lower()
        if isinstance(trailer, dict) and trailer.get("site")
        else None
    )
    banner_raw = entry.get("bannerImage")
    banner_url = str(banner_raw).strip() if isinstance(banner_raw, str) and banner_raw.startswith("https://") else None

    char_urls: list[str] = []
    chars_obj = entry.get("characters")
    edges = chars_obj.get("edges") if isinstance(chars_obj, dict) else []
    if isinstance(edges, list):
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            img = node.get("image") if isinstance(node, dict) else None
            u = img.get("large") if isinstance(img, dict) else None
            if isinstance(u, str) and u.startswith("https://") and "/default." not in u.lower():
                char_urls.append(u)

    return Actu30Candidate(
        title=title,
        format_label=fmt_label,
        date_label=date_label,
        is_official=is_official,
        studio=studio,
        has_trailer=bool(trailer_id),
        description=_clean_short(entry.get("description"), max_len=1100),
        source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
        cover_url=cover_url,
        banner_url=banner_url,
        character_urls=tuple(char_urls[:4]),
        season_year=season_year,
        trailer_id=trailer_id,
        trailer_site=trailer_site,
        native_title=str(titles.get("native")).strip() if titles.get("native") else None,
    )


async def _run_search_query(search_term: str, per_page: int, http_client: httpx.AsyncClient | None) -> list[dict[str, Any]]:
    body = {"query": _SEARCH_ANNOUNCEMENTS_QUERY, "variables": {"search": search_term, "perPage": per_page}}
    if http_client is not None:
        resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
    else:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
    resp.raise_for_status()
    nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    return [n for n in nodes if isinstance(n, dict)]


_CURATED_FAN_ANNOUNCEMENTS: Final[tuple[tuple[tuple[str, ...], Actu30Candidate], ...]] = (
    (
        ("dragon ball kakumei", "kakumei", "kukumei", "sang azur", "poisson labo"),
        Actu30Candidate(
            title="Dragon Ball Kakumei: Sang Azur",
            format_label="FAN-ANIME",
            date_label="2027",
            is_official=False,
            studio="Poisson Labo",
            has_trailer=True,
            description=(
                "Projet fan-anime indépendant réalisé par l'équipe française Poisson Labo "
                "(non officiel Toei Animation), adaptant le fan-manga Dragon Ball Kakumei "
                "après le Tournoi du Pouvoir et les conséquences du vœu de C-17 sur les univers."
            ),
            source_url="https://www.youtube.com/watch?v=sjFHWdlbO-s",
            cover_url="https://i.ytimg.com/vi/sjFHWdlbO-s/maxresdefault.jpg",
            season_year=2027,
            trailer_id="sjFHWdlbO-s",
            trailer_site="youtube",
        ),
    ),
)


def _match_curated_announcements(query_text: str) -> list[Actu30Candidate]:
    ql = " ".join(query_text.lower().split())
    return [cand for aliases, cand in _CURATED_FAN_ANNOUNCEMENTS if any(a in ql for a in aliases)]


async def search_announcements(
    query_text: str,
    *,
    limit: int = 8,
    generator: GeminiCarouselGenerator | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[Actu30Candidate]:
    """Search AniList for an anime announcement (French, English, or Romaji title)."""
    cleaned = " ".join(query_text.strip().split())
    if not cleaned:
        return []
    try:
        nodes = await _run_search_query(cleaned, 15, http_client)
        # If French title yields no AniList match, ask Gemini for the English/Romaji title once
        if not nodes and generator is not None:
            url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
            prompt = (
                "Donne UNIQUEMENT le titre anglais ou romaji officiel sur AniList pour cet anime "
                f"(aucun texte autour, aucune explication) : {cleaned}"
            )
            try:
                data = await generator._post_json(
                    url,
                    {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.1}},
                    timeout=12.0,
                )
                alt = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip().strip("\"'")
                if alt and alt.lower() != cleaned.lower():
                    nodes = await _run_search_query(alt, 15, http_client)
            except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError):
                pass
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("AniList announcement search failed for %r: %s", cleaned, exc)
        return []

    # Prioritize upcoming announcements (NOT_YET_RELEASED) over older seasons
    status_order = {"NOT_YET_RELEASED": 0, "RELEASING": 1, "FINISHED": 2}
    nodes.sort(key=lambda e: status_order.get(str(e.get("status") or ""), 3))

    items: list[Actu30Candidate] = _match_curated_announcements(cleaned)
    seen_titles: set[str] = {c.title.lower() for c in items}
    for entry in nodes:
        cand = _parse_entry_to_candidate(entry)
        if cand is None or cand.title.lower() in seen_titles:
            continue
        seen_titles.add(cand.title.lower())
        items.append(cand)
        if len(items) >= limit:
            break
    return items


_RECENT_OPENERS_PATH: Final[Path] = Path("data/actu30_openers.json")
_MAX_RECENT_OPENERS: Final[int] = 8
_SENTENCE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[.!?…])\s+")


def _extract_opener(script: str) -> str:
    parts = _SENTENCE_SPLIT_RE.split(script.strip(), maxsplit=1)
    return parts[0].strip()[:140] if parts else script.strip()[:140]


def _load_recent_openers(path: Path = _RECENT_OPENERS_PATH) -> list[str]:
    try:
        if not path.is_file():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()][-_MAX_RECENT_OPENERS:]
    except (OSError, ValueError):
        pass
    return []


def _record_recent_opener(opener: str, path: Path = _RECENT_OPENERS_PATH) -> None:
    cleaned = opener.strip()[:140]
    if not cleaned:
        return
    history = [o for o in _load_recent_openers(path) if o.lower() != cleaned.lower()]
    history.append(cleaned)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(history[-_MAX_RECENT_OPENERS:], ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


async def fetch_hot_announcements(
    *,
    limit: int = 40,
    http_client: httpx.AsyncClient | None = None,
) -> list[Actu30Candidate]:
    """Fetch top deduplicated trending upcoming anime announcements from AniList."""
    body = {"query": _HOT_ANNOUNCEMENTS_QUERY, "variables": {"perPage": max(50, limit + 10)}}
    try:
        if http_client is not None:
            resp = await http_client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.post(ANILIST_GRAPHQL_URL, json=body, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("AniList hot announcements fetch failed: %s", exc)
        return []

    items: list[Actu30Candidate] = [cand for _, cand in _CURATED_FAN_ANNOUNCEMENTS][:limit]
    seen: set[str] = {_franchise_key(c.title) or c.title.lower() for c in items}
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        cand = _parse_entry_to_candidate(entry)
        if cand is None:
            continue
        fkey = _franchise_key(cand.title) or cand.title.lower()
        if fkey in seen:
            continue
        seen.add(fkey)
        items.append(cand)
        if len(items) >= limit:
            break
    return items


_EN_SPOKEN_SUBS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"\bthe one piece\b", re.IGNORECASE), "One Piece"),
    (re.compile(r"\bthe movie\b", re.IGNORECASE), ""),
    (re.compile(r"\bmovie\b", re.IGNORECASE), "film"),
    (re.compile(r"\bun\s+remake\b", re.IGNORECASE), "une nouvelle version"),
    (re.compile(r"\bremake\b", re.IGNORECASE), "nouvelle version"),
    (re.compile(r"\bun\s+trailer\b", re.IGNORECASE), "une bande-annonce"),
    (re.compile(r"\btrailer\b", re.IGNORECASE), "bande-annonce"),
    (re.compile(r"\bteaser\b", re.IGNORECASE), "aperçu"),
    (re.compile(r"\bsequel\b", re.IGNORECASE), "suite"),
    (re.compile(r"\bhype\b", re.IGNORECASE), "enthousiasme"),
    (re.compile(r"\bcour\s+([2-9])\b", re.IGNORECASE), r"partie \1"),
    (re.compile(r"\bpart\s+([2-9])\b", re.IGNORECASE), r"partie \1"),
    (re.compile(r"\bseason\s+(\d+)\b", re.IGNORECASE), r"saison \1"),
    # Fix TTS pronouncing final -z on "marquez" + kill robotic imperative cliché
    (re.compile(r"\bgros\s+scoop\b", re.IGNORECASE), "grande nouvelle"),
    (re.compile(r"\bun\s+scoop\b", re.IGNORECASE), "une grande nouvelle"),
    (re.compile(r"\bscoop\b", re.IGNORECASE), "nouvelle"),
    (re.compile(r"\bmarquez\s+bien\b", re.IGNORECASE), "retenez bien"),
    (re.compile(r"\bmarquez\b", re.IGNORECASE), "retenez"),
)


_KNOWN_FR_SEQUEL_LABELS: Final[tuple[tuple[tuple[str, ...], str], ...]] = (
    (("jujutsu kaisen", "shimetsu kaiyuu", "kouhen"), "la partie 2 de la saison 3"),
    (("jujutsu kaisen", "culling game", "part 2"), "la partie 2 de la saison 3"),
    (("jujutsu kaisen", "shimetsu kaiyuu", "zenpen"), "la partie 1 de la saison 3"),
    (("jujutsu kaisen", "culling game", "part 1"), "la partie 1 de la saison 3"),
)


def _human_sequel_label(title: str) -> str | None:
    """Translate cryptic JP arc subtitles / cour tags into clear French (`la partie 2 de la saison 3`)."""
    tl = title.lower()
    for required_tokens, label in _KNOWN_FR_SEQUEL_LABELS:
        if all(tok in tl for tok in required_tokens):
            return label

    sm = re.search(r"\bseason\s*(\d+)\b|\b(\d+)(?:st|nd|rd|th)\s+season\b", tl)
    season_num = (sm.group(1) or sm.group(2)) if sm else None
    pm = re.search(r"\b(?:cour|part)\s*([1-9])\b|\b([1-9])(?:st|nd|rd|th)\s+(?:cour|part)\b", tl)
    part_num = (pm.group(1) or pm.group(2)) if pm else None
    if part_num is None:
        if re.search(r"\b(?:kouhen|kōhen)\b|後編", tl):
            part_num = "2"
        elif re.search(r"\bzenpen\b|前編", tl):
            part_num = "1"
    if season_num and part_num:
        return f"la partie {part_num} de la saison {season_num}"
    if part_num:
        return f"la partie {part_num}"
    return None


def _spoken_anime_title(title: str) -> str:
    """Return a natural spoken French title without English noise words or cryptic JP arc names."""
    cleaned = re.sub(
        r"\b(?:cour|part)\s*[1-9]\b|\b[1-9](?:st|nd|rd|th)\s+(?:cour|part)\b",
        "",
        title,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\b(?:the\s+)?movie\b|\bfilm\s*:", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r":\s*(?:no defeat|sang azur|[a-z]+-hen|shimetsu\s+kaiyuu[^:]*|culling\s+game[^:]*)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[-–:]\s*(?:kouhen|kōhen|zenpen|chuhen)\b|後編|前編", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:season\s*\d+|\d+(?:st|nd|rd|th)\s+season)\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^the\s+(?=one piece\b)", "", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split()).strip(" :-–") or title


_FEM_FIRST_PERSON_SUBS: Final[tuple[tuple[re.Pattern[str], str], ...]] = tuple(
    (
        re.compile(rf"\b(je\s+(?:suis|étais|serai|reste)(?:\s+(?:trop|vraiment|tellement|super|hyper|si|bien|déjà|encore|franchement))?\s+){masc}\b", re.IGNORECASE),
        rf"\1{fem}",
    )
    for masc, fem in (
        ("impatient", "impatiente"),
        ("prêt", "prête"),
        ("convaincu", "convaincue"),
        ("ravi", "ravie"),
        ("excité", "excitée"),
        ("persuadé", "persuadée"),
        ("scotché", "scotchée"),
        ("bluffé", "bluffée"),
        ("choqué", "choquée"),
        ("refait", "refaite"),
        ("certain", "certaine"),
        ("sûr", "sûre"),
        ("curieux", "curieuse"),
    )
)


_STANDALONE_CROSSOVER_X_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-zÀ-ÿ0-9]+)\s+[x×]\s+([A-Za-zÀ-ÿ0-9]+)\b",
    re.IGNORECASE,
)


def _pronounce_crossover_x(text: str) -> str:
    """Pronounce crossover `x`/`×` explicitly as French letter `ixe` (`/iks/`), except Hunter x Hunter."""
    def _repl(m: re.Match[str]) -> str:
        left, right = m.group(1), m.group(2)
        if left.lower() == "hunter" and right.lower() == "hunter":
            return f"{left} {right}"
        return f"{left} ixe {right}"

    return _STANDALONE_CROSSOVER_X_RE.sub(_repl, text)


def _scrub_english_for_french_tts(text: str) -> str:
    out = text
    for pat, repl in _EN_SPOKEN_SUBS:
        out = pat.sub(repl, out)
    out = _pronounce_crossover_x(out)
    for pat, repl in _FEM_FIRST_PERSON_SUBS:
        out = pat.sub(repl, out)
    return " ".join(out.split())


async def write_actu30_script(
    item: Actu30Candidate,
    generator: GeminiCarouselGenerator | None,
    *,
    openers_path: Path = _RECENT_OPENERS_PATH,
) -> str:
    """Write a unique, lively, natural ~28s French script (~62-74 words, NO repeats, NO English filler)."""
    from bot.services.elevenlabs_client import normalize_french_tts_punctuation, strip_audio_tags

    spoken_date = normalize_french_tts_punctuation(item.date_label).rstrip(".")
    status_txt = "officiellement confirmé" if item.is_official else "annoncé"
    sequel_label = _human_sequel_label(item.title)
    spoken_title = _spoken_anime_title(item.title)
    is_fan_anime = item.format_label.upper() == "FAN-ANIME"
    is_film = item.format_label.upper() == "FILM"
    is_sequel = bool(sequel_label or re.search(r"\b(?:season|saison|2nd|3rd|4th)\b", item.title, re.IGNORECASE))
    recent_openers = _load_recent_openers(openers_path)

    if is_film:
        part_note = (
            "FORMAT : c'est un FILM d'animation pour le cinéma ! "
            "Adapte une accroche courte et naturelle spécial cinéma.\n"
        )
        lead_options = (
            f"Enfin ! On l'attendait tellement : un nouveau film {spoken_title} sort le {spoken_date} ! ",
            f"C'est officiel ! {spoken_title} débarque au cinéma le {spoken_date} ! ",
            f"Incroyable ! Un nouveau film {spoken_title} est prévu pour le {spoken_date} ! ",
            f"Ça y est ! {spoken_title} arrive au cinéma le {spoken_date} ! ",
        )
    elif is_fan_anime:
        part_note = (
            "PRÉCISION CRITIQUE : c'est un PROJET FAN-ANIME INDÉPENDANT (PAS un anime officiel Toei Animation !). "
            "Précise-le simplement comme un humain (« un projet créé par des fans, et franchement le niveau est dingue »).\n"
        )
        lead_options = (
            f"Incroyable ! {spoken_title} arrive en fan-anime dès {spoken_date} ! ",
            f"Enfin ! On l'attendait tellement : {spoken_title} arrive en fan-anime dès {spoken_date} ! ",
            f"Ça y est ! Un fan-anime autour de {spoken_title} sort dès {spoken_date} ! ",
            f"Bonne nouvelle ! Un projet fan-anime {spoken_title} arrive dès {spoken_date} ! ",
        )
    elif sequel_label:
        part_note = (
            f"PRÉCISION CRITIQUE : présente cette annonce OBLIGATOIREMENT comme « {sequel_label} de {spoken_title} » "
            "(c'est LA SUITE — ne dis jamais le sous-titre d'arc japonais comme Shimetsu Kaiyuu, Kouhen, Zenpen ou Shikaku-hen "
            "car le public français ne le reconnaît pas !).\n"
        )
        lead_options = (
            f"C'est officiel ! {sequel_label.capitalize()} de {spoken_title} arrive dès {spoken_date} ! ",
            f"Enfin ! On l'attendait tellement : {sequel_label} de {spoken_title} sort dès {spoken_date} ! ",
            f"Bonne nouvelle ! {sequel_label.capitalize()} de {spoken_title} est confirmée pour {spoken_date} ! ",
            f"Ça y est ! On a du concret pour {sequel_label} de {spoken_title} : {spoken_date} ! ",
        )
    elif is_sequel:
        part_note = ""
        lead_options = (
            f"Enfin ! On l'attendait tellement : voici la suite de {spoken_title}, prévue pour le {spoken_date} ! ",
            f"C'est officiel ! La suite de {spoken_title} arrive le {spoken_date} ! ",
            f"Incroyable ! {spoken_title} revient dès le {spoken_date} ! ",
            f"Bonne nouvelle ! {spoken_title} est bien de retour le {spoken_date} ! ",
        )
    else:
        part_note = ""
        lead_options = (
            f"Enfin ! On l'attendait tellement : {spoken_title} arrive en anime le {spoken_date} ! ",
            f"C'est officiel ! {spoken_title} débarque en anime le {spoken_date} ! ",
            f"Incroyable ! {spoken_title} arrive enfin en anime dès le {spoken_date} ! ",
            f"Ça y est ! {spoken_title} est confirmé en anime pour le {spoken_date} ! ",
        )

    lead_fallback = next(
        (opt for opt in lead_options if all(opt[:18].lower() not in r.lower() for r in recent_openers)),
        lead_options[len(recent_openers) % len(lead_options)],
    )
    outro_line = (
        "Alors, cette annonce, elle vous donne envie ? "
        "Dites-le en commentaire, et abonnez-vous pour ne pas rater la suite !"
    )
    fallback = (
        f"{lead_fallback}"
        "On va enfin pouvoir retrouver cet univers avec des enjeux encore plus forts et des personnages marquants. "
        "Entre le contexte de l'histoire, les nouvelles pistes annoncées et ce que les fans espèrent découvrir à l'écran, "
        "ce projet a clairement de quoi faire parler longtemps. "
        "Perso, vu l'ambiance et les premières informations déjà partagées, je suis vraiment impatiente de voir le résultat dès la sortie. "
        f"{outro_line}"
    )
    if generator is None:
        _record_recent_opener(_extract_opener(fallback), openers_path)
        return fallback

    avoid_block = ""
    if recent_openers:
        bullets = "\n".join(f"- « {o} »" for o in recent_openers[-6:])
        avoid_block = (
            "OUVERTURES DÉJÀ UTILISÉES (INTERDIT ABSOLU de réutiliser la même première phrase "
            "ou une tournure proche — change vraiment de formulation à chaque vidéo) :\n"
            f"{bullets}\n\n"
        )

    prompt = (
        "Tu es une vraie passionnée d'anime française qui parle à la caméra sur TikTok comme à des amis — "
        "simple, fluide, posée, naturelle. ZÉRO ton de pub, ZÉRO ton de journaliste TV, ZÉRO monologue IA.\n"
        "ACCORD FÉMININ OBLIGATOIRE : la voix off est UNE FEMME ! Accorde TOUS les adjectifs et participes "
        "au féminin quand elle parle d'elle-même (ex : « je suis impatiente », « ravie », « convaincue », "
        "« prête », « scotchée », « bluffée », JAMAIS « impatient », « ravi », « prêt », « convaincu »).\n"
        "Écris un script VOIX OFF d'environ 35 À 42 SECONDES (30 SECONDES MINIMUM ABSOLU — "
        "OBLIGATOIREMENT entre 85 et 105 mots, avec des phrases fluides, riches et naturelles comme à l'oral).\n"
        f"Annonce (nom oral à utiliser) : {spoken_title}\n"
        f"Titre complet (ne lis PAS les sous-titres/mots anglais ou japonais de fin inutiles) : {item.title}\n"
        f"{part_note}"
        f"Date ({'OFFICIELLE' if item.is_official else 'ANNONCÉE / fenêtre / encore non fixée'}) : {spoken_date}\n"
        f"Contexte réel (interdit d'inventer) : {item.description[:1100]}\n\n"
        f"{avoid_block}"
        "STYLE D'OUVERTURE ATTENDU (choisis-en UNE différente de la liste ci-dessus, courte et punchy en 100 % français) :\n"
        "- « Enfin ! On l'attendait tellement… »\n"
        "- « Incroyable ! … »\n"
        "- « C'est officiel ! … »\n"
        "- « Ça y est ! … »\n"
        "- « Bonne nouvelle ! … »\n"
        "- « C'est enfin tombé ! … »\n\n"
        "PHRASES / MOTS STRICTEMENT INTERDITS (ne les écris JAMAIS) :\n"
        "- Tout mot anglais comme « scoop / gros scoop », « movie », « remake », « trailer », « teaser », « season », « cour », « part », « hype », « sequel », « news », « breaking », ou « The » devant un titre connu\n"
        "- « marquez bien le / notez bien dans votre calendrier / agenda »\n"
        "- « promet de faire vibrer / s'annonce tout simplement immanquable / intensité folle / épopée mythique »\n"
        "- « plonger de nouveau dans l'action / personne n'était prêt / véritable événement »\n"
        "- « si vous avez aimé les premières saisons » / « retourner la communauté »\n\n"
        "EXEMPLE DU TON HUMAIN RECHERCHÉ (adapte totalement à l'anime, ne copie pas le sujet) :\n"
        "« Enfin ! On l'attendait tellement, voici la suite de Chainsaw Man. Sortie prévue en été 2027, et Denji "
        "ne va clairement pas avoir le temps de souffler. Entre les nouveaux adversaires qui débarquent et "
        "les enjeux qui montent d'un cran, cet arc change vraiment la donne. Perso, j'ai trop hâte de voir "
        "comment ça va rendre à l'écran. Alors, cette annonce, elle vous donne envie ? Dites-le en commentaire, "
        "et abonnez-vous pour ne pas rater la suite ! »\n\n"
        "Utilise uniquement du vrai français naturel : « film », « nouvelle version », « bande-annonce », « aperçu », « saison », « partie », « suite », « nouvelle ».\n"
        "IMPORTANT : N'UTILISE AUCUNE BALISE entre crochets (jamais `[excited]`, `[pause]`, `[warm]`, etc.).\n\n"
        "STRUCTURE SIMPLE ET NATURELLE :\n"
        "1. Début : dis simplement l'info avec la date et une tournure orale différente à chaque vidéo.\n"
        "2. Milieu (plus riche et détaillé !) : explique vraiment ce qu'est ce film ou cette nouvelle série pour les spectateurs "
        "(intrigue, personnages principaux, arc concerné, enjeu émotionnel ou ce qui change par rapport à l'œuvre de base, "
        "et où on en est concrètement si la date n'est pas encore fixée) + un avis humain court (« perso, je suis vraiment impatiente de voir… »). "
        "INTERDIT de citer le nom du studio ou le format TV/ONA (déjà affichés en haut).\n"
        f"3. Fin : Termine OBLIGATOIREMENT par cette phrase EXACTE mot pour mot : « {outro_line} »\n"
        "RÈGLES : texte brut parlé uniquement. Aucun emoji, aucun hashtag, aucun Markdown (*, _, #), aucune balise [...], aucun minutage. "
        "Écris TOUTES les dates en chiffres avec le mois complet (ex : « 4 février 2027 », JAMAIS « deux mille vingt-sept » ni « FÉVR. »). "
        "Accents et apostrophes français impeccables obligatoires (c'est, l'anime, d'un, qu'il, jusqu'à, é, è, ê, à, ç)."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    best_cleaned = ""
    best_spoken_count = 0
    for attempt in range(3):
        ask = (
            prompt
            if attempt == 0
            else (
                f"{prompt}\n\nATTENTION : ton brouillon précédent était trop court "
                f"({best_spoken_count} mots — ça fait moins de 30 secondes !). "
                "Développe davantage les vrais détails clés sur le film/l'anime (histoire, personnages, enjeux, "
                "ce que les fans peuvent attendre) pour atteindre STRICTEMENT 85 à 105 mots naturels et simples "
                "(sans clichés IA, sans studio, sans mot anglais)."
            )
        )
        try:
            data = await generator._post_json(
                url,
                {"contents": [{"parts": [{"text": ask}]}], "generationConfig": {"temperature": 0.78}},
                timeout=25.0,
            )
            raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
            cleaned = strip_audio_tags(re.sub(r"[*_#]", "", raw))
            spoken_n = len(cleaned.split())
            if spoken_n > best_spoken_count:
                best_cleaned = cleaned
                best_spoken_count = spoken_n
            if spoken_n >= 76:
                break
        except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
            logger.warning("Actu 30s script fallback for %s: %s", item.title, exc)
            break

    if best_spoken_count >= 35:
        if "no defeat" in item.title.lower():
            best_cleaned = " ".join(re.sub(r":?\s*\bno defeat\b", "", best_cleaned, flags=re.IGNORECASE).split())
        if "sang azur" in item.title.lower():
            best_cleaned = " ".join(re.sub(r":?\s*\bsang azur\b", "", best_cleaned, flags=re.IGNORECASE).split())
        best_cleaned = _scrub_english_for_french_tts(best_cleaned)
        if "donne envie" not in best_cleaned.lower():
            best_cleaned = re.sub(
                r"Alors,?\s*cette annonce.*$",
                outro_line,
                best_cleaned,
                flags=re.IGNORECASE,
            )
            if "donne envie" not in best_cleaned.lower():
                best_cleaned = f"{best_cleaned.rstrip('.!?')} ! {outro_line}"
        _record_recent_opener(_extract_opener(best_cleaned), openers_path)
        return best_cleaned[:820]
    _record_recent_opener(_extract_opener(fallback), openers_path)
    return fallback


async def download_actu30_assets(
    item: Actu30Candidate,
    *,
    clips_dir: str | Path = _DEFAULT_CLIPS_DIR,
) -> tuple[list[bytes], list[Path], list[Path]]:
    """Fetch HD official visuals (key visual + banner + characters) and local muted clips.

    Returns `(hd_images, anime_clips, background_clips)`.
    """
    anime_clips = find_local_clips(item.title, clips_dir)
    bg_dir = Path(clips_dir) / "backgrounds"
    bg_clips = (
        sorted(p for p in bg_dir.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTS)
        if bg_dir.is_dir()
        else []
    )

    urls: list[str] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as client:
        # Prefer crisp Kitsu poster for TV/ONA; keep official key visual for MOVIE / FAN-ANIME
        if item.format_label not in {"FILM", "FAN-ANIME"}:
            kitsu = await fetch_kitsu_poster_url(item.title, year=item.season_year, http_client=client)
            if kitsu:
                urls.append(kitsu)
        if item.cover_url not in urls:
            urls.append(item.cover_url)
        if item.banner_url and item.banner_url not in urls:
            urls.append(item.banner_url)
        for cu in item.character_urls:
            if cu not in urls:
                urls.append(cu)

        raw_imgs: list[bytes] = []
        # Deduplicate cover so Kitsu & AniList cover aren't both shown back-to-back unless few assets
        max_fetch = 6
        for u in urls[:max_fetch]:
            try:
                r = await client.get(u, timeout=15.0)
                if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                    raw_imgs.append(r.content)
            except httpx.HTTPError:
                continue

    if not raw_imgs:
        raise VideoBuildError(f"Aucun visuel officiel HD récupéré pour {item.title}.")

    # Keep cover + distinct secondary visuals (drop AniList duplicate if Kitsu succeeded and >= 3 imgs)
    if len(raw_imgs) >= 3 and item.format_label != "FILM" and urls and urls[0] != item.cover_url:
        raw_imgs.pop(1)

    hd_imgs: list[bytes] = []
    for raw in raw_imgs[:5]:
        hd, _ = await enhance_image_bytes(raw, mode="anime", min_width=1080)
        hd_imgs.append(hd)
    return hd_imgs, anime_clips, bg_clips


def _top_scrim(canvas: Image.Image, height: int = 620, max_alpha: int = 210) -> Image.Image:
    scrim = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(scrim)
    for y in range(height):
        t = 1.0 - (y / height)
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(*_BG_OBSIDIAN, int(max_alpha * (t**1.35))))
    return Image.alpha_composite(canvas, scrim)


def _draw_top_bar(
    draw: ImageDraw.ImageDraw,
    pill_text: str,
    pill_color: tuple[int, int, int],
    *,
    right_text: str,
    fonts_dir: Path | None,
) -> None:
    badge_font = _load_font(22, "display", fonts_dir)
    wm_font = _load_font(24, "semibold", fonts_dir)
    bbox = draw.textbbox((0, 0), pill_text, font=badge_font)
    pw = int(bbox[2] - bbox[0]) + 40
    draw.rounded_rectangle(
        [_SAFE_LEFT, _SAFE_TOP, _SAFE_LEFT + pw, _SAFE_TOP + 48],
        radius=12,
        fill=(*pill_color, 250),
    )
    text_col = (10, 12, 18, 255) if pill_color in {_EMERALD, _AMBER} else (255, 255, 255, 255)
    draw.text((_SAFE_LEFT + pw // 2, _SAFE_TOP + 24), pill_text, font=badge_font, fill=text_col, anchor="mm")

    rw = _measure_tracked_width(draw, right_text, wm_font, tracking=1)
    _draw_tracked_text(
        draw,
        (SLIDE_WIDTH - _SAFE_RIGHT - rw, _SAFE_TOP + 10),
        right_text,
        wm_font,
        (255, 255, 255, 232),
        tracking=1,
        shadow=True,
    )


def _save_rgba_png(canvas: Image.Image) -> bytes:
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_beat_overlays(
    item: Actu30Candidate,
    *,
    fonts_dir: str | Path | None = "assets/fonts",
    handle: str = "@actumangaanime",
) -> tuple[bytes, bytes, bytes, bytes]:
    """Render 4 crisp transparent RGBA PNG overlays (1080×1920) for the 4-beat timeline.

    Subtitles sit at `y ≈ 1240–1360`, so Beats 1–3 keep graphics in the upper safe zone
    and Beat 4 centers `TON AVIS ?` neatly above the karaoke question.
    """
    fdir = Path(fonts_dir) if fonts_dir is not None else None

    # --- Beat 1 (0–3s): Hook announcement — big title over key visual ---
    ov1 = _top_scrim(Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0)), height=720, max_alpha=225)
    d1 = ImageDraw.Draw(ov1)
    _draw_top_bar(d1, "ANNONCE CHOC", _VIVID_RED, right_text=handle, fonts_dir=fdir)
    title_font = _load_font(82, "impact", fdir)
    lines = _wrap_to_pixel_width(d1, item.title.upper(), title_font, _CONTENT_W)
    if len(lines) > 2:
        title_font = _load_font(64, "impact", fdir)
        lines = _wrap_to_pixel_width(d1, item.title.upper(), title_font, _CONTENT_W)[:3]
    y = _SAFE_TOP + 76
    for ln in lines:
        bbox = d1.textbbox((_SAFE_LEFT, y), ln, font=title_font)
        d1.text((_SAFE_LEFT + 4, y + 4), ln, font=title_font, fill=(0, 0, 0, 230))
        d1.text((_SAFE_LEFT, y), ln, font=title_font, fill=(255, 255, 255, 255))
        y = int(bbox[3]) + 6
    d1.rounded_rectangle([_SAFE_LEFT, y + 8, _SAFE_LEFT + 130, y + 16], radius=4, fill=(*_VIVID_RED, 255))
    meta_font = _load_font(25, "semibold", fdir)
    _draw_tracked_text(
        d1,
        (_SAFE_LEFT, y + 30),
        f"{item.format_label}  •  {item.date_label}",
        meta_font,
        (255, 255, 255, 235),
        tracking=2,
        shadow=True,
    )

    # --- Beat 2 (3–20s): Verified details strip over 4–5 trailer/visual shots ---
    ov2 = _top_scrim(Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0)), height=520, max_alpha=215)
    d2 = ImageDraw.Draw(ov2)
    status_label = "OFFICIEL" if item.is_official else "ANNONCÉ"
    status_col = _EMERALD if item.is_official else _AMBER
    _draw_top_bar(d2, status_label, status_col, right_text=handle, fonts_dir=fdir)
    detail_parts = [item.date_label]
    if item.studio:
        detail_parts.append(item.studio.upper())
    detail_parts.append(item.format_label)
    detail_font = _load_font(26, "display", fdir)
    d_line = "  •  ".join(detail_parts)
    d2.text((_SAFE_LEFT + 2, _SAFE_TOP + 68), d_line, font=detail_font, fill=(0, 0, 0, 215))
    d2.text((_SAFE_LEFT, _SAFE_TOP + 66), d_line, font=detail_font, fill=(255, 255, 255, 248))

    # --- Beat 3 (20–26s): Why it matters ---
    ov3 = _top_scrim(Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0)), height=540, max_alpha=220)
    d3 = ImageDraw.Draw(ov3)
    _draw_top_bar(d3, "POURQUOI C'EST ÉNORME", _VIVID_RED, right_text=handle, fonts_dir=fdir)
    sub_font = _load_font(40, "impact", fdir)
    s_line = item.title.upper()[:42]
    d3.text((_SAFE_LEFT + 3, _SAFE_TOP + 70), s_line, font=sub_font, fill=(0, 0, 0, 220))
    d3.text((_SAFE_LEFT, _SAFE_TOP + 67), s_line, font=sub_font, fill=(255, 255, 255, 248))

    # --- Beat 4 (26–30s): Bold centered "TON AVIS ?" CTA above karaoke subtitles ---
    ov4 = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (*_BG_OBSIDIAN, 178))
    d4 = ImageDraw.Draw(ov4)
    _draw_top_bar(d4, "DÉBAT", _VIVID_RED, right_text=handle, fonts_dir=fdir)
    cx = SLIDE_WIDTH // 2
    big_font = _load_font(126, "impact", fdir)
    cta_txt = "TON AVIS ?"
    d4.text((cx + 6, 676), cta_txt, font=big_font, fill=(0, 0, 0, 240), anchor="mt")
    d4.text((cx, 670), cta_txt, font=big_font, fill=(255, 255, 255, 255), anchor="mt")
    d4.rounded_rectangle([cx - 110, 828, cx + 110, 840], radius=6, fill=(*_VIVID_RED, 255))

    pill_font = _load_font(28, "display", fdir)
    pill_txt = "DIS-LE EN COMMENTAIRE"
    pbox = d4.textbbox((0, 0), pill_txt, font=pill_font)
    pw = int(pbox[2] - pbox[0]) + 56
    d4.rounded_rectangle([cx - pw // 2, 874, cx + pw // 2, 938], radius=16, fill=(*_VIVID_RED, 252))
    d4.text((cx, 906), pill_txt, font=pill_font, fill=(255, 255, 255, 255), anchor="mm")

    follow_font = _load_font(26, "semibold", fdir)
    ftxt = f"ABONNE-TOI · {handle}"
    fw = _measure_tracked_width(d4, ftxt, follow_font, tracking=2)
    _draw_tracked_text(
        d4,
        (cx - fw // 2, 976),
        ftxt,
        follow_font,
        (255, 255, 255, 232),
        tracking=2,
        shadow=True,
    )

    return (_save_rgba_png(ov1), _save_rgba_png(ov2), _save_rgba_png(ov3), _save_rgba_png(ov4))


def build_4beat_segments(
    *,
    total_duration_s: float,
    image_paths: Sequence[Path],
    overlay_paths: tuple[Path, Path, Path, Path],
    anime_clips: Sequence[Path] = (),
    bg_clips: Sequence[Path] = (),
    full_trailer_path: Path | None = None,
    trailer_duration_s: float | None = None,
    opening_s: float | None = None,
    closing_s: float | None = None,
) -> tuple[list[BeatSegment], int]:
    """Assemble the Actu 30s timeline (`0–3s` cover → continuous trailer → `26–30s` closing).

    `opening_s` and `closing_s` optionally snap transitions onto the detected music drop/beat.
    Falls back to multi-shot visuals when no continuous trailer is available.
    Returns `(segments, body_shot_count)`.
    """
    if not image_paths:
        raise VideoBuildError("Au moins un visuel HD est requis pour construire les 4 séquences.")
    b1, b2, b3, b4 = compute_beat_durations(total_duration_s)
    if opening_s is not None and closing_s is not None and total_duration_s >= 16.0:
        b1 = max(2.0, min(4.8, opening_s))
        b4 = max(2.8, min(5.2, closing_s))
        middle = max(6.0, total_duration_s - b1 - b4)
        b3 = min(6.0, max(2.5, round(middle * (6.0 / 23.0), 3)))
        b2 = max(3.0, middle - b3)
    ov1, ov2, ov3, ov4 = overlay_paths

    key_visual = image_paths[0]
    why_visual = image_paths[1] if len(image_paths) >= 2 else key_visual

    # Preferred mode: Opening cover -> continuous non-repeating muted trailer -> closing "TON AVIS ?"
    if full_trailer_path is not None:
        body_d = b2 + b3
        usable_trailer_d = (
            max(0.0, trailer_duration_s - 0.6)
            if (trailer_duration_s is not None and trailer_duration_s > 0.0)
            else None
        )
        # Cap the single pre-outro still strictly at 3.0s max; dedicate all remaining body time to trailer footage.
        if usable_trailer_d is not None and usable_trailer_d + 0.25 < body_d and body_d >= 4.0:
            max_fill = min(3.0, max(0.0, body_d - 3.0))
            rem_d = min(max_fill, max(0.8, body_d - usable_trailer_d))
            tr_d = max(3.0, body_d - rem_d)
            need_loop = tr_d > usable_trailer_d + 0.05
            single_fill = image_paths[1] if len(image_paths) > 1 else why_visual
            segs: list[BeatSegment] = [
                BeatSegment(beat=1, start_s=0.0, duration_s=b1, asset_path=key_visual, overlay_path=ov1, zoom_in=True),
                BeatSegment(
                    beat=2,
                    start_s=b1,
                    duration_s=tr_d,
                    asset_path=full_trailer_path,
                    overlay_path=ov2,
                    zoom_in=False,
                    loop_clip=need_loop,
                ),
                BeatSegment(
                    beat=3,
                    start_s=b1 + tr_d,
                    duration_s=rem_d,
                    asset_path=single_fill,
                    overlay_path=ov3,
                    zoom_in=True,
                ),
                BeatSegment(
                    beat=4,
                    start_s=b1 + tr_d + rem_d,
                    duration_s=b4,
                    asset_path=key_visual,
                    overlay_path=ov4,
                    zoom_in=True,
                ),
            ]
            return segs, 2

        return (
            [
                BeatSegment(beat=1, start_s=0.0, duration_s=b1, asset_path=key_visual, overlay_path=ov1, zoom_in=True),
                BeatSegment(
                    beat=2,
                    start_s=b1,
                    duration_s=body_d,
                    asset_path=full_trailer_path,
                    overlay_path=ov2,
                    zoom_in=False,
                    second_overlay_path=ov3,
                    second_overlay_at_s=b2,
                    loop_clip=(usable_trailer_d is None or body_d > usable_trailer_d + 0.05),
                ),
                BeatSegment(beat=4, start_s=b1 + body_d, duration_s=b4, asset_path=key_visual, overlay_path=ov4, zoom_in=True),
            ],
            1,
        )

    # Build a pool of 4–5 distinct trailer/visual shots for Beat 2 (3–20s)
    # When 4+ muted trailer clips exist, dedicate the full 3–20s details window to dynamic trailer shots!
    body_pool: list[Path] = []
    if len(anime_clips) >= 4:
        body_pool.extend(anime_clips)
    else:
        if anime_clips:
            body_pool.extend(anime_clips)
        secondary = list(image_paths[1:]) if len(image_paths) > 1 else list(image_paths)
        body_pool.extend(secondary)
        if bg_clips and len(body_pool) < 5:
            body_pool.extend(bg_clips)
    if not body_pool:
        body_pool.append(key_visual)

    body_count = 5 if b2 >= 14.0 else 4
    body_shot_d = b2 / body_count

    segments: list[BeatSegment] = [
        BeatSegment(beat=1, start_s=0.0, duration_s=b1, asset_path=key_visual, overlay_path=ov1, zoom_in=True),
    ]
    t = b1
    for i in range(body_count):
        segments.append(
            BeatSegment(
                beat=2,
                start_s=t,
                duration_s=body_shot_d,
                asset_path=body_pool[i % len(body_pool)],
                overlay_path=ov2,
                zoom_in=(i % 2 == 1),
            )
        )
        t += body_shot_d

    segments.append(
        BeatSegment(beat=3, start_s=t, duration_s=b3, asset_path=why_visual, overlay_path=ov3, zoom_in=False)
    )
    t += b3
    segments.append(
        BeatSegment(beat=4, start_s=t, duration_s=b4, asset_path=key_visual, overlay_path=ov4, zoom_in=True)
    )
    return segments, body_count


def _build_actu30_ffmpeg_cmd(
    ffmpeg_bin: str,
    segments: Sequence[BeatSegment],
    audio_path: Path,
    ass_path: Path,
    output_path: Path,
    *,
    duration_s: float,
    music_path: Path | None = None,
    music_start_s: float = 0.0,
    music_volume: float = _DEFAULT_MUSIC_VOLUME,
    transition_s: float = 0.45,
    fps: int = 30,
) -> list[str]:
    """Assemble Actu 30s MP4 (muted trailer + overlays + beat-synced xfade + karaoke + drop-aligned BGM)."""
    if not segments:
        raise VideoBuildError("No beat segments provided for Actu 30s.")

    n = len(segments)
    min_seg_d = min(s.duration_s for s in segments)
    safe_trans = max(0.0, min(transition_s, min_seg_d * 0.35)) if n > 1 else 0.0

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    seg_input_indices: list[tuple[int, int, int | None, float]] = []
    next_idx = 0
    for idx, seg in enumerate(segments):
        render_d = seg.duration_s + (safe_trans if idx < n - 1 else 0.0)
        a_in = next_idx
        if seg.asset_path.suffix.lower() in _VIDEO_EXTS:
            # Video clips are ALWAYS muted (we never map their audio stream)
            if seg.loop_clip:
                cmd.extend(["-stream_loop", "-1", "-t", f"{render_d:.3f}", "-i", str(seg.asset_path)])
            else:
                cmd.extend(["-t", f"{render_d:.3f}", "-i", str(seg.asset_path)])
        else:
            cmd.extend(["-i", str(seg.asset_path)])
        next_idx += 1
        ov_in = next_idx
        cmd.extend(["-i", str(seg.overlay_path)])
        next_idx += 1
        ov2_in: int | None = None
        if seg.second_overlay_path is not None:
            ov2_in = next_idx
            cmd.extend(["-i", str(seg.second_overlay_path)])
            next_idx += 1
        seg_input_indices.append((a_in, ov_in, ov2_in, render_d))

    audio_idx = next_idx
    cmd.extend(["-i", str(audio_path)])
    next_idx += 1
    bgm_idx: int | None = None
    if music_path is not None:
        bgm_idx = next_idx
        if music_start_s > 0.05:
            cmd.extend(["-ss", f"{music_start_s:.2f}"])
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filters: list[str] = []
    seg_labels: list[str] = []
    for idx, (seg, (a_in, ov_in, ov2_in, render_d)) in enumerate(zip(segments, seg_input_indices, strict=True)):
        frames = max(1, int(round(render_d * fps)))
        if seg.asset_path.suffix.lower() in _VIDEO_EXTS:
            base_chain = (
                f"[{a_in}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps={fps},setsar=1,format=rgba,"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS[b{idx}]"
            )
        else:
            z_expr = (
                f"1.0+0.065*(on/{frames})"
                if seg.zoom_in
                else f"1.065-0.065*(on/{frames})"
            )
            base_chain = (
                f"[{a_in}:v]scale={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2},"
                f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={frames}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={fps},"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS,setsar=1,format=rgba[b{idx}]"
            )
        if ov2_in is not None:
            sw = seg.second_overlay_at_s
            filters.append(
                f"{base_chain};"
                f"[{ov_in}:v]format=rgba[ov{idx}];"
                f"[{ov2_in}:v]format=rgba[ov2_{idx}];"
                f"[b{idx}][ov{idx}]overlay=0:0:format=auto:repeatlast=1:enable='lt(t,{sw:.3f})'[t{idx}];"
                f"[t{idx}][ov2_{idx}]overlay=0:0:format=auto:repeatlast=1:enable='gte(t,{sw:.3f})',format=yuv420p[v{idx}]"
            )
        else:
            filters.append(
                f"{base_chain};"
                f"[{ov_in}:v]format=rgba[ov{idx}];"
                f"[b{idx}][ov{idx}]overlay=0:0:format=auto:repeatlast=1,format=yuv420p[v{idx}]"
            )
        seg_labels.append(f"[v{idx}]")

    # Smooth cinema xfade transitions (smoothleft -> fadeblack) matching video_builder.py
    if n == 1 or safe_trans <= 0.05:
        joined_expr = f"{''.join(seg_labels)}concat=n={n}:v=1:a=0,"
    else:
        transitions = ("smoothleft", "fadeblack")
        prev_lbl = seg_labels[0]
        cum_offset = segments[0].duration_s
        for idx in range(1, n):
            out_lbl = f"[xf{idx}]"
            trans = transitions[(idx - 1) % len(transitions)]
            filters.append(
                f"{prev_lbl}{seg_labels[idx]}xfade=transition={trans}:"
                f"duration={safe_trans:.3f}:offset={cum_offset:.3f}{out_lbl}"
            )
            prev_lbl = out_lbl
            cum_offset += segments[idx].duration_s
        joined_expr = prev_lbl

    ass_escaped = escape_ass_filter_path(ass_path)
    filters.append(
        f"{joined_expr}"
        f"drawbox=x=74:y=1528:w=900:h=8:color=white@0.22:t=fill[base];"
        f"color=c=black@0.0:s=900x8:r={fps}:d={duration_s:.3f},format=rgba[trk];"
        f"color=c=#FF2A2A@0.95:s=900x8:r={fps}:d={duration_s:.3f},format=rgba[bar];"
        f"[trk][bar]overlay=x='-900+900*t/{duration_s:.3f}':y=0:shortest=1[prog];"
        f"[base][prog]overlay=x=74:y=1528:shortest=1,"
        f"ass='{ass_escaped}'[vout]"
    )

    audio_map = f"{audio_idx}:a"
    if bgm_idx is not None:
        fade_out_d = min(1.8, max(0.3, duration_s * 0.2))
        fade_start = max(0.0, duration_s - fade_out_d)
        filters.append(
            f"[{audio_idx}:a]volume=1.0[voice];"
            f"[{bgm_idx}:a]volume={music_volume:.2f},"
            f"afade=t=in:st=0:d=0.45,"
            f"afade=t=out:st={fade_start:.2f}:d={fade_out_d:.2f}[bgm];"
            f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
        )
        audio_map = "[aout]"

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "17",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-t",
            f"{duration_s:.3f}",
            str(output_path),
        ]
    )
    return cmd


async def build_actu_30s_video(
    item: Actu30Candidate,
    *,
    elevenlabs: ElevenLabsClient,
    generator: GeminiCarouselGenerator | None,
    clips_dir: str | Path = _DEFAULT_CLIPS_DIR,
    songs_dir: str | Path = _DEFAULT_SONGS_DIR,
    output_dir: str | Path = "data/videos",
    output_name: str | None = None,
    music_path: Path | None = None,
) -> Actu30VideoResult:
    """Produce a complete 4-beat `1 Actu en 30s` 1080×1920 MP4 with ElevenLabs voice + BGM."""
    script_text = await write_actu30_script(item, generator)
    hd_imgs, anime_clips, bg_clips = await download_actu30_assets(item, clips_dir=clips_dir)
    full_trailer: Path | None = None
    used_yt_trailer = False
    if len(anime_clips) == 1:
        full_trailer = anime_clips[0]
    elif not anime_clips:
        anilist_is_good_jp = False
        if item.trailer_id and (item.trailer_site or "").lower() == "youtube":
            if item.format_label.upper() == "FAN-ANIME":
                anilist_is_good_jp = True
            else:
                meta = await probe_youtube_metadata(item.trailer_id, trailer_site=item.trailer_site)
                if meta is not None:
                    meta_dur, meta_ch, meta_title = meta
                    anilist_is_good_jp = meta_dur >= 28.0 and not is_subtitled_upload(meta_ch, meta_title)
        if anilist_is_good_jp and item.trailer_id:
            # Keep AniList's official Japanese main PV directly (e.g. MAPPA, KADOKAWA, One Piece Official!)
            full_trailer = await fetch_full_muted_trailer(item.trailer_id, trailer_site=item.trailer_site)
            used_yt_trailer = full_trailer is not None
        elif item.format_label.upper() != "FAN-ANIME":
            # Short teaser (16s) or Global/subtitled upload -> search official raw Japanese PV
            jp_pv = await fetch_longer_official_trailer(
                item.title,
                native_title=item.native_title,
                exclude_id=item.trailer_id,
                min_duration_s=28.0,
            )
            if jp_pv is not None:
                full_trailer = jp_pv
                used_yt_trailer = True
        if full_trailer is None and item.trailer_id and (item.trailer_site or "").lower() == "youtube":
            full_trailer = await fetch_full_muted_trailer(item.trailer_id, trailer_site=item.trailer_site)
            used_yt_trailer = full_trailer is not None
    trailer_dur: float | None = probe_clip_duration(full_trailer) if full_trailer is not None else None
    # Filter out black screens, white flashes, and flat text cards into a clean unique reel
    if full_trailer is not None and trailer_dur is not None and trailer_dur >= 34.0:
        full_trailer = await ensure_clean_trailer_reel(full_trailer, target_duration_s=44.0)
        trailer_dur = probe_clip_duration(full_trailer)
    speech = await elevenlabs.synthesize_with_timestamps(script_text)

    ffmpeg_bin = resolve_ffmpeg_bin()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / (output_name or f"actu30_{uuid.uuid4().hex[:10]}.mp4")
    chosen_music = music_path if (music_path is not None and music_path.is_file()) else pick_background_music(songs_dir)

    ov1_b, ov2_b, ov3_b, ov4_b = render_beat_overlays(item)

    with tempfile.TemporaryDirectory(prefix="actu30_") as tmp_dir:
        tmp = Path(tmp_dir)
        audio_path = tmp / "voice.mp3"
        audio_path.write_bytes(speech.audio_bytes)
        duration_s = _probe_audio_duration(audio_path, speech.duration_s + 0.45)

        music_analysis: MusicAnalysis | None = None
        opening_s: float | None = None
        closing_s: float | None = None
        if chosen_music is not None:
            music_analysis = await asyncio.to_thread(analyze_music_track, chosen_music, duration_s)
            if music_analysis.drop_offset_s is not None and 2.2 <= music_analysis.drop_offset_s <= 4.4:
                opening_s = music_analysis.drop_offset_s
            else:
                opening_s = snap_to_beat(3.0, music_analysis.beat_s, min_s=2.4, max_s=4.2)
            closing_s = snap_to_beat(4.0, music_analysis.beat_s, min_s=3.4, max_s=4.8)

        ass_path = tmp / "captions.ass"
        ass_path.write_text(build_tiktok_ass(speech.words), encoding="utf-8")

        img_paths: list[Path] = []
        for idx, raw in enumerate(hd_imgs):
            ip = tmp / f"vis_{idx}.png"
            ip.write_bytes(raw)
            img_paths.append(ip)

        ov_paths: list[Path] = []
        for idx, ov_raw in enumerate((ov1_b, ov2_b, ov3_b, ov4_b), start=1):
            op = tmp / f"ov_{idx}.png"
            op.write_bytes(ov_raw)
            ov_paths.append(op)

        segments, body_count = build_4beat_segments(
            total_duration_s=duration_s,
            image_paths=img_paths,
            overlay_paths=(ov_paths[0], ov_paths[1], ov_paths[2], ov_paths[3]),
            anime_clips=anime_clips,
            bg_clips=bg_clips,
            full_trailer_path=full_trailer,
            trailer_duration_s=trailer_dur,
            opening_s=opening_s,
            closing_s=closing_s,
        )

        cmd = _build_actu30_ffmpeg_cmd(
            ffmpeg_bin,
            segments,
            audio_path,
            ass_path,
            final_path,
            duration_s=duration_s,
            music_path=chosen_music,
            music_start_s=music_analysis.start_s if music_analysis is not None else 0.0,
            transition_s=0.45,
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        # Rare Windows FFmpeg/x264 crash (e.g. 0xC000001D = 3221225501, 0xC0000005 = 3221225477):
        # retry once with conservative filter + encoder threading.
        if proc.returncode in {3221225501, 3221225477}:
            logger.warning("FFmpeg transient crash (%s); retrying Actu 30s with single-threaded filter.", proc.returncode)
            retry_cmd = [cmd[0], "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1", *cmd[1:]]
            proc = await asyncio.to_thread(
                subprocess.run,
                retry_cmd,
                capture_output=True,
                text=True,
                check=False,
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:320]
            raise VideoBuildError(f"FFmpeg Actu 30s failed ({proc.returncode}): {detail}")

    # Prune expired MP4s (>48h, keeping 3 newest) and stale trailer caches (>7d)
    cleanup_old_videos(out_dir)

    return Actu30VideoResult(
        mp4_path=final_path,
        title=item.title,
        script_text=script_text,
        duration_s=duration_s,
        voice_fallback_used=speech.fallback_used,
        used_local_clips=bool(anime_clips or bg_clips),
        body_shot_count=body_count,
        music_name=chosen_music.name if chosen_music is not None else None,
        used_trailer_clips=used_yt_trailer,
        music_bpm=music_analysis.bpm if music_analysis is not None else None,
        music_start_s=music_analysis.start_s if music_analysis is not None else 0.0,
    )
