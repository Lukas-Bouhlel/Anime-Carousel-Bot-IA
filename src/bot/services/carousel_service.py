"""Business logic for anime carousels: circular navigation, filtering, voting, validation."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

from bot.models.slide import CarouselPage, Category, Slide, VoteResult, VoteValue
from bot.repositories.sqlite_repo import SQLiteRepository

MAX_TITLE_LEN: Final[int] = 120
MAX_DESCRIPTION_LEN: Final[int] = 800


class ValidationError(ValueError):
    """Raised when slide inputs fail domain validation."""


class SlideNotFoundError(LookupError):
    """Raised when an operation references a non-existent slide."""


def _validate_http_url(url: str | None, field_name: str) -> str | None:
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError(f"{field_name} must be a valid http(s) URL.")
    return cleaned


def _validate_media_ref(media_url: str | None) -> str | None:
    if media_url is None:
        return None
    cleaned = media_url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned
    # Accept existing local files (including Windows drive-letter paths like C:\...)
    if (parsed.scheme == "" or len(parsed.scheme) == 1) and Path(cleaned).is_file():
        return cleaned
    raise ValidationError("media_url must be a valid http(s) URL or an existing local file.")


def _validate_iso_datetime(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"scheduled_at must be valid ISO-8601 datetime, got {cleaned!r}.") from exc
    return cleaned


class CarouselService:
    """Orchestrates carousel navigation, filtering, slide validation, and voting."""

    def __init__(self, repo: SQLiteRepository) -> None:
        self._repo = repo

    def get_page(self, category: Category | None = None, index: int = 0) -> CarouselPage | None:
        """Return a slide page using circular indexing; None if category has no active slides."""
        total = self._repo.count_slides(category=category, active_only=True)
        if total == 0:
            return None
        wrapped = index % total
        slides = self._repo.list_slides(category=category, active_only=True, limit=1, offset=wrapped)
        if not slides:
            return None
        return CarouselPage(slide=slides[0], index=wrapped, total=total, category=category)

    def navigate(
        self,
        category: Category | None,
        current_index: int,
        delta: int,
    ) -> CarouselPage | None:
        """Move forward/backward circularly by `delta`."""
        return self.get_page(category=category, index=current_index + delta)

    def vote(self, slide_id: int, user_id: int, value: VoteValue) -> VoteResult:
        """Record, switch, or toggle off a user's vote for an existing slide."""
        slide = self._repo.get_slide(slide_id)
        if slide is None:
            raise SlideNotFoundError(f"Slide {slide_id} does not exist.")
        return self._repo.record_vote(slide_id=slide_id, user_id=user_id, value=value)

    def create_slide(
        self,
        *,
        category: Category,
        title: str,
        description: str,
        media_url: str | None = None,
        action_url: str | None = None,
        action_label: str | None = None,
        position: int | None = None,
        scheduled_at: str | None = None,
    ) -> Slide:
        """Validate inputs and persist a new carousel slide."""
        clean_title = title.strip()
        clean_desc = description.strip()
        if not clean_title:
            raise ValidationError("Title must not be empty.")
        if len(clean_title) > MAX_TITLE_LEN:
            raise ValidationError(f"Title exceeds {MAX_TITLE_LEN} characters.")
        if not clean_desc:
            raise ValidationError("Description must not be empty.")
        if len(clean_desc) > MAX_DESCRIPTION_LEN:
            raise ValidationError(f"Description exceeds {MAX_DESCRIPTION_LEN} characters.")

        clean_media = _validate_media_ref(media_url)
        clean_action = _validate_http_url(action_url, "action_url")
        clean_label = action_label.strip()[:40] if action_label and action_label.strip() else None
        clean_schedule = _validate_iso_datetime(scheduled_at)

        next_pos = position if position is not None else self._repo.count_slides(category=None)
        slide = Slide(
            category=category,
            title=clean_title,
            description=clean_desc,
            media_url=clean_media,
            action_url=clean_action,
            action_label=clean_label,
            position=next_pos,
            scheduled_at=clean_schedule,
        )
        return self._repo.create_slide(slide)

    def delete_slide(self, slide_id: int) -> bool:
        """Delete a slide by ID."""
        return self._repo.delete_slide(slide_id)

    def clear_category(self, category: Category) -> int:
        """Delete all slides in a category (used before regenerating a fresh deck)."""
        return self._repo.delete_slides_by_category(category)

    def list_slides(
        self,
        category: Category | None = None,
        *,
        active_only: bool = True,
    ) -> list[Slide]:
        """List slides optionally filtered by category."""
        return self._repo.list_slides(category=category, active_only=active_only)

    def get_due_slides(self, now_iso: str) -> list[Slide]:
        """Return slides whose scheduled publish time has arrived."""
        return self._repo.get_due_slides(now_iso)

    def mark_slide_published(self, slide_id: int) -> None:
        """Clear schedule flag after publishing."""
        self._repo.clear_schedule(slide_id)

    def track_published_carousel(
        self,
        chat_id: int,
        message_id: int,
        category: Category | None,
        current_index: int = 0,
    ) -> None:
        """Register or update a published carousel message."""
        self._repo.save_published_carousel(chat_id, message_id, category, current_index)

    def list_published_carousels(self) -> list[tuple[int, int, Category | None, int]]:
        """List tracked carousel messages."""
        return self._repo.list_published_carousels()

    def untrack_published_carousel(self, chat_id: int, message_id: int) -> None:
        """Stop tracking a carousel message."""
        self._repo.delete_published_carousel(chat_id, message_id)

    def seed_defaults(self) -> int:
        """Populate starter anime slides when the database is empty."""
        if self._repo.count_slides(active_only=False) > 0:
            return 0
        samples: list[tuple[Category, str, str, str | None, str | None]] = [
            (
                Category.TOP_MOIS,
                "Frieren: Beyond Journey's End",
                "Une fresque mélancolique et lumineuse qui redéfinit la fantasy moderne.",
                "https://myanimelist.net/anime/52991",
                "Fiche MAL",
            ),
            (
                Category.TOP_MOIS,
                "Solo Leveling — Saison 2",
                "Sung Jinwoo repousse ses limites dans des donjons toujours plus intenses.",
                None,
                None,
            ),
            (
                Category.ACTUS,
                "Calendrier simulcast de la saison",
                "Les nouvelles séries majeures arrivent dès la semaine prochaine en VOSTFR.",
                None,
                None,
            ),
            (
                Category.POWER_LEVEL,
                "Gojo Satoru vs Sukuna",
                "Infini contre Autel Démoniaque : analyse des domaines les plus redoutés.",
                None,
                None,
            ),
            (
                Category.ANECDOTE,
                "Le saviez-vous ? Studio Ghibli",
                "Le titre original de Mon Voisin Totoro a été inspiré par la prononciation enfantine de « troll ».",
                None,
                None,
            ),
        ]
        for category, title, description, action_url, action_label in samples:
            self.create_slide(
                category=category,
                title=title,
                description=description,
                action_url=action_url,
                action_label=action_label,
            )
        return len(samples)
