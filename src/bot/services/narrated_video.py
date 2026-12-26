"""End-to-end narrated TikTok video generator: Gemini script -> ElevenLabs voice -> ASS karaoke -> MP4."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from bot.models.slide import Category, Slide
from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.anime_sources import (
    ANILIST_GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    _franchise_key,
    fetch_kitsu_poster_url,
)
from bot.services.elevenlabs_client import ElevenLabsClient
from bot.services.history_tracker import HistoryTracker
from bot.services.image_enhancer import enhance_image_bytes
from bot.services.subtitle_builder import build_tiktok_ass, escape_ass_filter_path
from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH, VideoBuildError, resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

_VIDEO_EXTS: Final[frozenset[str]] = frozenset({".mp4", ".mov", ".webm", ".mkv"})
_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_AUDIO_EXTS: Final[frozenset[str]] = frozenset({".mp3", ".wav", ".m4a", ".aac", ".ogg"})
_DEFAULT_CLIPS_DIR: Final[Path] = Path("assets/clips")
_DEFAULT_SONGS_DIR: Final[Path] = Path("data/songs")
_DEFAULT_MUSIC_VOLUME: Final[float] = 0.14  # ~ -17 dB under crisp narration
_TARGET_SHOT_SECONDS: Final[float] = 2.8

_VOICE_TOPIC_QUERY: Final[str] = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(type: ANIME, isAdult: false, sort: [POPULARITY_DESC], status_in: [FINISHED, RELEASING]) {
      title { english romaji }
      seasonYear
      averageScore
      description(asHtml: false)
      studios(isMain: true) { nodes { name } }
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
class NarratedVideoResult:
    """Generated vertical narrated MP4 plus script metadata."""

    mp4_path: Path
    title: str
    script_text: str
    duration_s: float
    voice_fallback_used: bool
    used_local_clips: bool
    music_name: str | None = None


def list_background_music(
    songs_dir: str | Path = _DEFAULT_SONGS_DIR,
    fallback_dir: str | Path = "assets/music",
) -> list[Path]:
    """List available background audio tracks in `data/songs/` (or fallback `assets/music/`)."""
    for folder in (Path(songs_dir), Path(fallback_dir)):
        if not folder.is_dir():
            continue
        tracks = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTS)
        if tracks:
            return tracks
    return []


def pick_background_music(
    songs_dir: str | Path = _DEFAULT_SONGS_DIR,
    fallback_dir: str | Path = "assets/music",
) -> Path | None:
    """Pick a background track from `data/songs/` (or fallback `assets/music/`)."""
    tracks = list_background_music(songs_dir=songs_dir, fallback_dir=fallback_dir)
    return random.choice(tracks) if tracks else None


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def find_local_clips(anime_hint: str, clips_dir: str | Path = _DEFAULT_CLIPS_DIR) -> list[Path]:
    """Find user-provided short anime video clips matching `anime_hint` (or generic root clips)."""
    root = Path(clips_dir)
    if not root.is_dir():
        return []
    slug = _slugify(anime_hint)
    matched: list[Path] = []
    if slug:
        for child in root.iterdir():
            if child.is_dir() and (_slugify(child.name) in slug or slug in _slugify(child.name)):
                matched.extend(
                    sorted(p for p in child.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTS)
                )
    if not matched:
        matched = sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTS)
    return matched


def _probe_audio_duration(audio_path: Path, fallback_s: float) -> float:
    """Measure exact MP3 duration via `ffprobe`, falling back to word alignment end time."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            try:
                val = float(proc.stdout.strip())
                if val > 0.5:
                    return val
            except ValueError:
                pass
    return max(2.0, fallback_s)


