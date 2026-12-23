"""JobQueue scheduled publishing and carousel refresh jobs."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Final

from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes, JobQueue

from bot.config.settings import Settings
from bot.handlers.admin import SETTINGS_KEY
from bot.handlers.commands import SERVICE_KEY
from bot.handlers.media import resolve_photo
from bot.services.carousel_service import CarouselService
from bot.ui.keyboards import build_carousel_keyboard, format_slide_text

logger = logging.getLogger(__name__)

DEFAULT_PUBLISH_INTERVAL_SECONDS: Final[int] = 60
DEFAULT_REFRESH_INTERVAL_SECONDS: Final[int] = 300


async def publish_due_slides_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Publish slides whose `scheduled_at` timestamp has arrived."""
    service = context.bot_data.get(SERVICE_KEY)
    settings = context.bot_data.get(SETTINGS_KEY)
    if not isinstance(service, CarouselService) or not isinstance(settings, Settings):
        return
    if not settings.default_channel_id:
        return

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    due_slides = service.get_due_slides(now_iso)
    for slide in due_slides:
        if slide.id is None:
            continue
        page = service.get_page(category=slide.category, index=0)
        if page is None:
            continue
        text = format_slide_text(page)
        markup = build_carousel_keyboard(page)
        try:
            if page.slide.media_url:
                sent = await context.bot.send_photo(
                    chat_id=settings.default_channel_id,
                    photo=resolve_photo(page.slide.media_url),
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            else:
                sent = await context.bot.send_message(
                    chat_id=settings.default_channel_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            service.track_published_carousel(
                chat_id=sent.chat_id,
                message_id=sent.message_id,
                category=slide.category,
                current_index=page.index,
            )
            service.mark_slide_published(slide.id)
        except Exception:
            logger.exception("Failed to publish scheduled slide %s", slide.id)


async def refresh_carousels_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Refresh tracked carousel messages (votes / pagination updates)."""
    service = context.bot_data.get(SERVICE_KEY)
    if not isinstance(service, CarouselService):
        return

    for chat_id, message_id, category, current_index in service.list_published_carousels():
        page = service.get_page(category=category, index=current_index)
        if page is None:
            continue
        text = format_slide_text(page)
        markup = build_carousel_keyboard(page)
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except BadRequest as exc:
            msg = str(exc).lower()
            if "there is no text in the message to edit" in msg:
                try:
                    await context.bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=message_id,
                        caption=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                except BadRequest as cap_exc:
                    cap_msg = str(cap_exc).lower()
                    if "message is not modified" in cap_msg:
                        continue
                    if "message to edit not found" in cap_msg or "chat not found" in cap_msg:
                        service.untrack_published_carousel(chat_id, message_id)
                        continue
                    logger.warning(
                        "Could not refresh photo carousel (%s, %s): %s",
                        chat_id,
                        message_id,
                        cap_exc,
                    )
                continue
            if "message is not modified" in msg:
                continue
            if "message to edit not found" in msg or "chat not found" in msg:
                service.untrack_published_carousel(chat_id, message_id)
                continue
            logger.warning("Could not refresh carousel (%s, %s): %s", chat_id, message_id, exc)


def register_jobs(
    job_queue: JobQueue[ContextTypes.DEFAULT_TYPE] | None,
    *,
    publish_interval: int = DEFAULT_PUBLISH_INTERVAL_SECONDS,
    refresh_interval: int = DEFAULT_REFRESH_INTERVAL_SECONDS,
) -> None:
    """Register repeating publish and refresh jobs on the Application JobQueue."""
    if job_queue is None:
        logger.warning("JobQueue is unavailable; install python-telegram-bot[job-queue].")
        return

    job_queue.run_repeating(
        publish_due_slides_job,
        interval=publish_interval,
        first=10,
        name="publish_due_slides",
    )
    job_queue.run_repeating(
        refresh_carousels_job,
        interval=refresh_interval,
        first=30,
        name="refresh_carousels",
    )
