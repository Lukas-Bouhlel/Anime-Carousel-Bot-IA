"""Authentic Japanese anime VO quote lookup via Immersion Kit v2 and Nadeshiko.

- Primary (no API key): Immersion Kit v2 (`https://apiv2.immersionkit.com/search`)
  with verified OVH S3 media URLs (`https://immersionkit.s3.bhs.io.cloud.ovh.net/media/anime/...`).
- Secondary (requires `NADESHIKO_API_KEY`): Nadeshiko REST API (`https://api.nadeshiko.co/v1/search`)
  covering series absent from Immersion Kit (e.g. Attack on Titan, Naruto).
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import httpx

from bot.services.video_builder import resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

_IK_SEARCH_URL: Final[str] = "https://apiv2.immersionkit.com/search"
_IK_MEDIA_BASE: Final[str] = "https://immersionkit.s3.bhs.io.cloud.ovh.net/media/anime"
_NADESHIKO_SEARCH_URL: Final[str] = "https://api.nadeshiko.co/v1/search"
_NADESHIKO_MEDIA_SEARCH_URL: Final[str] = "https://api.nadeshiko.co/v1/search/media"
_NADESHIKO_MEDIA_URL: Final[str] = "https://api.nadeshiko.co/v1/media"

# Known Immersion Kit deck slug -> exact S3 folder casing
_IK_DECK_FOLDERS: Final[dict[str, str]] = {
    "death_note": "Death Note",
    "code_geass_season_1": "Code Geass Season 1",
    "fullmetal_alchemist_brotherhood": "Fullmetal Alchemist Brotherhood",
    "demon_slayer___kimetsu_no_yaiba": "Demon Slayer - Kimetsu no Yaiba",
    "hunter_x_hunter": "Hunter x Hunter",
    "frieren_beyond_journey_s_end": "Frieren Beyond Journey's End",
    "fairy_tail": "Fairy Tail",
    "boku_no_hero_academia_season_1": "Boku no Hero Academia Season 1",
    "fate_stay_night_unlimited_blade_works": "Fate Stay Night Unlimited Blade Works",
    "fate_zero": "Fate Zero",
    "assassination_classroom_season_1": "Assassination Classroom Season 1",
    "kakegurui": "Kakegurui",
    "kill_la_kill": "Kill la Kill",
}


@dataclass(frozen=True, slots=True)
class VOQuerySpec:
    """One targeted anime VO quote query (used singly or chained for multi-part lines)."""

    query_ja: str
    anime_en: str = ""
    ik_deck_slug: str | None = None
    ik_example_id: str | None = None
    nadeshiko_media_id: str | None = None
    episode: int | None = None
    exclude_ja: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VOQuoteClip:
    """Downloaded Japanese VO quote MP3 + optional original anime screenshot."""

    audio_bytes: bytes
    audio_ext: str
    source_label: str
    text_ja: str
    provider: str  # immersionkit | nadeshiko | manual
    image_bytes: bytes | None = None
    image_ext: str = ".jpg"
    episode: int | None = None
    video_bytes: bytes | None = None
    video_ext: str = ".mp4"


def _ik_folder_candidates(deck_slug: str) -> list[str]:
    out: list[str] = []
    if deck_slug in _IK_DECK_FOLDERS:
        out.append(_IK_DECK_FOLDERS[deck_slug])
    title_case = " ".join(part.capitalize() for part in deck_slug.replace("___", " - ").split("_") if part)
    if title_case and title_case not in out:
        out.append(title_case)
    if deck_slug not in out:
        out.append(deck_slug)
    return out


def _extract_ik_episode(sound_filename: str) -> int | None:
    parts = sound_filename.split("_")
    for tok in parts:
        if tok.isdigit() and 1 <= len(tok) <= 3:
            return int(tok)
    return None


async def search_immersionkit_vo(
    spec: VOQuerySpec,
    *,
    timeout: float = 15.0,
    http_client: httpx.AsyncClient | None = None,
) -> VOQuoteClip | None:
    """Search Immersion Kit v2 for a matching Japanese anime VO clip (free, no API key)."""
    if not spec.query_ja.strip():
        return None
    params: dict[str, Any] = {
        "q": spec.query_ja.strip(),
        "category": "anime",
        "limit": 12,
    }
    if spec.ik_deck_slug:
        params["index"] = spec.ik_deck_slug
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers)
    try:
        resp = await client.get(_IK_SEARCH_URL, params=params, headers=headers)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        examples = payload.get("examples") or []
        if not isinstance(examples, list) or not examples:
            return None

        chosen: dict[str, Any] | None = None
        for ex in examples:
            if not isinstance(ex, dict):
                continue
            sent = str(ex.get("sentence") or "")
            if spec.exclude_ja and any(bad in sent for bad in spec.exclude_ja):
                continue
            if spec.ik_example_id and str(ex.get("id") or "") == spec.ik_example_id:
                chosen = ex
                break
            deck = str(ex.get("title") or "").lower()
            if spec.ik_deck_slug and deck != spec.ik_deck_slug.lower():
                continue
            if not spec.ik_deck_slug and spec.anime_en:
                anime_low = spec.anime_en.lower().replace(" ", "_")
                if anime_low not in deck and deck.replace("_", " ") not in spec.anime_en.lower():
                    continue
            if str(ex.get("sound") or "").strip():
                chosen = ex
                if spec.episode is None or _extract_ik_episode(str(ex.get("sound") or "")) == spec.episode:
                    break
        if chosen is None:
            return None

        deck_slug = str(chosen.get("title") or spec.ik_deck_slug or "").strip()
        sound_file = str(chosen.get("sound") or "").strip()
        image_file = str(chosen.get("image") or "").strip()
        if not deck_slug or not sound_file:
            return None

        audio_bytes: bytes | None = None
        image_bytes: bytes | None = None
        for folder in _ik_folder_candidates(deck_slug):
            base = f"{_IK_MEDIA_BASE}/{quote(folder)}/media"
            ar = await client.get(f"{base}/{quote(sound_file)}")
            if ar.status_code == 200 and len(ar.content) > 1024:
                audio_bytes = ar.content
                if image_file:
                    ir = await client.get(f"{base}/{quote(image_file)}")
                    if ir.status_code == 200 and len(ir.content) > 1024:
                        image_bytes = ir.content
                break
        if audio_bytes is None:
            return None

        ep_num = _extract_ik_episode(sound_file)
        display_anime = spec.anime_en or _ik_folder_candidates(deck_slug)[0]
        src_lbl = f"{display_anime} · Ép. {ep_num}" if ep_num is not None else display_anime
        return VOQuoteClip(
            audio_bytes=audio_bytes,
            audio_ext=".mp3",
            source_label=src_lbl,
            text_ja=str(chosen.get("sentence") or spec.query_ja).strip(),
            provider="immersionkit",
            image_bytes=image_bytes,
            image_ext=".jpg",
            episode=ep_num,
        )
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Immersion Kit VO lookup failed for %r: %s", spec.query_ja, exc)
        return None
    finally:
        if owns_client:
            await client.aclose()


async def _resolve_nadeshiko_media_info(
    client: httpx.AsyncClient,
    media_id: str,
    *,
    headers: dict[str, str],
) -> str:
    try:
        r = await client.get(f"{_NADESHIKO_MEDIA_URL}/{media_id}", headers=headers)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict):
                return str(data.get("nameEn") or data.get("nameRomaji") or data.get("nameJa") or "").strip()
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    return ""


async def _find_nadeshiko_media_id(
    client: httpx.AsyncClient,
    anime_en: str,
    *,
    headers: dict[str, str],
) -> str | None:
    if not anime_en.strip():
        return None
    try:
        r = await client.post(_NADESHIKO_MEDIA_SEARCH_URL, json={"query": anime_en.strip()}, headers=headers)
        if r.status_code != 200:
            return None
        items = r.json().get("media") or []
        if isinstance(items, list) and items and isinstance(items[0], dict):
            pid = str(items[0].get("publicId") or "").strip()
            return pid or None
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    return None


async def search_nadeshiko_vo(
    spec: VOQuerySpec,
    *,
    api_key: str | None,
    timeout: float = 15.0,
    http_client: httpx.AsyncClient | None = None,
) -> VOQuoteClip | None:
    """Search Nadeshiko v1 REST API for a matching Japanese anime VO clip (requires API key)."""
    key = (api_key or "").strip()
    if not key or not spec.query_ja.strip():
        return None
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    try:
        target_media_id = spec.nadeshiko_media_id
        if target_media_id is None and spec.anime_en:
            target_media_id = await _find_nadeshiko_media_id(client, spec.anime_en, headers=headers)

        resp = await client.post(
            _NADESHIKO_SEARCH_URL,
            json={"query": {"search": spec.query_ja.strip()}},
            headers=headers,
        )
        if resp.status_code != 200:
            logger.warning("Nadeshiko search HTTP %s for %r", resp.status_code, spec.query_ja)
            return None
        segments = resp.json().get("segments") or []
        if not isinstance(segments, list) or not segments:
            return None

        chosen: dict[str, Any] | None = None
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            mid = str(seg.get("mediaPublicId") or "").strip()
            ep = seg.get("episode")
            text_ja = str((seg.get("textJa") or {}).get("content") or "").strip()
            if spec.exclude_ja and any(bad in text_ja for bad in spec.exclude_ja):
                continue
            if target_media_id and mid != target_media_id:
                continue
            if spec.episode is not None and ep != spec.episode:
                continue
            audio_url = str((seg.get("urls") or {}).get("audioUrl") or "").strip()
            if audio_url:
                chosen = seg
                break

        if chosen is None:
            return None

        urls = chosen.get("urls") or {}
        audio_url = str(urls.get("audioUrl") or "").strip()
        image_url = str(urls.get("imageUrl") or "").strip()
        video_url = str(urls.get("videoUrl") or "").strip()
        ar = await client.get(audio_url)
        if ar.status_code != 200 or len(ar.content) < 1024:
            return None

        image_bytes: bytes | None = None
        image_ext = ".webp"
        if image_url:
            ir = await client.get(image_url)
            if ir.status_code == 200 and len(ir.content) > 1024:
                image_bytes = ir.content
                if image_url.lower().endswith(".jpg") or image_url.lower().endswith(".jpeg"):
                    image_ext = ".jpg"
                elif image_url.lower().endswith(".png"):
                    image_ext = ".png"

        video_bytes: bytes | None = None
        if video_url:
            vr = await client.get(video_url)
            if vr.status_code == 200 and 1024 < len(vr.content) < 15 * 1024 * 1024:
                video_bytes = vr.content

        ep_num = int(chosen["episode"]) if isinstance(chosen.get("episode"), int) else None
        mid_str = str(chosen.get("mediaPublicId") or "").strip()
        anime_lbl = spec.anime_en
        if not anime_lbl and mid_str:
            anime_lbl = await _resolve_nadeshiko_media_info(client, mid_str, headers=headers)
        src_lbl = f"{anime_lbl} · Ép. {ep_num}" if (anime_lbl and ep_num is not None) else (anime_lbl or "Anime VO")
        text_ja = str((chosen.get("textJa") or {}).get("content") or spec.query_ja).strip()
        return VOQuoteClip(
            audio_bytes=ar.content,
            audio_ext=".mp3",
            source_label=src_lbl,
            text_ja=text_ja,
            provider="nadeshiko",
            image_bytes=image_bytes,
            image_ext=image_ext,
            episode=ep_num,
            video_bytes=video_bytes,
            video_ext=".mp4",
        )
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Nadeshiko VO lookup failed for %r: %s", spec.query_ja, exc)
        return None
    finally:
        if owns_client:
            await client.aclose()


def _concat_mp3_bytes(chunks: Sequence[bytes]) -> bytes:
    """Seamlessly join consecutive MP3 quote parts into one clean MP3 via FFmpeg."""
    if len(chunks) == 1:
        return chunks[0]
    ffmpeg_bin = resolve_ffmpeg_bin()
    with tempfile.TemporaryDirectory(prefix="vo_join_") as td:
        tmp = Path(td)
        cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
        labels: list[str] = []
        for idx, raw in enumerate(chunks):
            p = tmp / f"p_{idx}.mp3"
            p.write_bytes(raw)
            cmd.extend(["-i", str(p)])
            labels.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo[a{idx}]")
        concat_in = "".join(f"[a{idx}]" for idx in range(len(chunks)))
        filt = ";".join(labels) + f";{concat_in}concat=n={len(chunks)}:v=0:a=1[outa]"
        out_p = tmp / "joined.mp3"
        cmd.extend(["-filter_complex", filt, "-map", "[outa]", "-c:a", "libmp3lame", "-b:a", "192k", str(out_p)])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=25)
        if proc.returncode == 0 and out_p.is_file() and out_p.stat().st_size > 1024:
            return out_p.read_bytes()
    return chunks[0]


async def fetch_vo_quote_clip(
    specs: Sequence[VOQuerySpec],
    *,
    nadeshiko_api_key: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> VOQuoteClip | None:
    """Fetch (and optionally join multi-part) VO audio clips: Immersion Kit v2 -> Nadeshiko."""
    found: list[VOQuoteClip] = []
    for spec in specs:
        clip = await search_immersionkit_vo(spec, http_client=http_client)
        if clip is None and nadeshiko_api_key:
            clip = await search_nadeshiko_vo(spec, api_key=nadeshiko_api_key, http_client=http_client)
        if clip is not None:
            found.append(clip)
    if not found:
        return None
    if len(found) == 1:
        return found[0]
    joined_audio = _concat_mp3_bytes([c.audio_bytes for c in found])
    joined_ja = " … ".join(c.text_ja for c in found)
    return VOQuoteClip(
        audio_bytes=joined_audio,
        audio_ext=".mp3",
        source_label=found[0].source_label,
        text_ja=joined_ja,
        provider=found[0].provider,
        image_bytes=next((c.image_bytes for c in found if c.image_bytes), None),
        image_ext=found[0].image_ext,
        episode=found[0].episode,
        video_bytes=next((c.video_bytes for c in found if c.video_bytes), None),
        video_ext=found[0].video_ext,
    )
