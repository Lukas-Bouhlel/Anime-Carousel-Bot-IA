"""Domain models and enums for anime carousel slides."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum


class Category(str, Enum):
    """Supported anime carousel categories."""

    TOP_MOIS = "top_mois"
    ACTUS = "actus"
    POWER_LEVEL = "power_level"
    ANECDOTE = "anecdote"

    @property
    def label(self) -> str:
        """Human-readable French label."""
        labels: dict[Category, str] = {
            Category.TOP_MOIS: "Top du mois",
            Category.ACTUS: "Actus",
            Category.POWER_LEVEL: "Power Level",
            Category.ANECDOTE: "Anecdote",
        }
        return labels[self]

    @property
    def emoji(self) -> str:
        """Compact visual indicator for keyboards and headers."""
        emojis: dict[Category, str] = {
            Category.TOP_MOIS: "🏆",
            Category.ACTUS: "📰",
            Category.POWER_LEVEL: "⚡",
            Category.ANECDOTE: "💡",
        }
        return emojis[self]

    @classmethod
    def from_raw(cls, raw: str) -> Category:
        """Parse a category value case-insensitively."""
        try:
            return cls(raw.strip().lower())
        except ValueError as exc:
            valid = ", ".join(c.value for c in cls)
            raise ValueError(f"Unknown category {raw!r}. Valid values: {valid}") from exc


class VoteValue(IntEnum):
    """Allowed user vote values."""

    UP = 1
    DOWN = -1


@dataclass(frozen=True, slots=True)
class Slide:
    """Single slide within a category carousel."""

    category: Category
    title: str
    description: str
    id: int | None = None
    media_url: str | None = None
    action_url: str | None = None
    action_label: str | None = None
    likes: int = 0
    dislikes: int = 0
    position: int = 0
    is_active: bool = True
    created_at: str | None = None
    scheduled_at: str | None = None


@dataclass(frozen=True, slots=True)
class VoteResult:
    """Outcome of recording or toggling a user vote on a slide."""

    slide_id: int
    likes: int
    dislikes: int
    user_vote: int  # 1, -1, or 0 if toggled off
    changed: bool


@dataclass(frozen=True, slots=True)
class CarouselPage:
    """Resolved slide page ready to render in Telegram."""

    slide: Slide
    index: int  # 0-based position in the active slice
    total: int
    category: Category | None = None
