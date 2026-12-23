"""Unit tests for scheduled publishing and carousel refresh jobs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from telegram.error import BadRequest

from bot.jobs.scheduler import publish_due_slides_job, refresh_carousels_job, register_jobs
from bot.models.slide import Category
from bot.services.carousel_service import CarouselService


async def test_publish_due_slides_sends_and_clears_schedule(
    service: CarouselService,
    fake_context: SimpleNamespace,
) -> None:
    due = service.create_slide(
        category=Category.ANECDOTE,
        title="Due Slide",
        description="Ready to publish",
        scheduled_at="2020-01-01T00:00:00+00:00",
    )
    assert due.id is not None

    await publish_due_slides_job(fake_context)  # type: ignore[arg-type]

    fake_context.bot.send_message.assert_awaited_once()
    assert service.get_due_slides("2026-12-31T00:00:00+00:00") == []
    assert service.list_published_carousels() == [(-10042, 99, Category.ANECDOTE, 0)]


async def test_refresh_carousels_ignores_not_modified_and_untracks_deleted(
    service: CarouselService,
    fake_context: SimpleNamespace,
) -> None:
    service.create_slide(category=Category.ACTUS, title="News 1", description="Body")
    service.track_published_carousel(chat_id=1, message_id=10, category=Category.ACTUS, current_index=0)
    service.track_published_carousel(chat_id=2, message_id=20, category=Category.ACTUS, current_index=0)

    fake_context.bot.edit_message_text.side_effect = [
        BadRequest("Message is not modified"),
        BadRequest("Message to edit not found"),
    ]

    await refresh_carousels_job(fake_context)  # type: ignore[arg-type]

    assert fake_context.bot.edit_message_text.await_count == 2
    assert service.list_published_carousels() == [(1, 10, Category.ACTUS, 0)]


def test_register_jobs_schedules_both_repeating_jobs() -> None:
    job_queue = MagicMock()
    register_jobs(job_queue, publish_interval=30, refresh_interval=120)
    assert job_queue.run_repeating.call_count == 2
    names = [call.kwargs["name"] for call in job_queue.run_repeating.call_args_list]
    assert names == ["publish_due_slides", "refresh_carousels"]
