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
from bot.services.elevenlabs_client import ElevenLabsClient, WordTimestamp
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
from bot.services.trailer_extractor import fetch_full_muted_trailer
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
      title { english romaji }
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
    third_overlay_path: Path | None = None
    third_overlay_at_s: float = 0.0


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
    excerpt_duration_s: float = 0.0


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
      title { english romaji }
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
        description=_clean_short(entry.get("description"), max_len=420),
        source_url=str(entry.get("siteUrl")).strip() if entry.get("siteUrl") else None,
        cover_url=cover_url,
        banner_url=banner_url,
        character_urls=tuple(char_urls[:4]),
        season_year=season_year,
        trailer_id=trailer_id,
        trailer_site=trailer_site,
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

    items: list[Actu30Candidate] = []
    seen_titles: set[str] = set()
    for entry in nodes:
        cand = _parse_entry_to_candidate(entry)
        if cand is None or cand.title.lower() in seen_titles:
            continue
        seen_titles.add(cand.title.lower())
        items.append(cand)
        if len(items) >= limit:
            break
    return items


async def fetch_hot_announcements(
    *,
    limit: int = 25,
    http_client: httpx.AsyncClient | None = None,
) -> list[Actu30Candidate]:
    """Fetch top deduplicated trending upcoming anime announcements from AniList."""
    body = {"query": _HOT_ANNOUNCEMENTS_QUERY, "variables": {"perPage": max(30, limit + 10)}}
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

    seen: set[str] = set()
    items: list[Actu30Candidate] = []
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


async def write_actu30_script(
    item: Actu30Candidate,
    generator: GeminiCarouselGenerator | None,
) -> str:
    """Write a tight 4-beat French spoken breaking-news script (~68-82 words, ~28-30s)."""
    from bot.services.elevenlabs_client import normalize_french_tts_punctuation

    spoken_date = normalize_french_tts_punctuation(item.date_label).rstrip(".")
    studio_txt = f"animé par {item.studio}" if item.studio else "qui fait déjà beaucoup parler"
    status_txt = "officiellement daté" if item.is_official else "annoncé"
    trailer_txt = "Et un trailer officiel est déjà disponible ! " if item.has_trailer else ""
    outro_line = (
        "Alors, cette annonce, elle vous hype ou pas ? "
        "Dites-le en commentaire, et abonnez-vous pour ne pas rater la suite !"
    )
    fallback = (
        f"Grosse annonce anime ! {item.title} revient et ça risque de tout casser. "
        f"Ce nouveau projet {item.format_label.lower()} est {status_txt} pour le {spoken_date}, {studio_txt}. "
        f"{trailer_txt}"
        "C'est clairement l'une des sorties les plus attendues par la communauté cette saison, avec des attentes énormes sur l'animation. "
        f"{outro_line}"
    )
    if generator is None:
        return fallback

    prompt = (
        "Tu es un créateur TikTok anime francophone expert en actu rapide.\n"
        "Écris un script VOIX OFF naturel et fluide d'environ 30 à 35 SECONDES "
        "(65 à 80 mots en français naturel parlé, avec des pauses claires via virgules et points pour éviter de débiter trop vite).\n"
        f"Annonce : {item.title}\n"
        f"Format : {item.format_label}\n"
        f"Date ({'OFFICIELLE' if item.is_official else 'ANNONCÉE / fenêtre'}) : {spoken_date}\n"
        f"Studio : {item.studio or 'Non précisé'}\n"
        f"Trailer officiel dispo : {'Oui' if item.has_trailer else 'Non'}\n"
        f"Contexte réel (interdit d'inventer) : {item.description[:450]}\n\n"
        "Respecte EXACTEMENT cette structure en 4 temps :\n"
        "1. 0–3s : L'annonce choc immédiate (phrase ultra courte).\n"
        "2. 3–20s : Les détails concrets (date, studio, format, ce qu'on sait vraiment).\n"
        "3. 20–26s : Pourquoi c'est énorme / important pour les fans.\n"
        f"4. 26–30s : Termine OBLIGATOIREMENT par cette phrase EXACTE mot pour mot : « {outro_line} »\n"
        "RÈGLES : texte brut parlé uniquement. Aucun emoji, aucun hashtag, aucun Markdown, aucun minutage. "
        "Écris TOUTES les dates en chiffres avec le mois complet (ex : « 2 avril 2027 », JAMAIS « deux mille vingt-sept » ni « AVR. »). "
        "Ponctuation et accents français impeccables OBLIGATOIRES : conserve TOUS les accents "
        "(é, è, ê, à, ç, ô, î, œ) et TOUTES les apostrophes "
        "(c'est, l'anime, d'un, qu'il, n'est, jusqu'à), les virgules, les points et les ? / ! "
        "pour une lecture vocale naturelle (ne sépare jamais les apostrophes en « c est » ou « l anime »)."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    try:
        data = await generator._post_json(
            url,
            {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.6}},
            timeout=25.0,
        )
        raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        cleaned = " ".join(re.sub(r"[*_#\[\]]", "", raw).split())
        if len(cleaned.split()) >= 35:
            return cleaned[:760]
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Actu 30s script fallback for %s: %s", item.title, exc)
    return fallback


