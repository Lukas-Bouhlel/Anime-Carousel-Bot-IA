"""Admin-only Telegram command handlers (ADMIN_IDS loaded from Settings)."""

from __future__ import annotations

import html

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from bot.config.settings import Settings
from bot.handlers.commands import SERVICE_KEY
from bot.handlers.media import resolve_photo
from bot.models.slide import Category
from bot.services.ai_generator import (
    AIGenerationError,
    GeminiCarouselGenerator,
    generate_and_store_carousel,
)
from bot.services.carousel_service import CarouselService, ValidationError
from bot.ui.keyboards import build_carousel_keyboard, format_slide_text

SETTINGS_KEY = "settings"
AI_GENERATOR_KEY = "ai_generator"


def _is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings):
        return False
    return user.id in settings.admin_ids


async def _require_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if _is_admin(update, context):
        return True
    message = update.effective_message
    if message is not None:
        await message.reply_text("⛔ Accès réservé aux administrateurs.")
    return False


async def add_slide_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/add_slide cat | title | desc [| media_url | action_url | scheduled_iso]`."""
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    if message is None or message.text is None:
        return

    payload = message.text.partition(" ")[2].strip()
    parts = [p.strip() for p in payload.split("|")]
    if len(parts) < 3:
        await message.reply_text(
            "Usage :\n"
            "/add_slide cat | titre | description [| media_url | action_url | scheduled_iso]"
        )
        return

    try:
        category = Category.from_raw(parts[0])
        media_url = parts[3] if len(parts) > 3 and parts[3] else None
        action_url = parts[4] if len(parts) > 4 and parts[4] else None
        scheduled_at = parts[5] if len(parts) > 5 and parts[5] else None
        service: CarouselService = context.bot_data[SERVICE_KEY]
        slide = service.create_slide(
            category=category,
            title=parts[1],
            description=parts[2],
            media_url=media_url,
            action_url=action_url,
            scheduled_at=scheduled_at,
        )
    except (ValueError, ValidationError) as exc:
        await message.reply_text(f"Erreur : {exc}")
        return

    await message.reply_text(
        f"✅ Slide #{slide.id} ajoutée dans <b>{html.escape(category.label)}</b>.",
        parse_mode=ParseMode.HTML,
    )


async def list_slides_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/list_slides [category]`."""
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return

    category: Category | None = None
    if context.args:
        try:
            category = Category.from_raw(context.args[0])
        except ValueError as exc:
            await message.reply_text(str(exc))
            return

    service: CarouselService = context.bot_data[SERVICE_KEY]
    slides = service.list_slides(category=category, active_only=False)
    if not slides:
        await message.reply_text("Aucune slide trouvée.")
        return

    lines = [
        f"#{s.id} [{s.category.value}] {html.escape(s.title)} (👍{s.likes}/👎{s.dislikes})"
        for s in slides[:30]
    ]
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def del_slide_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/del_slide <id>`."""
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return

    if not context.args or not context.args[0].isdigit():
        await message.reply_text("Usage : /del_slide <id>")
        return

    slide_id = int(context.args[0])
    service: CarouselService = context.bot_data[SERVICE_KEY]
    deleted = service.delete_slide(slide_id)
    if deleted:
        await message.reply_text(f"🗑️ Slide #{slide_id} supprimée.")
    else:
        await message.reply_text(f"Slide #{slide_id} introuvable.")


async def publish_now_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Immediately publish the carousel to DEFAULT_CHANNEL_ID."""
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return

    settings: Settings = context.bot_data[SETTINGS_KEY]
    if not settings.default_channel_id:
        await message.reply_text("DEFAULT_CHANNEL_ID n'est pas configuré dans .env.")
        return

    category: Category | None = None
    if context.args:
        try:
            category = Category.from_raw(context.args[0])
        except ValueError as exc:
            await message.reply_text(str(exc))
            return

    service: CarouselService = context.bot_data[SERVICE_KEY]
    page = service.get_page(category=category, index=0)
    if page is None:
        await message.reply_text("Aucune slide disponible à publier.")
        return

    text = format_slide_text(page)
    markup = build_carousel_keyboard(page)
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
        category=category,
        current_index=page.index,
    )
    await message.reply_text(f"🚀 Carrousel publié dans {settings.default_channel_id}.")


async def generate_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/generate <category> [topic...] [count]` using Gemini AI."""
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return

    generator = context.bot_data.get(AI_GENERATOR_KEY)
    if not isinstance(generator, GeminiCarouselGenerator):
        await message.reply_text("GEMINI_API_KEY n'est pas configurée dans .env.")
        return

    if not context.args:
        await message.reply_text(
            "Usage : /generate <catégorie> [sujet] [nb_slides]\n"
            "Exemple : /generate top_mois shonen 2026 3"
        )
        return

    try:
        category = Category.from_raw(context.args[0])
    except ValueError as exc:
        await message.reply_text(str(exc))
        return

    remaining = list(context.args[1:])
    count = 3
    if remaining and remaining[-1].isdigit():
        count = max(1, min(int(remaining.pop()), 5))
    topic = " ".join(remaining).strip() or None

    await message.reply_text(
        f"🤖 Génération IA en cours ({count} slide(s) pour <b>{html.escape(category.label)}</b>)...",
        parse_mode=ParseMode.HTML,
    )

    service: CarouselService = context.bot_data[SERVICE_KEY]
    try:
        created = await generate_and_store_carousel(
            service,
            generator,
            category=category,
            topic=topic,
            count=count,
            with_images=True,
        )
    except (AIGenerationError, ValidationError) as exc:
        await message.reply_text(f"Erreur IA : {exc}")
        return

    with_img = sum(1 for s in created if s.media_url)
    await message.reply_text(
        f"✅ {len(created)} slide(s) générée(s) ({with_img} avec image) dans "
        f"<b>{html.escape(category.label)}</b>.\n"
        f"Aperçu : <code>/carousel {category.value}</code>",
        parse_mode=ParseMode.HTML,
    )
