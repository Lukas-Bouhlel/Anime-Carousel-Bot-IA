"""Automatic BPM, beat-drop, and energetic-window analyzer for background music (pure stdlib + FFmpeg)."""

from __future__ import annotations

import array
import logging
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from bot.services.video_builder import resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

_SAMPLE_RATE: Final[int] = 11_025
_HOPS_PER_SEC: Final[int] = 50  # 20 ms hop
_HOP_SAMPLES: Final[int] = _SAMPLE_RATE // _HOPS_PER_SEC
# Explicit user-preferred entry points (seconds) for specific tracks in data/songs/
_TRACK_START_OVERRIDES_S: Final[dict[str, float]] = {
    "musique_3.mp3": 80.0,  # 1min20s
}


@dataclass(frozen=True, slots=True)
class MusicAnalysis:
    """Detected rhythm & best-segment alignment metadata for a music track."""

    track_duration_s: float
    start_s: float
    bpm: float
    beat_s: float
    drop_offset_s: float | None = None


def _estimate_bpm(flux: list[float]) -> float:
    """Estimate dominant tempo in [75..175] BPM via weighted onset-flux autocorrelation."""
    n = len(flux)
    if n < _HOPS_PER_SEC * 4:
        return 120.0
    mean_f = sum(flux) / n
    centered = [x - mean_f for x in flux]
    best_bpm = 120.0
    best_score = -1.0
    for bpm in range(75, 176):
        lag = int(round(60.0 / bpm * _HOPS_PER_SEC))
        if lag <= 0 or lag >= n // 2:
            continue
        score = sum(centered[i] * centered[i + lag] for i in range(0, n - lag, 2))
        lag2 = lag * 2
        if lag2 < n:
            score += 0.55 * sum(centered[i] * centered[i + lag2] for i in range(0, n - lag2, 2))
        if score > best_score:
            best_score = score
            best_bpm = float(bpm)
    return best_bpm


def _find_best_start_and_drop(
    rms: list[float],
    flux: list[float],
    track_duration_s: float,
    target_duration_s: float,
) -> tuple[float, float | None]:
    """Select an energetic `target_duration_s` window aligning a strong drop near `t = 3.0s`."""
    if track_duration_s <= target_duration_s + 2.0 or not rms:
        return 0.0, None

    win_frames = min(len(rms), int(round(target_duration_s * _HOPS_PER_SEC)))
    max_start_idx = max(0, len(rms) - win_frames)
    # Use 1-second RMS blocks to find the sharpest sustained build -> drop jump
    blk = _HOPS_PER_SEC
    n_blocks = len(rms) // blk
    blk_rms = [sum(rms[i * blk : (i + 1) * blk]) / blk for i in range(n_blocks)]
    peak_blk = max(blk_rms, default=1.0) or 1.0

    best_drop_s: float | None = None
    best_jump = -1.0
    max_drop_blk = max(2, int(track_duration_s - max(8.0, target_duration_s - 3.0)))
    for i in range(2, min(n_blocks - 3, max_drop_blk)):
        before = sum(blk_rms[max(0, i - 3) : i]) / min(3, i)
        after = sum(blk_rms[i : min(n_blocks, i + 4)]) / min(4, n_blocks - i)
        # Prefer genuine drops reaching high energy (>= 65% of track peak)
        if after >= 0.65 * peak_blk and (after - before) > best_jump:
            best_jump = after - before
            best_drop_s = float(i)

    if best_drop_s is not None:
        # Refine exact onset spike inside [drop_s - 1.0 .. drop_s + 1.0]
        lo = max(0, int((best_drop_s - 1.0) * _HOPS_PER_SEC))
        hi = min(len(flux), int((best_drop_s + 1.0) * _HOPS_PER_SEC))
        if hi > lo:
            peak_flux_idx = max(range(lo, hi), key=lambda k: flux[k])
            best_drop_s = peak_flux_idx / _HOPS_PER_SEC
        ideal_start = best_drop_s - 3.0
        clamped_start = max(0.0, min(max_start_idx / _HOPS_PER_SEC, ideal_start))
        return round(clamped_start, 2), round(best_drop_s - clamped_start, 2)

    # Fallback: highest average RMS window
    best_idx = 0
    best_sum = -1.0
    step = _HOPS_PER_SEC
    for s_idx in range(0, max_start_idx + 1, step):
        val = sum(rms[s_idx : s_idx + win_frames : 5])
        if val > best_sum:
            best_sum = val
            best_idx = s_idx
    return round(best_idx / _HOPS_PER_SEC, 2), None