async def write_actu30_script_parts(
    item: Actu30Candidate,
    generator: GeminiCarouselGenerator | None,
) -> tuple[str, str]:
    """Write `(intro_and_details_script, closing_cta_script)` wrapping a pure trailer excerpt.

    Part 1 covers the hook, verified details, hype reason, and hands off naturally to the
    trailer showcase ("On vous laisse admirer un extrait du trailer !"). Part 2 plays right
    after the excerpt on the 'TON AVIS ?' closing slide.
    """
    from bot.services.elevenlabs_client import normalize_french_tts_punctuation

    spoken_date = normalize_french_tts_punctuation(item.date_label).rstrip(".")
    studio_txt = f"animé par {item.studio}" if item.studio else "qui fait déjà beaucoup parler"
    status_txt = "officiellement daté" if item.is_official else "annoncé"
    transition_line = "On vous laisse admirer un extrait du trailer !"
    closing_line = (
        "Alors, vous en avez pensé quoi de cet extrait ? "
        "Dites-le en commentaire, et abonnez-vous pour ne pas rater la suite !"
    )
    fallback_part1 = (
        f"Grosse annonce anime ! {item.title} arrive et ça risque de tout casser. "
        f"Ce projet {item.format_label.lower()} est {status_txt} pour le {spoken_date}, {studio_txt}. "
        "Les attentes autour de l'animation et de l'ambiance sont déjà énormes dans la communauté. "
        f"{transition_line}"
    )
    if generator is None:
        return fallback_part1, closing_line

    prompt = (
        "Tu es un créateur TikTok anime francophone expert en actu rapide.\n"
        "Écris UNIQUEMENT la première partie de la voix off (environ 18 à 23 SECONDES, "
        "45 à 58 mots en français naturel parlé, avec des virgules et points pour respirer).\n"
        f"Annonce : {item.title}\n"
        f"Format : {item.format_label}\n"
        f"Date ({'OFFICIELLE' if item.is_official else 'ANNONCÉE / fenêtre'}) : {spoken_date}\n"
        f"Studio : {item.studio or 'Non précisé'}\n"
        f"Contexte réel (interdit d'inventer) : {item.description[:450]}\n\n"
        "Structure :\n"
        "1. L'annonce choc immédiate (phrase courte).\n"
        "2. Les détails concrets (date, studio, format, ce qu'on sait vraiment).\n"
        "3. Pourquoi les fans l'attendent autant.\n"
        f"4. Termine OBLIGATOIREMENT par cette phrase EXACTE mot pour mot : « {transition_line} »\n"
        "Ne mets AUCUNE question finale ni 'abonne-toi' (ça arrive après l'extrait).\n"
        "RÈGLES : texte brut parlé uniquement. Aucun emoji, aucun hashtag, aucun Markdown, aucun minutage. "
        "Écris TOUTES les dates en chiffres avec le mois complet (ex : « 6 janvier 2027 », JAMAIS « AVR. » ni « JANV. »). "
        "Ponctuation et accents français impeccables OBLIGATOIRES : conserve TOUS les accents "
        "(é, è, ê, à, ç, ô, î, œ) et TOUTES les apostrophes "
        "(c'est, l'anime, d'un, qu'il, n'est, jusqu'à)."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    try:
        data = await generator._post_json(
            url,
            {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.6}},
            timeout=25.0,
        )
        raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        cleaned = " ".join(re.sub(r"[*_#\[\]]", "", raw).split())
        if len(cleaned.split()) >= 28:
            if "extrait" not in cleaned.lower():
                cleaned = f"{cleaned.rstrip('.!?')} ! {transition_line}"
            return cleaned[:620], closing_line
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Actu 30s part1 script fallback for %s: %s", item.title, exc)
    return fallback_part1, closing_line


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
        # Prefer crisp Kitsu poster for TV/ONA; keep clean AniList key visual for MOVIE
        if item.format_label != "FILM":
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


