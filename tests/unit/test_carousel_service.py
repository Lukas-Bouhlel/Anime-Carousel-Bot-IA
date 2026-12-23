"""Unit tests for CarouselService."""

from __future__ import annotations

import pytest

from bot.models.slide import Category, VoteValue
from bot.services.carousel_service import CarouselService, SlideNotFoundError, ValidationError


def test_circular_navigation_and_category_filter(service: CarouselService) -> None:
    assert service.get_page() is None

    service.create_slide(category=Category.TOP_MOIS, title="A", description="Desc A")
    service.create_slide(category=Category.TOP_MOIS, title="B", description="Desc B")
    service.create_slide(category=Category.ACTUS, title="C", description="Desc C")

    first = service.get_page(category=Category.TOP_MOIS, index=0)
    assert first is not None and first.slide.title == "A" and first.total == 2

    prev_wrapped = service.navigate(category=Category.TOP_MOIS, current_index=0, delta=-1)
    assert prev_wrapped is not None and prev_wrapped.slide.title == "B" and prev_wrapped.index == 1

    next_wrapped = service.navigate(category=Category.TOP_MOIS, current_index=1, delta=1)
    assert next_wrapped is not None and next_wrapped.slide.title == "A" and next_wrapped.index == 0

    all_page = service.get_page(category=None, index=2)
    assert all_page is not None and all_page.slide.title == "C" and all_page.total == 3


def test_vote_updates_counts_and_checks_existence(service: CarouselService) -> None:
    slide = service.create_slide(category=Category.POWER_LEVEL, title="Gojo", description="Infinity")
    assert slide.id is not None

    res = service.vote(slide.id, user_id=10, value=VoteValue.UP)
    assert res.likes == 1 and res.dislikes == 0

    page = service.get_page(category=Category.POWER_LEVEL, index=0)
    assert page is not None and page.slide.likes == 1

    with pytest.raises(SlideNotFoundError):
        service.vote(99999, user_id=10, value=VoteValue.UP)


def test_create_slide_validation(service: CarouselService) -> None:
    with pytest.raises(ValidationError, match="Title"):
        service.create_slide(category=Category.ACTUS, title="   ", description="Valid")

    with pytest.raises(ValidationError, match="Description"):
        service.create_slide(category=Category.ACTUS, title="Valid", description="")

    with pytest.raises(ValidationError, match="http"):
        service.create_slide(
            category=Category.ACTUS,
            title="Valid",
            description="Valid",
            media_url="ftp://invalid.example/img.png",
        )

    with pytest.raises(ValidationError, match="ISO-8601"):
        service.create_slide(
            category=Category.ACTUS,
            title="Valid",
            description="Valid",
            scheduled_at="not-a-date",
        )


def test_seed_defaults_is_idempotent(service: CarouselService) -> None:
    inserted = service.seed_defaults()
    assert inserted == 5
    assert service.seed_defaults() == 0