def snap_to_beat(ideal_s: float, beat_s: float, *, min_s: float, max_s: float) -> float:
    """Snap a transition timestamp onto the nearest musical beat inside `[min_s, max_s]`."""
    if beat_s <= 0.1:
        return max(min_s, min(max_s, ideal_s))
    n = round(ideal_s / beat_s)
    snapped = n * beat_s
    while snapped < min_s:
        snapped += beat_s
    while snapped > max_s:
        snapped -= beat_s
    if snapped < min_s:
        return round(max(min_s, min(max_s, ideal_s)), 3)
    return round(snapped, 3)


def analyze_music_track(
    music_path: Path,
    target_duration_s: float = 30.0,
) -> MusicAnalysis:
    """Decode `music_path` via FFmpeg and compute best start offset, BPM, and beat length."""
    override_s = _TRACK_START_OVERRIDES_S.get(music_path.name.lower())
    fallback = MusicAnalysis(
        track_duration_s=0.0,
        start_s=override_s if override_s is not None else 0.0,
        bpm=120.0,
        beat_s=0.5,
        drop_offset_s=None,
    )
    if not music_path.is_file():
        return fallback
    try:
        ffmpeg_bin = resolve_ffmpeg_bin()
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(music_path),
                "-ac",
                "1",
                "-ar",
                str(_SAMPLE_RATE),
                "-f",
                "s16le",
                "-",
            ],
            capture_output=True,
            check=False,
            timeout=20.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Music analysis skipped for %s: %s", music_path.name, exc)
        return fallback

    if proc.returncode != 0 or not proc.stdout:
        return fallback

    samples = array.array("h")
    usable = len(proc.stdout) - (len(proc.stdout) % 2)
    samples.frombytes(proc.stdout[:usable])
    if len(samples) < _HOP_SAMPLES * _HOPS_PER_SEC:
        return fallback

    track_dur = len(samples) / _SAMPLE_RATE
    n_frames = len(samples) // _HOP_SAMPLES
    rms: list[float] = []
    for i in range(n_frames):
        chunk = samples[i * _HOP_SAMPLES : (i + 1) * _HOP_SAMPLES]
        rms.append(math.sqrt(sum(float(x) * float(x) for x in chunk) / _HOP_SAMPLES))
    flux = [0.0] + [max(0.0, rms[i] - rms[i - 1]) for i in range(1, len(rms))]

    if override_s is not None and track_dur > 2.0:
        start_s = round(min(override_s, max(0.0, track_dur - 2.0)), 2)
        drop_offset_s: float | None = None
    else:
        start_s, drop_offset_s = _find_best_start_and_drop(rms, flux, track_dur, target_duration_s)
    w_start = int(round(start_s * _HOPS_PER_SEC))
    w_end = min(len(flux), w_start + int(round(target_duration_s * _HOPS_PER_SEC)))
    bpm = _estimate_bpm(flux[w_start:w_end])
    beat_s = 60.0 / bpm
    return MusicAnalysis(
        track_duration_s=round(track_dur, 2),
        start_s=start_s,
        bpm=round(bpm, 1),
        beat_s=round(beat_s, 4),
        drop_offset_s=drop_offset_s,
    )
