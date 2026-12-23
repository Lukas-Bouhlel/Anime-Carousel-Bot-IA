"""Helper for resolving slide media URLs or local image files."""

from __future__ import annotations

from pathlib import Path


def resolve_photo(media_url: str) -> str | bytes:
    """Return remote URL string or raw image bytes for a local file path."""
    path = Path(media_url)
    if path.is_file():
        return path.read_bytes()
    return media_url
