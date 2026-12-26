"""Official trailer downloader & automatic best-moment muted clip extractor (yt-dlp + FFmpeg).

- Strictly validates 11-char YouTube IDs from AniList (`trailer { id site }`).
- Downloads video-only (no audio) MP4 <= 1080p using standard yt-dlp; never bypasses anti-bot/CAPTCHA gates.
- Scores sampled frames via motion energy (frame diff), saturation, detail stddev, and exposure balance
  to reject dark/white/flat logo cards and pick the 5 most dynamic non-overlapping moments.
- Extracts short muted vertical-ready clips (`-an`) and caches them in `data/videos/trailer_cache/<id>/`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PIL import Image, ImageChops, ImageStat

from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH, resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

_YT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{11}$")
_REJECT_TITLE_WORDS: Final[tuple[str, ...]] = (
    "reaction",
    "review",
    "explained",
    "breakdown",
    "amv",
    "edit",
    "opening",
    "ending",
    "ost",
    "music video",
    "episode",
    "full movie",
    "gameplay",
    "walkthrough",
    "eng sub",
    "en sub",
    "english sub",
    "english",
    "subtitled",
    "vostfr",
    "multi sub",
    "sub indo",
    "crunchyroll",
    "netflix",
    "muse asia",
    "ani-one",
    "india",
    "global",
    "- eng",
    "official - eng",
    "trailerworlds",
    "hanabi",
    "자막",
)
_SUBTITLED_MARKERS: Final[tuple[str, ...]] = (
    "eng sub",
    "en sub",
    "english sub",
    "subtitled",
    "vostfr",
    "multi sub",
    "sub indo",
    "crunchyroll",
    "netflix",
    "muse asia",
    "ani-one",
    "india",
    "global",
    "- eng",
    "official - eng",
    "trailerworlds",
    "자막",
)
_OFFICIAL_JP_CHANNELS: Final[tuple[str, ...]] = (
    "toho",
    "aniplex",
    "kadokawa",
    "mappa",
    "avex",
    "bandai",
    "ponycanyon",
    "pony canyon",
    "shochiku",
    "松竹",
    "shopro",
    "toei",
    "one piece official youtube",
    "nbcuniversal",
    "twin engine",
    "king amusement",
    "cloverworks",
    "ufotable",
    "madhouse",
    "ジャンプ",
    "チャンネル",
    "公式",
    "アニメ",
)
_CORE_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"the", "of", "and", "in", "to", "a", "an", "no", "season", "cour", "part", "movie", "arc", "tv", "2nd", "3rd", "4th"}
)
DEFAULT_TRAILER_CACHE_DIR: Final[Path] = Path("data/videos/trailer_cache")
_MAX_SAMPLE_FRAMES: Final[int] = 75
_DOWNLOAD_TIMEOUT_S: Final[float] = 60.0
_FFMPEG_TIMEOUT_S: Final[float] = 45.0


@dataclass(frozen=True, slots=True)
class FrameScore:
    """Visual energy & quality metrics for one sampled trailer second."""

    timestamp_s: float
    motion: float
    saturation: float
    detail: float
    luma: float

    @property
    def is_valid_scene(self) -> bool:
        """Reject near-black fades, white flashes, and flat single-color title cards."""
        return 26.0 <= self.luma <= 228.0 and self.detail >= 24.0


@dataclass(frozen=True, slots=True)
class CleanFrameScore:
    """Strict visual cleanliness score used to filter out black/white/text cards from full PVs."""

    timestamp_s: float
    motion: float
    saturation: float
    detail: float
    luma: float
    text_edge_ratio: float

    @property
    def is_clean(self) -> bool:
        """True for well-exposed (including moody action), detailed anime frames without title cards."""
        return (
            24.0 <= self.luma <= 218.0
            and self.detail >= 24.0
            and self.saturation >= 24.0
            and self.text_edge_ratio <= 0.025
        )


def is_valid_youtube_id(raw_id: str | None) -> bool:
    """Return True iff `raw_id` is a strict 11-character YouTube video ID."""
    return bool(raw_id and _YT_ID_RE.match(raw_id.strip()))


def score_frame_metrics(frame_rgb: Image.Image, prev_rgb: Image.Image | None, timestamp_s: float) -> FrameScore:
    """Compute motion energy, saturation, detail stddev, and brightness for a thumbnail frame."""
    luma_stats = ImageStat.Stat(frame_rgb.convert("L"))
    luma = float(luma_stats.mean[0])
    detail = float(luma_stats.stddev[0])
    sat_stats = ImageStat.Stat(frame_rgb.convert("HSV"))
    saturation = float(sat_stats.mean[1])
    if prev_rgb is not None and prev_rgb.size == frame_rgb.size:
        diff = ImageChops.difference(frame_rgb, prev_rgb)
        motion = float(sum(ImageStat.Stat(diff).mean) / 3.0)
    else:
        motion = 0.0
    return FrameScore(
        timestamp_s=timestamp_s,
        motion=motion,
        saturation=saturation,
        detail=detail,
        luma=luma,
    )


def select_best_timestamps(
    scores: Sequence[FrameScore],
    *,
    count: int = 5,
    min_gap_s: float = 4.2,
) -> list[float]:
    """Pick up to `count` top-scoring, non-overlapping dynamic moments, ordered chronologically."""
    valid = [s for s in scores if s.is_valid_scene]
    pool = valid if len(valid) >= min(count, len(scores)) else list(scores)
    if not pool:
        return []

    max_motion = max((s.motion for s in pool), default=1.0) or 1.0
    max_sat = max((s.saturation for s in pool), default=1.0) or 1.0
    max_detail = max((s.detail for s in pool), default=1.0) or 1.0

    ranked = sorted(
        pool,
        key=lambda s: (
            (0.60 * (s.motion / max_motion))
            + (0.25 * (s.saturation / max_sat))
            + (0.15 * (s.detail / max_detail))
            + (0.0 if s.is_valid_scene else -1.0)
        ),
        reverse=True,
    )

    chosen: list[float] = []
    for cand in ranked:
        if all(abs(cand.timestamp_s - existing) >= min_gap_s for existing in chosen):
            chosen.append(cand.timestamp_s)
            if len(chosen) >= count:
                break
    return sorted(chosen)


def _probe_video_duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return 0.0
    try:
        return max(0.0, float(proc.stdout.strip()))
    except ValueError:
        return 0.0


def _analyze_trailer_sync(ffmpeg_bin: str, video_path: Path, *, shot_count: int) -> list[float]:
    duration = _probe_video_duration(video_path)
    if duration <= 4.0:
        return [0.0] if duration > 1.0 else []

    # Skip intro publisher logo & closing Japanese title/date card (~last 28% on anime teasers)
    start_s = min(duration * 0.20, max(4.0, duration * 0.10))
    end_s = max(start_s + 4.0, min(duration - 5.0, duration * 0.72))
    span = max(1.0, end_s - start_s)
    fps = min(1.0, _MAX_SAMPLE_FRAMES / span)
    sample_step = 1.0 / max(0.1, fps)

    with tempfile.TemporaryDirectory(prefix="tr_scan_") as td:
        tmp = Path(td)
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start_s:.2f}",
                "-t",
                f"{span:.2f}",
                "-i",
                str(video_path),
                "-vf",
                f"fps={fps:.4f},scale=160:90",
                "-q:v",
                "5",
                str(tmp / "f_%04d.jpg"),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=_FFMPEG_TIMEOUT_S,
        )
        if proc.returncode != 0:
            return []

        frames = sorted(tmp.glob("f_*.jpg"))
        scores: list[FrameScore] = []
        prev_rgb: Image.Image | None = None
        for idx, fp in enumerate(frames):
            try:
                with Image.open(fp) as raw:
                    rgb = raw.convert("RGB")
                    scores.append(score_frame_metrics(rgb, prev_rgb, start_s + idx * sample_step))
                    prev_rgb = rgb.copy()
            except OSError:
                continue

    min_gap = max(4.2, span / max(shot_count + 1, 2))
    picked = select_best_timestamps(scores, count=shot_count, min_gap_s=min_gap)
    # Center the extracted ~3.8s clip nicely around each high-energy peak
    return [max(0.0, min(max(0.0, duration - 4.0), ts - 1.2)) for ts in picked]


def _extract_shots_sync(
    ffmpeg_bin: str,
    video_path: Path,
    timestamps: Sequence[float],
    out_dir: Path,
    *,
    shot_duration_s: float = 3.8,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    for idx, ts in enumerate(timestamps):
        dest = out_dir / f"shot_{idx}.mp4"
        # Always -an (100% muted) and vertical-cropped to 1080x1920 @ 30fps
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{ts:.2f}",
                "-t",
                f"{shot_duration_s:.2f}",
                "-i",
                str(video_path),
                "-an",
                "-vf",
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps=30,setsar=1,format=yuv420p",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-movflags",
                "+faststart",
                str(dest),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=_FFMPEG_TIMEOUT_S,
        )
        if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 1024:
            extracted.append(dest)
    return extracted


def _download_and_extract_sync(
    trailer_id: str,
    cache_dir: Path,
    *,
    shot_count: int,
    shot_duration_s: float,
) -> list[Path]:
    out_dir = cache_dir / trailer_id
    if out_dir.is_dir():
        cached = sorted(p for p in out_dir.glob("shot_*.mp4") if p.is_file() and p.stat().st_size > 1024)
        if len(cached) >= min(3, shot_count):
            return cached[:shot_count]

    ffmpeg_bin = resolve_ffmpeg_bin()
    url = f"https://www.youtube.com/watch?v={trailer_id}"
    with tempfile.TemporaryDirectory(prefix="tr_dl_") as td:
        tmp_out = Path(td) / "trailer.mp4"
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--no-warnings",
            "--socket-timeout",
            "15",
            "--retries",
            "2",
            "--format",
            "bestvideo[ext=mp4][height<=1080]/best[ext=mp4][height<=1080]/best[height<=720]",
            "-o",
            str(tmp_out),
            url,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=_DOWNLOAD_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Trailer download unavailable for %s: %s", trailer_id, exc)
            return []

        if proc.returncode != 0 or not tmp_out.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            short_msg = detail[-1][:180] if detail else f"exit {proc.returncode}"
            logger.warning("Trailer download skipped for %s: %s", trailer_id, short_msg)
            return []

        try:
            timestamps = _analyze_trailer_sync(ffmpeg_bin, tmp_out, shot_count=shot_count)
            if not timestamps:
                return []
            return _extract_shots_sync(
                ffmpeg_bin,
                tmp_out,
                timestamps,
                out_dir,
                shot_duration_s=shot_duration_s,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Trailer analysis/extraction failed for %s: %s", trailer_id, exc)
            return []


async def extract_best_trailer_clips(
    trailer_id: str | None,
    *,
    trailer_site: str | None = "youtube",
    cache_dir: str | Path = DEFAULT_TRAILER_CACHE_DIR,
    shot_count: int = 5,
    shot_duration_s: float = 3.8,
) -> list[Path]:
    """Download an official YouTube trailer (no audio) and extract the best muted short clips.

    Returns an empty list on any block/error/unsupported host so callers gracefully fall back
    to official HD key visuals.
    """
    if (trailer_site or "").lower() != "youtube" or not is_valid_youtube_id(trailer_id):
        return []
    assert trailer_id is not None
    return await asyncio.to_thread(
        _download_and_extract_sync,
        trailer_id.strip(),
        Path(cache_dir),
        shot_count=shot_count,
        shot_duration_s=shot_duration_s,
    )


def _download_full_muted_sync(
    trailer_id: str,
    cache_dir: Path,
    *,
    max_duration_s: float = 90.0,
) -> Path | None:
    out_dir = cache_dir / trailer_id
    dest = out_dir / "full_muted.mp4"
    if dest.is_file() and dest.stat().st_size > 10_240:
        return dest

    ffmpeg_bin = resolve_ffmpeg_bin()
    url = f"https://www.youtube.com/watch?v={trailer_id}"
    with tempfile.TemporaryDirectory(prefix="tr_full_") as td:
        tmp_out = Path(td) / "trailer.mp4"
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--no-warnings",
            "--socket-timeout",
            "15",
            "--retries",
            "2",
            "--format",
            "bestvideo[ext=mp4][height<=1080]/best[ext=mp4][height<=1080]/best[height<=720]",
            "-o",
            str(tmp_out),
            url,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=_DOWNLOAD_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Full trailer download unavailable for %s: %s", trailer_id, exc)
            return None

        if proc.returncode != 0 or not tmp_out.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            short_msg = detail[-1][:180] if detail else f"exit {proc.returncode}"
            logger.warning("Full trailer download skipped for %s: %s", trailer_id, short_msg)
            return None

        duration = _probe_video_duration(tmp_out)
        # Trim very brief leading studio logo only on longer trailers (> 35s)
        start_s = 3.5 if duration > 35.0 else 0.0
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            ff = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{start_s:.2f}",
                    "-t",
                    f"{max_duration_s:.2f}",
                    "-i",
                    str(tmp_out),
                    "-an",
                    "-vf",
                    f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                    f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps=30,setsar=1,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "19",
                    "-movflags",
                    "+faststart",
                    str(dest),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=_FFMPEG_TIMEOUT_S * 2,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Full trailer transcode failed for %s: %s", trailer_id, exc)
            return None

        if ff.returncode == 0 and dest.is_file() and dest.stat().st_size > 10_240:
            return dest
        return None


async def fetch_full_muted_trailer(
    trailer_id: str | None,
    *,
    trailer_site: str | None = "youtube",
    cache_dir: str | Path = DEFAULT_TRAILER_CACHE_DIR,
    max_duration_s: float = 90.0,
) -> Path | None:
    """Download an official YouTube trailer continuously (100% muted, 1080x1920@30fps, cached).

    Returns `None` on any block/error/unsupported host so callers fall back to HD key visuals.
    """
    if (trailer_site or "").lower() != "youtube" or not is_valid_youtube_id(trailer_id):
        return None
    assert trailer_id is not None
    return await asyncio.to_thread(
        _download_full_muted_sync,
        trailer_id.strip(),
        Path(cache_dir),
        max_duration_s=max_duration_s,
    )


def is_subtitled_upload(channel: str, title: str) -> bool:
    """Return True if metadata indicates a Global/Crunchyroll/fan-subtitled upload."""
    combined = f"{channel} {title}".lower()
    if any(m in combined for m in _SUBTITLED_MARKERS):
        return True
    return bool(re.search(r"\b(?:eng|fr|vf|es|pt)\s*sub\b|\bmuse\b", combined))


def _probe_youtube_meta_sync(trailer_id: str) -> tuple[float, str, str] | None:
    """Quickly fetch `(duration_s, channel, title)` for one YouTube ID without downloading video."""
    url = f"https://www.youtube.com/watch?v={trailer_id}"
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "--skip-download",
                "--socket-timeout",
                "10",
                "--print",
                "%(duration)s\t%(channel)s\t%(title)s",
                url,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=18.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    line = proc.stdout.strip().splitlines()[0]
    parts = line.split("\t", 2)
    if len(parts) != 3:
        return None
    try:
        dur = float(parts[0].strip())
    except ValueError:
        return None
    return (dur, parts[1].strip(), parts[2].strip())


async def probe_youtube_metadata(
    trailer_id: str | None,
    *,
    trailer_site: str | None = "youtube",
) -> tuple[float, str, str] | None:
    """Return `(duration_s, channel, title)` for an official YouTube trailer ID."""
    if (trailer_site or "").lower() != "youtube" or not is_valid_youtube_id(trailer_id):
        return None
    assert trailer_id is not None
    return await asyncio.to_thread(_probe_youtube_meta_sync, trailer_id.strip())


def pick_longer_trailer_candidate(
    rows: Sequence[tuple[str, float, str] | tuple[str, float, str, str]],
    anime_title: str,
    *,
    native_title: str | None = None,
    exclude_id: str | None = None,
    min_duration_s: float = 28.0,
    max_duration_s: float = 300.0,
) -> str | None:
    """Pick the best clean (no English subs) official trailer ID from yt-dlp rows.

    Accepts `(id, duration_s, title)` or `(id, duration_s, channel, title)`.
    """
    raw_tokens = re.findall(r"[a-z0-9]+", anime_title.lower())
    core_tokens = [t for t in raw_tokens if len(t) >= 3 and t not in _CORE_STOPWORDS]
    if not core_tokens:
        core_tokens = [t for t in raw_tokens if len(t) >= 2]
    req_matches = min(2, len(core_tokens))

    # Extract clean Japanese core phrase (before season/cour markers) for matching raw JP PVs
    jp_core = ""
    if native_title:
        jp_clean = re.sub(r"第\s*\d+\s*(?:期|クール|部|章)|(?:シーズン|パート)\s*\d+", "", native_title)
        jp_clean = re.sub(r"[『』「」【】()（）・:\-\s]+", "", jp_clean).strip()
        if len(jp_clean) >= 3:
            jp_core = jp_clean

    scored: list[tuple[int, float, str]] = []
    for row in rows:
        if len(row) == 4:
            vid, dur, channel, title = row
        else:
            vid, dur, title = row
            channel = ""
        if not is_valid_youtube_id(vid) or (exclude_id and vid == exclude_id):
            continue
        if dur < min_duration_s or dur > max_duration_s:
            continue
        tl = title.lower()
        cl = channel.lower()
        combined = f"{cl} {tl}"
        if any(bad in combined for bad in _REJECT_TITLE_WORDS):
            continue
        if re.search(r"\b(?:eng|fr|vf|es|pt)\s*sub\b|\bmuse\b", combined):
            continue

        title_compact = re.sub(r"[『』「」【】()（）・:\-\s]+", "", title)
        jp_match = bool(jp_core and jp_core in title_compact)
        en_hits = sum(1 for tok in core_tokens if tok in tl)
        if not jp_match and en_hits < req_matches:
            continue

        score = (24 if jp_match else 0) + (en_hits * 10)
        # Prefer the matching season PV (e.g. 第3期 / Season 3) over Season 1 PVs
        jp_season = re.search(r"第\s*(\d+)\s*期", native_title) if native_title else None
        if jp_season and re.search(rf"第\s*{jp_season.group(1)}\s*期", title):
            score += 16
        en_season = re.search(r"\b(?:season|s)\s*(\d+)\b|\b(\d+)(?:nd|rd|th)\s+season\b", anime_title.lower())
        if en_season:
            sn = en_season.group(1) or en_season.group(2)
            if sn and (re.search(rf"\b(?:season|s)\s*{sn}\b", tl) or re.search(rf"第\s*{sn}\s*期", title)):
                score += 16
        if any(ch in cl for ch in _OFFICIAL_JP_CHANNELS):
            score += 32
        elif channel:
            # Strongly deprioritize third-party repost channels (e.g. TrailerWorlds TV)
            score -= 22
        if "本pv" in tl:
            score += 14
        elif "pv" in tl or "予告" in title:
            score += 8
        if "official" in tl:
            score += 6
        if "trailer" in tl:
            score += 5
        if "main" in tl or "第2弾" in title or "第1弾" in title:
            score += 4
        if "movie" in tl and "movie" not in anime_title.lower() and "film" not in anime_title.lower():
            score -= 12
        if "劇場版" in title and "movie" not in anime_title.lower() and "film" not in anime_title.lower():
            score -= 12
        scored.append((score, -abs(dur - 90.0), vid))
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][2]


def _run_ytsearch_rows(query: str) -> list[tuple[str, float, str, str]]:
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "--flat-playlist",
                "--socket-timeout",
                "12",
                "--print",
                "%(id)s\t%(duration)s\t%(channel)s\t%(title)s",
                query,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=25.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Longer trailer search skipped for %s: %s", query, exc)
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    rows: list[tuple[str, float, str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        vid, dur_raw, channel, title = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        try:
            dur = float(dur_raw)
        except ValueError:
            continue
        rows.append((vid, dur, channel, title))
    return rows


def _search_longer_trailer_id_sync(
    anime_title: str,
    *,
    native_title: str | None,
    exclude_id: str | None,
    min_duration_s: float,
) -> str | None:
    # Strip "Cour N" / "Part N" so YouTube returns the full Season official PV instead of a 15s CM
    base_title = re.sub(r"\b(?:cour|part)\s+\d+\b", "", anime_title, flags=re.IGNORECASE)
    base_title = " ".join(base_title.split()).strip() or anime_title

    queries: list[str] = []
    if native_title:
        clean_native = re.sub(r"第\s*\d+\s*クール", "", native_title).strip()
        if clean_native:
            queries.append(f"ytsearch8:{clean_native} PV")
            queries.append(f"ytsearch8:{clean_native} 本PV")
    queries.append(f"ytsearch6:{base_title} official PV")
    queries.append(f"ytsearch6:{base_title} official trailer")

    for q in queries:
        rows = _run_ytsearch_rows(q)
        vid = pick_longer_trailer_candidate(
            rows,
            base_title,
            native_title=native_title,
            exclude_id=exclude_id,
            min_duration_s=min_duration_s,
        )
        if vid:
            return vid
    return None


async def fetch_longer_official_trailer(
    anime_title: str,
    *,
    native_title: str | None = None,
    exclude_id: str | None = None,
    min_duration_s: float = 28.0,
    cache_dir: str | Path = DEFAULT_TRAILER_CACHE_DIR,
    max_duration_s: float = 90.0,
) -> Path | None:
    """Find & download a clean (>= 28s, no English subs) official muted PV/trailer."""
    vid = await asyncio.to_thread(
        _search_longer_trailer_id_sync,
        anime_title,
        native_title=native_title,
        exclude_id=exclude_id,
        min_duration_s=min_duration_s,
    )
    if not vid:
        return None
    logger.info("Found longer clean official trailer %s for %s", vid, anime_title)
    return await fetch_full_muted_trailer(vid, trailer_site="youtube", cache_dir=cache_dir, max_duration_s=max_duration_s)


def probe_clip_duration(path: Path) -> float:
    """Return local MP4 duration in seconds (0.0 if unavailable)."""
    return _probe_video_duration(path)


def score_clean_frame(frame_rgb: Image.Image, prev_rgb: Image.Image | None, timestamp_s: float) -> CleanFrameScore:
    """Score a thumbnail frame for cleanliness (no black/white flashes, no sharp centered text cards)."""
    base = score_frame_metrics(frame_rgb, prev_rgb, timestamp_s)
    gray = frame_rgb.convert("L")
    w, h = gray.size
    px = gray.load()
    # Count crisp bright stroke transitions across the main & lower bands (20%..90% height)
    y0, y1 = int(h * 0.20), int(h * 0.90)
    total = max(1, (y1 - y0) * max(1, w - 2))
    hits = 0
    if px is not None:
        for y in range(y0, y1):
            for x in range(2, w):
                cur = int(px[x, y])  # type: ignore[arg-type]
                prv = int(px[x - 2, y])  # type: ignore[arg-type]
                if (cur > 195 and cur - prv > 80) or (prv > 195 and prv - cur > 80):
                    hits += 1
    return CleanFrameScore(
        timestamp_s=timestamp_s,
        motion=base.motion,
        saturation=base.saturation,
        detail=base.detail,
        luma=base.luma,
        text_edge_ratio=hits / total,
    )


def select_clean_windows(
    scores: Sequence[CleanFrameScore],
    *,
    window_s: int = 3,
    target_windows: int = 9,
    sample_step_s: float = 1.0,
) -> list[tuple[float, float]]:
    """Select distinct, non-overlapping clean `(start_s, duration_s)` windows, ordered chronologically."""
    n = len(scores)
    win_len = max(2, int(round(window_s / max(0.25, sample_step_s))))
    if n < win_len:
        return []

    candidates: list[tuple[float, int, float, float]] = []
    for i in range(0, n - win_len + 1):
        grp = scores[i : i + win_len]
        clean_ratio = sum(1 for f in grp if f.is_clean) / win_len
        if clean_ratio < 1.0:
            # Skip any window touching a black screen, white flash, flat fog, or title card
            continue
        avg_motion = sum(f.motion for f in grp) / win_len
        avg_sat = sum(f.saturation for f in grp) / win_len
        avg_detail = sum(f.detail for f in grp) / win_len
        avg_text = sum(f.text_edge_ratio for f in grp) / win_len
        # Strongly favor crisp colorful moving anime shots with zero title edges
        quality = (0.45 * avg_motion) + (0.30 * avg_sat) + (0.25 * avg_detail) - (600.0 * avg_text)
        candidates.append((quality, i, grp[0].timestamp_s, float(window_s)))

    # Fallback: relax only if strict pass yielded too few shots (< 4)
    if len(candidates) < min(4, target_windows):
        seen_idx = {c[1] for c in candidates}
        for i in range(0, n - win_len + 1):
            if i in seen_idx:
                continue
            grp = scores[i : i + win_len]
            if any(f.luma < 24.0 or f.luma > 228.0 or f.detail < 20.0 for f in grp):
                continue
            avg_text = sum(f.text_edge_ratio for f in grp) / win_len
            avg_sat = sum(f.saturation for f in grp) / win_len
            avg_motion = sum(f.motion for f in grp) / win_len
            quality = (0.40 * avg_motion) + (0.25 * avg_sat) - (900.0 * avg_text) - 50.0
            candidates.append((quality, i, grp[0].timestamp_s, float(window_s)))

    candidates.sort(key=lambda c: c[0], reverse=True)
    chosen: list[tuple[int, float, float]] = []
    min_gap_idx = win_len
    for _, idx, start_s, dur_s in candidates:
        if all(abs(idx - existing_idx) >= min_gap_idx for existing_idx, _, _ in chosen):
            chosen.append((idx, start_s, dur_s))
            if len(chosen) >= target_windows:
                break
    chosen.sort(key=lambda c: c[1])
    return [(round(s, 2), round(d, 2)) for _, s, d in chosen]


def _build_clean_reel_sync(
    video_path: Path,
    *,
    target_duration_s: float = 28.0,
    window_s: float = 3.0,
) -> Path:
    """Create a cached `clean_reel.mp4` beside `video_path` with only clean non-overlapping scenes."""
    dest = video_path.parent / "clean_reel.mp4"
    if dest.is_file() and dest.stat().st_size > 10_240:
        if _probe_video_duration(dest) >= min(20.0, target_duration_s - 4.0):
            return dest

    duration = _probe_video_duration(video_path)
    if duration < target_duration_s + 6.0:
        return video_path

    ffmpeg_bin = resolve_ffmpeg_bin()
    # Trim the very first 1.5s & last 4s (studio bumper / closing release card) when scanning
    scan_start = 1.5
    scan_span = max(8.0, duration - 5.5)
    sample_fps = 1.0
    if scan_span > 110.0:
        sample_fps = 110.0 / scan_span
    step_s = 1.0 / sample_fps

    with tempfile.TemporaryDirectory(prefix="tr_clean_") as td:
        tmp = Path(td)
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{scan_start:.2f}",
                "-t",
                f"{scan_span:.2f}",
                "-i",
                str(video_path),
                "-vf",
                f"fps={sample_fps:.4f},scale=160:90",
                "-q:v",
                "5",
                str(tmp / "c_%04d.jpg"),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=_FFMPEG_TIMEOUT_S,
        )
        if proc.returncode != 0:
            return video_path

        frames = sorted(tmp.glob("c_*.jpg"))
        scores: list[CleanFrameScore] = []
        prev_rgb: Image.Image | None = None
        for idx, fp in enumerate(frames):
            try:
                with Image.open(fp) as raw:
                    rgb = raw.convert("RGB")
                    scores.append(score_clean_frame(rgb, prev_rgb, scan_start + idx * step_s))
                    prev_rgb = rgb.copy()
            except OSError:
                continue

    need_windows = max(4, int((target_duration_s + window_s - 0.1) // window_s))
    windows = select_clean_windows(scores, window_s=int(round(window_s)), target_windows=need_windows, sample_step_s=step_s)
    if len(windows) < 3:
        return video_path

    # Extract & concatenate the clean windows into a single seamless muted MP4
    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    filter_parts: list[str] = []
    labels: list[str] = []
    for idx, (st, dur) in enumerate(windows):
        cmd.extend(["-ss", f"{st:.2f}", "-t", f"{dur:.2f}", "-i", str(video_path)])
        frames_n = max(1, int(round(dur * 30)))
        filter_parts.append(
            f"[{idx}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps=30,setsar=1,"
            f"trim=end_frame={frames_n},setpts=PTS-STARTPTS[w{idx}]"
        )
        labels.append(f"[w{idx}]")
    filter_parts.append(f"{''.join(labels)}concat=n={len(windows)}:v=1:a=0,format=yuv420p[outv]")
    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[outv]",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-movflags",
            "+faststart",
            str(dest),
        ]
    )
    try:
        ff = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=_FFMPEG_TIMEOUT_S * 2)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Clean trailer reel build failed for %s: %s", video_path.name, exc)
        return video_path

    if ff.returncode == 0 and dest.is_file() and dest.stat().st_size > 10_240:
        logger.info("Built clean reel (%d shots, %.1fs) from %s", len(windows), _probe_video_duration(dest), video_path.name)
        return dest
    return video_path


async def ensure_clean_trailer_reel(
    video_path: Path,
    *,
    target_duration_s: float = 28.0,
    window_s: float = 3.0,
) -> Path:
    """Build or reuse a clean (no black screens, no white flashes, no text cards) muted reel."""
    return await asyncio.to_thread(
        _build_clean_reel_sync,
        video_path,
        target_duration_s=target_duration_s,
        window_s=window_s,
    )
