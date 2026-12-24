"""Lightweight JSON anti-repetition tracker for generated carousel topics."""

from __future__ import annotations

import json
import random
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, TypeVar

T = TypeVar("T")

DEFAULT_HISTORY_PATH: Final[Path] = Path("data/studio_history.json")
_LOCK: Final[threading.Lock] = threading.Lock()


class HistoryTracker:
    """Tracks recently used anime/topic keys per editorial format to avoid repeats."""

    def __init__(self, path: str | Path = DEFAULT_HISTORY_PATH, *, max_per_bucket: int = 24) -> None:
        self._path = Path(path)
        self._max_per_bucket = max(1, max_per_bucket)

    def _load(self) -> dict[str, list[str]]:
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        cleaned: dict[str, list[str]] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, list):
                cleaned[k] = [str(x) for x in v if isinstance(x, str)]
        return cleaned

    def _save(self, data: dict[str, list[str]]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def recent_keys(self, bucket: str) -> set[str]:
        """Return the set of recently used keys for `bucket`."""
        with _LOCK:
            return set(self._load().get(bucket, []))

    def mark_used(self, bucket: str, keys: Sequence[str]) -> None:
        """Append `keys` to `bucket`, preserving recency order within `max_per_bucket`."""
        cleaned_new = [k.strip().lower() for k in keys if k and k.strip()]
        if not cleaned_new:
            return
        with _LOCK:
            data = self._load()
            existing = [k for k in data.get(bucket, []) if k not in cleaned_new]
            existing.extend(cleaned_new)
            data[bucket] = existing[-self._max_per_bucket :]
            self._save(data)

    def pick_fresh(
        self,
        items: Sequence[T],
        key_fn: Callable[[T], str],
        *,
        bucket: str,
        count: int,
        rng: random.Random | None = None,
    ) -> list[T]:
        """Select `count` random items avoiding keys recently used in `bucket`."""
        if not items or count <= 0:
            return []
        chooser = rng or random.Random()
        used = self.recent_keys(bucket)
        fresh = [it for it in items if key_fn(it).strip().lower() not in used]
        pool = fresh if len(fresh) >= count else list(items)
        chosen = chooser.sample(pool, k=min(count, len(pool)))
        self.mark_used(bucket, [key_fn(it) for it in chosen])
        return chosen
