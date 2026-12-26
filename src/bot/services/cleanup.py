"""Automatic retention cleanup for generated MP4 videos and stale trailer caches."""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def cleanup_old_videos(
    videos_dir: str | Path = "data/videos",
    *,
    video_max_age_hours: float = 48.0,
    cache_max_age_days: float = 7.0,
    keep_recent_videos: int = 3,
    now_ts: float | None = None,
) -> tuple[int, int]:
    """Delete expired generated MP4s and stale trailer cache folders safely.

    Always preserves the `keep_recent_videos` newest top-level MP4s.
    Returns `(deleted_videos_count, deleted_cache_dirs_count)`.
    """
    root = Path(videos_dir)
    if not root.is_dir():
        return 0, 0

    now = time.time() if now_ts is None else now_ts
    video_cutoff = now - (video_max_age_hours * 3600.0)
    cache_cutoff = now - (cache_max_age_days * 86400.0)

    mp4s = sorted(
        (p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    deleted_videos = 0
    for stale in mp4s[max(0, keep_recent_videos) :]:
        try:
            if stale.stat().st_mtime < video_cutoff:
                stale.unlink()
                deleted_videos += 1
        except OSError as exc:
            logger.warning("Skipped video cleanup for %s: %s", stale.name, exc)

    deleted_caches = 0
    cache_root = root / "trailer_cache"
    if cache_root.is_dir():
        for child in cache_root.iterdir():
            if not child.is_dir():
                continue
            try:
                inner_files = [f for f in child.rglob("*") if f.is_file()]
                newest_mtime = max((f.stat().st_mtime for f in inner_files), default=child.stat().st_mtime)
                if newest_mtime < cache_cutoff:
                    shutil.rmtree(child)
                    deleted_caches += 1
            except OSError as exc:
                logger.warning("Skipped trailer cache cleanup for %s: %s", child.name, exc)

    if deleted_videos or deleted_caches:
        logger.info("Auto-cleanup removed %d old MP4(s) and %d stale trailer cache dir(s).", deleted_videos, deleted_caches)
    return deleted_videos, deleted_caches
