"""Inline keyboard callback controller."""

from __future__ import annotations

import logging

from telegram import InputMediaPhoto, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.handlers.commands import SERVICE_KEY
from bot.handlers.media import resolve_photo
from bot.models.slide import CarouselPage
from bot.services.carousel_service import CarouselService, SlideNotFoundError
from bot.ui.keyboards import build_carousel_keyboard, format_slide_text, parse_callback

logger = logging.getLogger(__name__)


async def _edit_carousel_message(
    update: Update,
    page: CarouselPage,
) -> None:
    """Edit an existing text or photo carousel message, ignoring 'not modified'."""
    query = update.callback_query
    if query is None or query.message is None:
        return

    text = format_slide_text(page)
    markup = build_carousel_keyboard(page)

    try:
        if page.slide.media_url and getattr(query.message, "photo", None):
            await query.edit_message_media(
                media=InputMediaPhoto(
                    media=resolve_photo(page.slide.media_url),
                    caption=text,
                    parse_mode=ParseMode.HTML,
                ),
                reply_markup=markup,
            )
        elif getattr(query.message, "photo", None):
            await query.edit_message_caption(
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        else:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            logger.debug("Ignored unmodified message edit for slide %s", page.slide.id)
            return
        raise


async def carousel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle navigation, category switch, and voting callbacks."""
    query = update.callback_query
    if query is None:
        return

    data = query.data or ""
    parsed = parse_callback(data)
    if parsed is None:
        await query.answer("Action inconnue.")
        return

    if parsed.kind == "noop":
        await query.answer()
        return

    service = context.bot_data.get(SERVICE_KEY)
    if not isinstance(service, CarouselService):
        await query.answer("Service indisponible.", show_alert=True)
        return

    if parsed.kind in {"nav", "cat"}:
        page = service.get_page(category=parsed.category, index=parsed.index)
        if page is None:
            await query.answer("Aucune slide dans cette catégorie.", show_alert=True)
            return
        await query.answer()
        await _edit_carousel_message(update, page)
        if isinstance(query.message, Message):
            service.track_published_carousel(
                chat_id=query.message.chat_id,
                message_id=query.message.message_id,
                category=page.category,
                current_index=page.index,
            )
        return

    if parsed.kind == "vote" and parsed.slide_id is not None and parsed.vote_value is not None:
        user_id = query.from_user.id
        try:
            result = service.vote(parsed.slide_id, user_id, parsed.vote_value)
        except SlideNotFoundError:
            await query.answer("Cette slide n'existe plus.", show_alert=True)
            return

        if result.user_vote == 1:
            feedback = "👍 Vote enregistré"
        elif result.user_vote == -1:
            feedback = "👎 Vote enregistré"
        else:
            feedback = "Vote retiré"
        await query.answer(feedback)

        page = service.get_page(category=parsed.category, index=parsed.index)
        if page is not None:
            await _edit_carousel_message(update, page)
        return

    await query.answer()