def render_excerpt_overlay(
    *,
    fonts_dir: str | Path | None = "assets/fonts",
    handle: str = "@actumangaanime",
) -> bytes:
    """Render an ultra-clean transparent overlay for the pure trailer showcase excerpt."""
    fdir = Path(fonts_dir) if fonts_dir is not None else None
    ov = _top_scrim(Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0)), height=320, max_alpha=115)
    d = ImageDraw.Draw(ov)
    _draw_top_bar(d, "EXTRAIT TRAILER", _VIVID_RED, right_text=handle, fonts_dir=fdir)
    return _save_rgba_png(ov)


def build_4beat_segments(
    *,
    total_duration_s: float,
    image_paths: Sequence[Path],
    overlay_paths: tuple[Path, Path, Path, Path],
    anime_clips: Sequence[Path] = (),
    bg_clips: Sequence[Path] = (),
    full_trailer_path: Path | None = None,
    opening_s: float | None = None,
    closing_s: float | None = None,
    part1_duration_s: float | None = None,
    excerpt_duration_s: float = 0.0,
    excerpt_overlay_path: Path | None = None,
) -> tuple[list[BeatSegment], int]:
    """Assemble the Actu 30s timeline (`0–3s` cover → continuous trailer → `[excerpt]` → closing).

    `opening_s` and `closing_s` optionally snap transitions onto the detected music drop/beat.
    When `excerpt_duration_s > 0` and `part1_duration_s` is set, the trailer keeps rolling cleanly
    without voice or subtitles under `excerpt_overlay_path` before fading to 'TON AVIS ?'.
    Falls back to multi-shot visuals when no continuous trailer is available.
    Returns `(segments, body_shot_count)`.
    """
    if not image_paths:
        raise VideoBuildError("Au moins un visuel HD est requis pour construire les 4 séquences.")
    b1, b2, b3, b4 = compute_beat_durations(total_duration_s)
    ov1, ov2, ov3, ov4 = overlay_paths

    key_visual = image_paths[0]
    why_visual = image_paths[1] if len(image_paths) >= 2 else key_visual

    # Showcase excerpt mode: Cover -> Trailer+Infos -> Pure Trailer Excerpt -> Closing "TON AVIS ?"
    if full_trailer_path is not None and excerpt_duration_s > 0.0 and part1_duration_s is not None:
        b1_ex = max(2.0, min(4.8, opening_s if opening_s is not None else 3.0))
        part1_body_d = max(4.0, part1_duration_s - b1_ex)
        ov2_end_d = round(part1_body_d * 0.65, 3)
        trailer_total_d = part1_body_d + excerpt_duration_s
        b4_ex = max(2.0, total_duration_s - b1_ex - trailer_total_d)
        return (
            [
                BeatSegment(beat=1, start_s=0.0, duration_s=b1_ex, asset_path=key_visual, overlay_path=ov1, zoom_in=True),
                BeatSegment(
                    beat=2,
                    start_s=b1_ex,
                    duration_s=trailer_total_d,
                    asset_path=full_trailer_path,
                    overlay_path=ov2,
                    zoom_in=False,
                    second_overlay_path=ov3,
                    second_overlay_at_s=ov2_end_d,
                    third_overlay_path=excerpt_overlay_path,
                    third_overlay_at_s=part1_body_d,
                ),
                BeatSegment(
                    beat=4,
                    start_s=b1_ex + trailer_total_d,
                    duration_s=b4_ex,
                    asset_path=key_visual,
                    overlay_path=ov4,
                    zoom_in=True,
                ),
            ],
            1,
        )

    if opening_s is not None and closing_s is not None and total_duration_s >= 16.0:
        b1 = max(2.0, min(4.8, opening_s))
        b4 = max(2.8, min(5.2, closing_s))
        middle = max(6.0, total_duration_s - b1 - b4)
        b3 = min(6.0, max(2.5, round(middle * (6.0 / 23.0), 3)))
        b2 = max(3.0, middle - b3)

    # Preferred mode: Opening cover -> continuous rolling muted trailer -> closing "TON AVIS ?"
    if full_trailer_path is not None:
        return (
            [
                BeatSegment(beat=1, start_s=0.0, duration_s=b1, asset_path=key_visual, overlay_path=ov1, zoom_in=True),
                BeatSegment(
                    beat=2,
                    start_s=b1,
                    duration_s=b2 + b3,
                    asset_path=full_trailer_path,
                    overlay_path=ov2,
                    zoom_in=False,
                    second_overlay_path=ov3,
                    second_overlay_at_s=b2,
                ),
                BeatSegment(beat=4, start_s=b1 + b2 + b3, duration_s=b4, asset_path=key_visual, overlay_path=ov4, zoom_in=True),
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


def _build_bgm_volume_expr(
    base_vol: float,
    excerpt_window_s: tuple[float, float] | None,
    *,
    peak_vol: float = 0.42,
    ramp_s: float = 0.40,
) -> str:
    """Build an FFmpeg `volume` expression that swells music smoothly during a trailer excerpt."""
    if excerpt_window_s is None:
        return f"{base_vol:.2f}"
    e0, e1 = excerpt_window_s
    if e1 - e0 <= ramp_s * 2.2:
        return f"{base_vol:.2f}"
    delta = peak_vol - base_vol
    up_start = max(0.0, e0 - 0.10)
    up_end = up_start + ramp_s
    dn_end = e1 + 0.10
    dn_start = dn_end - ramp_s
    # Note: commas inside FFmpeg filter expressions must be escaped as `\,`
    return (
        f"if(lt(t\\,{up_start:.3f})\\,{base_vol:.2f}\\,"
        f"if(lt(t\\,{up_end:.3f})\\,{base_vol:.2f}+{delta:.2f}*(t-{up_start:.3f})/{ramp_s:.3f}\\,"
        f"if(lt(t\\,{dn_start:.3f})\\,{peak_vol:.2f}\\,"
        f"if(lt(t\\,{dn_end:.3f})\\,{peak_vol:.2f}-{delta:.2f}*(t-{dn_start:.3f})/{ramp_s:.3f}\\,"
        f"{base_vol:.2f}))))"
    )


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
    voice2_path: Path | None = None,
    voice2_start_s: float = 0.0,
    excerpt_window_s: tuple[float, float] | None = None,
) -> list[str]:
    """Assemble Actu 30s MP4 (muted trailer + overlays + beat-synced xfade + karaoke + drop-aligned BGM)."""
    if not segments:
        raise VideoBuildError("No beat segments provided for Actu 30s.")

    n = len(segments)
    min_seg_d = min(s.duration_s for s in segments)
    safe_trans = max(0.0, min(transition_s, min_seg_d * 0.35)) if n > 1 else 0.0

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    seg_input_indices: list[tuple[int, int, int | None, int | None, float]] = []
    next_idx = 0
    for idx, seg in enumerate(segments):
        render_d = seg.duration_s + (safe_trans if idx < n - 1 else 0.0)
        a_in = next_idx
        if seg.asset_path.suffix.lower() in _VIDEO_EXTS:
            # Video clips are ALWAYS muted (we never map their audio stream)
            cmd.extend(["-stream_loop", "-1", "-t", f"{render_d:.3f}", "-i", str(seg.asset_path)])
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
        ov3_in: int | None = None
        if seg.third_overlay_path is not None:
            ov3_in = next_idx
            cmd.extend(["-i", str(seg.third_overlay_path)])
            next_idx += 1
        seg_input_indices.append((a_in, ov_in, ov2_in, ov3_in, render_d))

    audio_idx = next_idx
    cmd.extend(["-i", str(audio_path)])
    next_idx += 1
    voice2_idx: int | None = None
    if voice2_path is not None:
        voice2_idx = next_idx
        cmd.extend(["-i", str(voice2_path)])
        next_idx += 1
    bgm_idx: int | None = None
    if music_path is not None:
        bgm_idx = next_idx
        if music_start_s > 0.05:
            cmd.extend(["-ss", f"{music_start_s:.2f}"])
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filters: list[str] = []
    seg_labels: list[str] = []
    for idx, (seg, (a_in, ov_in, ov2_in, ov3_in, render_d)) in enumerate(zip(segments, seg_input_indices, strict=True)):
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
        if ov2_in is not None and ov3_in is not None:
            sw1 = seg.second_overlay_at_s
            sw2 = seg.third_overlay_at_s
            filters.append(
                f"{base_chain};"
                f"[{ov_in}:v]format=rgba[ov{idx}];"
                f"[{ov2_in}:v]format=rgba[ov2_{idx}];"
                f"[{ov3_in}:v]format=rgba[ov3_{idx}];"
                f"[b{idx}][ov{idx}]overlay=0:0:format=auto:repeatlast=1:enable='lt(t,{sw1:.3f})'[t{idx}a];"
                f"[t{idx}a][ov2_{idx}]overlay=0:0:format=auto:repeatlast=1:"
                f"enable='gte(t,{sw1:.3f})*lt(t,{sw2:.3f})'[t{idx}b];"
                f"[t{idx}b][ov3_{idx}]overlay=0:0:format=auto:repeatlast=1:"
                f"enable='gte(t,{sw2:.3f})',format=yuv420p[v{idx}]"
            )
        elif ov2_in is not None:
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

    if voice2_idx is not None:
        delay_ms = max(0, int(round(voice2_start_s * 1000)))
        voice_chain = (
            f"[{audio_idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume=1.0[vp1];"
            f"[{voice2_idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
            f"adelay={delay_ms}|{delay_ms},volume=1.0[vp2];"
            f"[vp1][vp2]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
            f"apad=whole_dur={duration_s:.3f},atrim=0:{duration_s:.3f}[voice]"
        )
        voice_map = "[voice]"
    else:
        voice_chain = f"[{audio_idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume=1.0[voice]"
        voice_map = "[voice]"

    audio_map = f"{audio_idx}:a"
    if bgm_idx is not None:
        fade_out_d = min(1.8, max(0.3, duration_s * 0.2))
        fade_start = max(0.0, duration_s - fade_out_d)
        bgm_vol_expr = _build_bgm_volume_expr(music_volume, excerpt_window_s)
        vol_filter = (
            f"volume='{bgm_vol_expr}':eval=frame"
            if excerpt_window_s is not None
            else f"volume={bgm_vol_expr}"
        )
        filters.append(
            f"{voice_chain};"
            f"[{bgm_idx}:a]aresample=44100,aformat=channel_layouts=stereo,{vol_filter},"
            f"afade=t=in:st=0:d=0.45,"
            f"afade=t=out:st={fade_start:.2f}:d={fade_out_d:.2f}[bgm];"
            f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
        )
        audio_map = "[aout]"
    elif voice2_idx is not None:
        filters.append(voice_chain)
        audio_map = voice_map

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
    include_trailer_excerpt: bool = True,
) -> Actu30VideoResult:
    """Produce a complete `1 Actu en 30s` 1080×1920 MP4 with ElevenLabs voice + BGM.

    When a continuous trailer is available and `include_trailer_excerpt=True`, inserts a
    clean ~5.5s music-swelled trailer showcase between Part 1 and the closing 'TON AVIS ?' CTA.
    """
    hd_imgs, anime_clips, bg_clips = await download_actu30_assets(item, clips_dir=clips_dir)
    full_trailer: Path | None = None
    used_yt_trailer = False
    if len(anime_clips) == 1:
        full_trailer = anime_clips[0]
    elif not anime_clips and item.trailer_id and (item.trailer_site or "").lower() == "youtube":
        full_trailer = await fetch_full_muted_trailer(item.trailer_id, trailer_site=item.trailer_site)
        used_yt_trailer = full_trailer is not None

    use_excerpt = bool(include_trailer_excerpt and full_trailer is not None)
    if use_excerpt:
        part1_script, part2_script = await write_actu30_script_parts(item, generator)
        script_text = f"{part1_script} [EXTRAIT TRAILER] {part2_script}"
        speech = await elevenlabs.synthesize_with_timestamps(part1_script)
        speech2 = await elevenlabs.synthesize_with_timestamps(part2_script)
    else:
        script_text = await write_actu30_script(item, generator)
        speech = await elevenlabs.synthesize_with_timestamps(script_text)
        speech2 = None

    ffmpeg_bin = resolve_ffmpeg_bin()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / (output_name or f"actu30_{uuid.uuid4().hex[:10]}.mp4")
    chosen_music = music_path if (music_path is not None and music_path.is_file()) else pick_background_music(songs_dir)

    ov1_b, ov2_b, ov3_b, ov4_b = render_beat_overlays(item)
    ov_excerpt_b = render_excerpt_overlay() if use_excerpt else None

    with tempfile.TemporaryDirectory(prefix="actu30_") as tmp_dir:
        tmp = Path(tmp_dir)
        audio_path = tmp / "voice.mp3"
        audio_path.write_bytes(speech.audio_bytes)
        part1_dur = _probe_audio_duration(audio_path, speech.duration_s + 0.30)

        voice2_path: Path | None = None
        part2_dur = 0.0
        if speech2 is not None:
            voice2_path = tmp / "voice2.mp3"
            voice2_path.write_bytes(speech2.audio_bytes)
            part2_dur = _probe_audio_duration(voice2_path, speech2.duration_s + 0.35)

        est_excerpt_s = 5.5 if use_excerpt else 0.0
        est_total_s = (part1_dur + est_excerpt_s + part2_dur) if use_excerpt else (part1_dur + 0.15)

        music_analysis: MusicAnalysis | None = None
        opening_s: float | None = None
        closing_s: float | None = None
        excerpt_dur = est_excerpt_s
        if chosen_music is not None:
            music_analysis = await asyncio.to_thread(analyze_music_track, chosen_music, est_total_s)
            if music_analysis.drop_offset_s is not None and 2.2 <= music_analysis.drop_offset_s <= 4.4:
                opening_s = music_analysis.drop_offset_s
            else:
                opening_s = snap_to_beat(3.0, music_analysis.beat_s, min_s=2.4, max_s=4.2)
            if use_excerpt:
                excerpt_dur = snap_to_beat(5.5, music_analysis.beat_s, min_s=4.5, max_s=6.5)
            else:
                closing_s = snap_to_beat(4.0, music_analysis.beat_s, min_s=3.4, max_s=4.8)

        if use_excerpt and speech2 is not None:
            voice2_start_s = part1_dur + excerpt_dur
            duration_s = voice2_start_s + part2_dur
            shifted_words = [
                WordTimestamp(
                    word=w.word,
                    start_s=w.start_s + voice2_start_s,
                    end_s=w.end_s + voice2_start_s,
                )
                for w in speech2.words
            ]
            all_words = [*speech.words, *shifted_words]
            excerpt_window_s: tuple[float, float] | None = (part1_dur, voice2_start_s)
        else:
            voice2_start_s = 0.0
            duration_s = part1_dur + 0.15
            all_words = list(speech.words)
            excerpt_window_s = None

        ass_path = tmp / "captions.ass"
        ass_path.write_text(build_tiktok_ass(all_words), encoding="utf-8")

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

        ov_excerpt_path: Path | None = None
        if ov_excerpt_b is not None:
            ov_excerpt_path = tmp / "ov_excerpt.png"
            ov_excerpt_path.write_bytes(ov_excerpt_b)

        segments, body_count = build_4beat_segments(
            total_duration_s=duration_s,
            image_paths=img_paths,
            overlay_paths=(ov_paths[0], ov_paths[1], ov_paths[2], ov_paths[3]),
            anime_clips=anime_clips,
            bg_clips=bg_clips,
            full_trailer_path=full_trailer,
            opening_s=opening_s,
            closing_s=closing_s,
            part1_duration_s=part1_dur if use_excerpt else None,
            excerpt_duration_s=excerpt_dur if use_excerpt else 0.0,
            excerpt_overlay_path=ov_excerpt_path,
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
            voice2_path=voice2_path,
            voice2_start_s=voice2_start_s,
            excerpt_window_s=excerpt_window_s,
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

    return Actu30VideoResult(
        mp4_path=final_path,
        title=item.title,
        script_text=script_text,
        duration_s=duration_s,
        voice_fallback_used=bool(speech.fallback_used or (speech2 is not None and speech2.fallback_used)),
        used_local_clips=bool(anime_clips or bg_clips),
        body_shot_count=body_count,
        music_name=chosen_music.name if chosen_music is not None else None,
        used_trailer_clips=used_yt_trailer,
        music_bpm=music_analysis.bpm if music_analysis is not None else None,
        music_start_s=music_analysis.start_s if music_analysis is not None else 0.0,
        excerpt_duration_s=excerpt_dur if use_excerpt else 0.0,
    )