def _build_narrated_ffmpeg_cmd(
    ffmpeg_bin: str,
    visual_paths: Sequence[Path],
    audio_path: Path,
    ass_path: Path,
    output_path: Path,
    *,
    duration_s: float,
    music_path: Path | None = None,
    music_volume: float = _DEFAULT_MUSIC_VOLUME,
    fps: int = 30,
) -> list[str]:
    """Assemble fast-cut images/video clips + karaoke ASS subtitles + ElevenLabs voice (+ BGM)."""
    if not visual_paths:
        raise VideoBuildError("No visual assets provided for narrated video.")

    shot_target = max(1.8, min(_TARGET_SHOT_SECONDS, duration_s))
    needed_shots = max(1, int(round(duration_s / shot_target)))
    shot_list = [visual_paths[i % len(visual_paths)] for i in range(needed_shots)]
    shot_dur = duration_s / len(shot_list)
    frames_per_shot = max(1, int(round(shot_dur * fps)))

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for p in shot_list:
        if p.suffix.lower() in _VIDEO_EXTS:
            cmd.extend(["-stream_loop", "-1", "-t", f"{shot_dur:.3f}", "-i", str(p)])
        else:
            cmd.extend(["-i", str(p)])
    audio_idx = len(shot_list)
    cmd.extend(["-i", str(audio_path)])
    bgm_idx: int | None = None
    if music_path is not None:
        bgm_idx = audio_idx + 1
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filters: list[str] = []
    concat_labels: list[str] = []
    for idx, p in enumerate(shot_list):
        if p.suffix.lower() in _VIDEO_EXTS:
            filters.append(
                f"[{idx}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps={fps},setsar=1,format=yuv420p,"
                f"trim=duration={shot_dur:.3f},setpts=PTS-STARTPTS[v{idx}]"
            )
        else:
            z_expr = (
                f"1.0+0.075*(on/{frames_per_shot})"
                if idx % 2 == 0
                else f"1.075-0.075*(on/{frames_per_shot})"
            )
            filters.append(
                f"[{idx}:v]scale={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2},"
                f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={frames_per_shot}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={fps},"
                f"trim=end_frame={frames_per_shot},setpts=PTS-STARTPTS,"
                f"setsar=1,format=yuv420p[v{idx}]"
            )
        concat_labels.append(f"[v{idx}]")

    n = len(shot_list)
    ass_escaped = escape_ass_filter_path(ass_path)
    # 2. True per-frame animated vivid red progress bar strictly bounded to x=[74..974]
    #    via nested rgba overlay + dynamic karaoke ASS subtitles
    filters.append(
        f"{''.join(concat_labels)}concat=n={n}:v=1:a=0,"
        f"eq=brightness=-0.06:contrast=1.06,"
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
        # normalize=0 keeps narration at full crisp loudness while BGM sits cleanly at -17 dB
        filters.append(
            f"[{audio_idx}:a]volume=1.0[voice];"
            f"[{bgm_idx}:a]volume={music_volume:.2f},"
            f"afade=t=in:st=0:d=0.6,"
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


async def write_viral_voice_script(
    topic_title: str,
    context_text: str,
    generator: GeminiCarouselGenerator | None,
) -> str:
    """Write a punchy 20-30s French spoken TikTok voiceover script (~55-80 words)."""
    fallback = (
        f"Attends, tu connais vraiment l'histoire de {topic_title} ? "
        "Cette œuvre a marqué toute une génération de fans avec des scènes absolument cultes. "
        "Et toi, qu'est-ce qui t'a le plus marqué ? Dis-le moi en commentaire et abonne-toi !"
    )
    if generator is None:
        return fallback

    prompt = (
        "Tu es un créateur TikTok anime francophone ultra viral.\n"
        "Écris UN script de VOIX OFF en français naturel, parlé, rythmé (EXACTEMENT 55 à 80 mots, ~22 à 28 secondes).\n"
        f"Sujet : {topic_title}\n"
        f"Infos vraies disponibles : {context_text[:900]}\n\n"
        "Structure obligatoire :\n"
        "1. Hook immédiat hyper accrocheur dès les 3 premiers mots (ex: 'Attends...', 'Personne sait que...').\n"
        "2. Fait(s) vrai(s) surprenant(s) ou drôle(s), phrases courtes et percutantes. INTERDIT d'inventer.\n"
        "3. Question finale engageante + 'abonne-toi'.\n"
        "RÈGLES : texte brut parlé uniquement. Aucun emoji, aucun hashtag, aucun Markdown, aucune didascalie entre crochets. "
        "Écris les dates en chiffres avec le mois complet (ex : « 2 avril 2027 »). "
        "Ponctuation et accents français impeccables OBLIGATOIRES : conserve TOUS les accents "
        "(é, è, ê, à, ç, ô, î, œ) et TOUTES les apostrophes "
        "(c'est, l'anime, d'un, qu'il, n'est, jusqu'à), les virgules, les points et les ? / ! "
        "pour une lecture vocale naturelle."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    try:
        data = await generator._post_json(
            url,
            {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.65}},
            timeout=25.0,
        )
        raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        cleaned = " ".join(re.sub(r"[*_#\[\]]", "", raw).split())
        if len(cleaned.split()) >= 20:
            return cleaned[:700]
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Voice script generation fallback for %s: %s", topic_title, exc)
    return fallback


async def _fetch_topic_images_and_meta(
    *,
    history: HistoryTracker | None = None,
) -> tuple[str, str, list[bytes]]:
    tracker = history or HistoryTracker()
    async with httpx.AsyncClient(follow_redirects=True) as client:
        resp = await client.post(ANILIST_GRAPHQL_URL, json={"query": _VOICE_TOPIC_QUERY, "variables": {"perPage": 28}}, timeout=20.0)
        resp.raise_for_status()
        nodes = ((resp.json().get("data") or {}).get("Page") or {}).get("media") or []

    seen: set[str] = set()
    seeds: list[dict[str, object]] = []
    for entry in nodes:
        if not isinstance(entry, dict):
            continue
        titles = entry.get("title") or {}
        if not isinstance(titles, dict):
            continue
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        fkey = _franchise_key(title) or title.lower()
        if not title or fkey in seen:
            continue
        seen.add(fkey)
        seeds.append({"title": title, "entry": entry, "fkey": fkey})

    if not seeds:
        raise VideoBuildError("Impossible de récupérer un anime depuis AniList.")

    picked = tracker.pick_fresh(seeds, lambda s: str(s["fkey"]), bucket="voice_video", count=1)[0]
    title = str(picked["title"])
    entry = picked["entry"]
    assert isinstance(entry, dict)
    year = int(entry["seasonYear"]) if isinstance(entry.get("seasonYear"), int) else None
    desc = str(entry.get("description") or "").strip()
    studios_obj = entry.get("studios")
    studio_nodes = studios_obj.get("nodes") if isinstance(studios_obj, dict) else []
    studio = (
        str(studio_nodes[0]["name"]).strip()
        if isinstance(studio_nodes, list) and studio_nodes and isinstance(studio_nodes[0], dict) and studio_nodes[0].get("name")
        else ""
    )
    score = entry.get("averageScore")
    ctx = f"Anime : {title}. Année : {year or '?'}. Studio : {studio or '?'}. Note : {score or '?'}/100. Résumé : {desc[:550]}"

    urls: list[str] = []
    # Keep ONE main cover (prefer Kitsu HD over AniList duplicate), then distinct characters + banner
    kitsu = await fetch_kitsu_poster_url(title, year=year)
    if kitsu:
        urls.append(kitsu)
    else:
        cover = entry.get("coverImage")
        if isinstance(cover, dict):
            u = cover.get("extraLarge") or cover.get("large")
            if isinstance(u, str) and u.startswith("https://"):
                urls.append(u)
    chars = entry.get("characters")
    edges = chars.get("edges") if isinstance(chars, dict) else []
    if isinstance(edges, list):
        for e in edges:
            node = e.get("node") if isinstance(e, dict) else None
            img = node.get("image") if isinstance(node, dict) else None
            u = img.get("large") if isinstance(img, dict) else None
            if isinstance(u, str) and u.startswith("https://") and "/default." not in u.lower() and u not in urls:
                urls.append(u)
    banner = entry.get("bannerImage")
    if isinstance(banner, str) and banner.startswith("https://") and banner not in urls:
        urls.append(banner)

    raw_imgs: list[bytes] = []
    async with httpx.AsyncClient(
        follow_redirects=True,
        headers={"User-Agent": "AnimeCarouselBotIA/1.0"},
    ) as dl_client:
        for u in urls[:5]:
            try:
                r = await dl_client.get(u, timeout=15.0)
                if r.status_code == 200 and len(r.content) <= MAX_IMAGE_BYTES:
                    raw_imgs.append(r.content)
            except httpx.HTTPError:
                continue

    if not raw_imgs:
        raise VideoBuildError(f"Aucune image HD trouvée pour {title}.")
    hd_imgs: list[bytes] = []
    for raw in raw_imgs:
        hd, _ = await enhance_image_bytes(raw, mode="anime", min_width=1080)
        hd_imgs.append(hd)
    return title, ctx, hd_imgs


async def build_narrated_video(
    *,
    title: str,
    script_text: str,
    elevenlabs: ElevenLabsClient,
    visual_files: Sequence[Path] = (),
    visual_bytes: Sequence[bytes] = (),
    clips_dir: str | Path = _DEFAULT_CLIPS_DIR,
    songs_dir: str | Path = _DEFAULT_SONGS_DIR,
    music_path: Path | None = None,
    output_dir: str | Path = "data/videos",
    output_name: str | None = None,
    prefer_local_clips: bool = True,
) -> NarratedVideoResult:
    """Synthesize ElevenLabs voice, build ASS karaoke captions, mix BGM, and assemble 1080x1920 MP4."""
    speech = await elevenlabs.synthesize_with_timestamps(script_text)
    ffmpeg_bin = resolve_ffmpeg_bin()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / (output_name or f"voice_{uuid.uuid4().hex[:10]}.mp4")

    local_clips = find_local_clips(title, clips_dir) if prefer_local_clips else []
    used_clips = bool(local_clips)
    chosen_music = music_path if music_path is not None else pick_background_music(songs_dir)

    with tempfile.TemporaryDirectory(prefix="narrated_") as tmp_dir:
        tmp = Path(tmp_dir)
        audio_path = tmp / "voice.mp3"
        audio_path.write_bytes(speech.audio_bytes)

        duration_s = _probe_audio_duration(audio_path, speech.duration_s + 0.45)
        ass_path = tmp / "captions.ass"
        ass_path.write_text(build_tiktok_ass(speech.words), encoding="utf-8")

        shots: list[Path] = []
        if local_clips:
            shots.extend(local_clips)
        elif visual_files:
            shots.extend(p for p in visual_files if p.is_file() and p.suffix.lower() in _IMAGE_EXTS | _VIDEO_EXTS)
        if not shots and visual_bytes:
            for idx, raw in enumerate(visual_bytes):
                ip = tmp / f"shot_{idx}.png"
                ip.write_bytes(raw)
                shots.append(ip)
        if not shots:
            raise VideoBuildError("Aucun visuel ou clip vidéo disponible pour le montage.")

        cmd = _build_narrated_ffmpeg_cmd(
            ffmpeg_bin,
            shots,
            audio_path,
            ass_path,
            final_path,
            duration_s=duration_s,
            music_path=chosen_music,
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "FFmpeg error").strip()[:300]
            raise VideoBuildError(f"FFmpeg narrated video failed ({proc.returncode}): {detail}")

    return NarratedVideoResult(
        mp4_path=final_path,
        title=title,
        script_text=script_text,
        duration_s=duration_s,
        voice_fallback_used=speech.fallback_used,
        used_local_clips=used_clips,
        music_name=chosen_music.name if chosen_music is not None else None,
    )


async def generate_standalone_narrated_video(
    *,
    elevenlabs: ElevenLabsClient,
    generator: GeminiCarouselGenerator | None,
    output_dir: str | Path = "data/videos",
    clips_dir: str | Path = _DEFAULT_CLIPS_DIR,
) -> NarratedVideoResult:
    """Pick a fresh cult anime, write a viral FR script, synthesize voice + subtitles, render MP4."""
    title, ctx, hd_imgs = await _fetch_topic_images_and_meta()
    script = await write_viral_voice_script(title, ctx, generator)
    return await build_narrated_video(
        title=title,
        script_text=script,
        elevenlabs=elevenlabs,
        visual_bytes=hd_imgs,
        clips_dir=clips_dir,
        output_dir=output_dir,
    )


async def generate_carousel_narrated_video(
    slides: Sequence[Slide],
    category: Category,
    *,
    elevenlabs: ElevenLabsClient,
    generator: GeminiCarouselGenerator | None,
    output_dir: str | Path = "data/videos",
    clips_dir: str | Path = _DEFAULT_CLIPS_DIR,
) -> NarratedVideoResult:
    """Turn any existing carousel (Actus, Hommages, Film, Anecdote...) into a voiced subtitled MP4."""
    if not slides:
        raise VideoBuildError("Aucune slide disponible à narrer.")
    local_paths = [Path(s.media_url) for s in slides if s.media_url and Path(s.media_url).is_file()]
    if not local_paths:
        raise VideoBuildError("Aucune image locale trouvée pour ce carrousel.")
    summary = "\n".join(f"- {s.title}: {s.description[:180]}" for s in slides[:8])
    title = slides[0].title
    script = await write_viral_voice_script(
        title,
        f"Catégorie : {category.label}. Points :\n{summary}",
        generator,
    )
    return await build_narrated_video(
        title=title,
        script_text=script,
        elevenlabs=elevenlabs,
        visual_files=local_paths,
        clips_dir=clips_dir,
        output_dir=output_dir,
        prefer_local_clips=False,
    )
