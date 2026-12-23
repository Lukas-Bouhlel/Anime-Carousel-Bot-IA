"""FFmpeg carousel-to-MP4 (1080x1920 H.264 9:16) video builder for TikTok."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

VIDEO_WIDTH: Final[int] = 1080
VIDEO_HEIGHT: Final[int] = 1920
_AUDIO_EXTS: Final[frozenset[str]] = frozenset({".mp3", ".wav", ".m4a", ".aac", ".ogg"})


class VideoBuildError(RuntimeError):
    """Raised when FFmpeg is unavailable or video rendering fails."""


def resolve_ffmpeg_bin() -> str:
    """Locate `ffmpeg` binary on PATH or via optional `imageio-ffmpeg`."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except ImportError:
        pass
    raise VideoBuildError(
        "FFmpeg n'est pas installé. Lance `winget install Gyan.FFmpeg` puis redémarre le terminal."
    )


def list_music_tracks(music_dir: str | Path = "assets/music") -> list[Path]:
    """List available royalty-free audio files in `music_dir`."""
    folder = Path(music_dir)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTS)


_ANIME_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "one piece": ("one piece", "onepiece"),
    "attack on titan": ("attack on titan", "shingeki", "aot", "snk"),
    "tokyo ghoul": ("tokyo ghoul", "unravel"),
    "frieren": ("frieren", "sousou no frieren"),
    "naruto": ("naruto", "shippuden"),
    "jujutsu kaisen": ("jujutsu kaisen", "jjk"),
    "demon slayer": ("demon slayer", "kimetsu"),
    "solo leveling": ("solo leveling",),
}


def _normalize_text(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def match_anime_music(
    anime_hint: str | None,
    music_dir: str | Path = "assets/music",
) -> Path | None:
    """Pick the best matching anime piano cover track from `music_dir` for the #1 slide."""
    tracks = list_music_tracks(music_dir)
    if not tracks:
        return None
    if not anime_hint or not anime_hint.strip():
        return tracks[0]

    hint_norm = _normalize_text(anime_hint)
    best_score = 0
    best_track: Path | None = None

    for track in tracks:
        stem_norm = _normalize_text(track.stem)
        score = 0
        # 1. Alias matching (e.g. "Attack on Titan" <-> "snk_piano.mp3", "unravel" <-> "Tokyo Ghoul")
        for aliases in _ANIME_ALIASES.values():
            if any(a in hint_norm for a in aliases) and any(a in stem_norm for a in aliases):
                score += 10
        # 2. Direct token overlap (ignore generic words like "piano", "cover", "ost")
        ignore = {"piano", "cover", "ost", "theme", "music", "audio", "mp3", "ver", "version", "slow"}
        stem_tokens = {t for t in stem_norm.split() if len(t) >= 3 and t not in ignore}
        hint_tokens = {t for t in hint_norm.split() if len(t) >= 3}
        score += len(stem_tokens & hint_tokens) * 3

        if score > best_score:
            best_score = score
            best_track = track

    return best_track if best_track is not None else tracks[0]


def build_ffmpeg_command(
    ffmpeg_bin: str,
    slide_paths: Sequence[Path],
    output_path: Path,
    *,
    music_path: Path | None = None,
    seconds_per_slide: float = 3.5,
    fps: int = 30,
) -> list[str]:
    """Build a deterministic FFmpeg command producing a TikTok-ready 1080x1920 MP4."""
    if not slide_paths:
        raise VideoBuildError("At least one slide image is required to build a video.")
    if seconds_per_slide <= 0:
        raise VideoBuildError("seconds_per_slide must be positive.")

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for slide in slide_paths:
        cmd.extend(["-loop", "1", "-t", f"{seconds_per_slide:.2f}", "-i", str(slide)])

    if music_path is not None:
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for idx in range(len(slide_paths)):
        filter_parts.append(
            f"[{idx}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,fps={fps},format=yuv420p[v{idx}]"
        )
        concat_inputs.append(f"[v{idx}]")

    n = len(slide_paths)
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=0[vout]")
    total_duration = seconds_per_slide * n

    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[vout]"])

    if music_path is not None:
        audio_idx = n
        fade_start = max(0.0, total_duration - 1.5)
        cmd.extend(
            [
                "-map",
                f"{audio_idx}:a",
                "-af",
                f"afade=t=out:st={fade_start:.2f}:d=1.5",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
            ]
        )
    else:
        cmd.append("-an")

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-t",
            f"{total_duration:.2f}",
            str(output_path),
        ]
    )
    return cmd


class CarouselVideoBuilder:
    """Assembles rendered carousel PNG slides into a 9:16 MP4 video via FFmpeg."""

    def __init__(
        self,
        *,
        output_dir: str | Path = "data/videos",
        music_dir: str | Path = "assets/music",
        ffmpeg_bin: str | None = None,
    ) -> None:
        self._output_dir = Path(output_dir)
        self._music_dir = Path(music_dir)
        self._ffmpeg_bin = ffmpeg_bin

    def pick_default_music(self) -> Path | None:
        """Return the first anime piano track in `music_dir`, or None for silent MP4."""
        tracks = list_music_tracks(self._music_dir)
        return tracks[0] if tracks else None

    def pick_music_for_anime(self, anime_hint: str | None) -> Path | None:
        """Select the anime piano cover matching the top slide (with graceful fallback)."""
        return match_anime_music(anime_hint, self._music_dir)

    async def build_mp4(
        self,
        slide_paths: Sequence[str | Path],
        *,
        music_path: str | Path | None = None,
        seconds_per_slide: float = 3.5,
        fps: int = 30,
        output_name: str | None = None,
    ) -> Path:
        """Render slide images (+ optional music) into an MP4 file asynchronously."""
        resolved_slides = [Path(p) for p in slide_paths]
        missing = [str(p) for p in resolved_slides if not p.is_file()]
        if missing:
            raise VideoBuildError(f"Missing slide file(s): {', '.join(missing)}")

        resolved_music: Path | None = None
        if music_path is not None:
            candidate = Path(music_path)
            if not candidate.is_file():
                raise VideoBuildError(f"Music file not found: {candidate}")
            resolved_music = candidate

        ffmpeg_bin = self._ffmpeg_bin or resolve_ffmpeg_bin()
        self._output_dir.mkdir(parents=True, exist_ok=True)
        filename = output_name or f"carousel_{uuid.uuid4().hex}.mp4"
        output_path = self._output_dir / filename

        cmd = build_ffmpeg_command(
            ffmpeg_bin,
            resolved_slides,
            output_path,
            music_path=resolved_music,
            seconds_per_slide=seconds_per_slide,
            fps=fps,
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "Unknown FFmpeg error").strip()
            raise VideoBuildError(f"FFmpeg failed ({proc.returncode}): {err}")
        return output_path
