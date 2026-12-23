"""Unit tests for SQLiteRepository."""

from __future__ import annotations

import pytest

from bot.models.slide import Category, Slide, VoteValue
from bot.repositories.sqlite_repo import SQLiteRepository


def _make_slide(
    category: Category = Category.TOP_MOIS,
    title: str = "Frieren",
    position: int = 0,
    scheduled_at: str | None = None,
) -> Slide:
    return Slide(
        category=category,
        title=title,
        description="Description test",
        position=position,
        scheduled_at=scheduled_at,
    )


def test_crud_slide_and_pagination(repo: SQLiteRepository) -> None:
    s1 = repo.create_slide(_make_slide(title="One", position=1))
    s2 = repo.create_slide(_make_slide(title="Two", position=2))
    s3 = repo.create_slide(_make_slide(category=Category.ACTUS, title="News", position=0))

    assert s1.id is not None and s2.id is not None and s3.id is not None
    assert repo.count_slides() == 3
    assert repo.count_slides(category=Category.TOP_MOIS) == 2

    page = repo.list_slides(category=Category.TOP_MOIS, limit=1, offset=1)
    assert [s.title for s in page] == ["Two"]

    updated = repo.update_slide(s1.id, title="One Updated", is_active=False)
    assert updated is not None
    assert updated.title == "One Updated"
    assert updated.is_active is False
    assert repo.count_slides(category=Category.TOP_MOIS, active_only=True) == 1

    assert repo.delete_slide(s2.id) is True
    assert repo.delete_slide(s2.id) is False
    assert repo.get_slide(s2.id) is None


def test_update_slide_rejects_unknown_column(repo: SQLiteRepository) -> None:
    s = repo.create_slide(_make_slide())
    assert s.id is not None
    with pytest.raises(ValueError, match="Unsupported slide fields"):
        repo.update_slide(s.id, evil_col="DROP TABLE slides;")


def test_vote_insert_switch_and_toggle_off(repo: SQLiteRepository) -> None:
    s = repo.create_slide(_make_slide())
    assert s.id is not None

    r1 = repo.record_vote(s.id, user_id=42, value=VoteValue.UP)
    assert (r1.likes, r1.dislikes, r1.user_vote) == (1, 0, 1)

    # Switch UP -> DOWN
    r2 = repo.record_vote(s.id, user_id=42, value=VoteValue.DOWN)
    assert (r2.likes, r2.dislikes, r2.user_vote) == (0, 1, -1)

    # Toggle off DOWN
    r3 = repo.record_vote(s.id, user_id=42, value=VoteValue.DOWN)
    assert (r3.likes, r3.dislikes, r3.user_vote) == (0, 0, 0)
    assert repo.get_user_vote(s.id, user_id=42) == 0


def test_due_slides_and_clear_schedule(repo: SQLiteRepository) -> None:
    past = repo.create_slide(_make_slide(title="Past", scheduled_at="2026-01-01T10:00:00+00:00"))
    repo.create_slide(_make_slide(title="Future", scheduled_at="2099-01-01T10:00:00+00:00"))
    assert past.id is not None

    due = repo.get_due_slides("2026-06-01T00:00:00+00:00")
    assert [s.title for s in due] == ["Past"]

    repo.clear_schedule(past.id)
    assert repo.get_due_slides("2026-06-01T00:00:00+00:00") == []


def test_published_carousels_upsert_and_delete(repo: SQLiteRepository) -> None:
    repo.save_published_carousel(-100, 10, Category.ACTUS, 0)
    repo.save_published_carousel(-100, 10, Category.ANECDOTE, 2)
    assert repo.list_published_carousels() == [(-100, 10, Category.ANECDOTE, 2)]

    repo.delete_published_carousel(-100, 10)
    assert repo.list_published_carousels() == []
