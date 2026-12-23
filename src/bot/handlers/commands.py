"""Public user command handlers."""

from __future__ import annotations

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from bot.handlers.media import resolve_photo
from bot.models.slide import Category
from bot.services.carousel_service import CarouselService
from bot.ui.keyboards import build_carousel_keyboard, format_slide_text

SERVICE_KEY = "carousel_service"


def _get_service(context: ContextTypes.DEFAULT_TYPE) -> CarouselService:
    service = context.bot_data.get(SERVICE_KEY)
    if not isinstance(service, CarouselService):
        raise RuntimeError("CarouselService is not registered in application.bot_data.")
    return service


async def send_carousel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    category: Category | None = None,
    *,
    start_index: int = 0,
) -> None:
    """Send a page of a carousel to the current chat."""
    message = update.effective_message
    if message is None:
        return

    service = _get_service(context)
    page = service.get_page(category=category, index=start_index)
    if page is None:
        label = category.label if category is not None else "toutes catégories"
        await message.reply_text(f"Aucune slide disponible pour « {label} ».")
        return

    text = format_slide_text(page)
    markup = build_carousel_keyboard(page)

    if page.slide.media_url:
        sent = await message.reply_photo(
            photo=resolve_photo(page.slide.media_url),
            caption=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    else:
        sent = await message.reply_text(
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


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start by welcoming the user and displaying the carousel."""
    message = update.effective_message
    if message is not None:
        await message.reply_text(
            "Bienvenue sur Anime Carousel Bot !\n"
            "Utilise /carousel, /categories ou /help pour explorer."
        )
    await send_carousel(update, context, category=None)


async def carousel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /carousel [category]."""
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

    await send_carousel(update, context, category=category)


async def categories_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List available carousel categories."""
    message = update.effective_message
    if message is None:
        return
    lines = ["Catégories disponibles :"]
    for cat in Category:
        lines.append(f"- {cat.emoji} <b>{cat.label}</b> (<code>{cat.value}</code>)")
    lines.append("\nExemple : <code>/carousel top_mois</code>")
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show concise help for users and admins."""
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        "<b>Commandes</b>\n"
        "/start — Lancer le bot et afficher le carrousel\n"
        "/carousel [catégorie] — Ouvrir un carrousel\n"
        "/categories — Lister les catégories\n"
        "/help — Afficher cette aide\n\n"
        "<b>Admin</b>\n"
        "/studio — Studio 100% boutons (AniList → Gemini → slides 1080×1920)\n"
        "/generate &lt;cat&gt; [sujet] [nb_slides] — Générer un carrousel via Gemini (texte + images)\n"
        "/add_slide &lt;cat&gt; | &lt;titre&gt; | &lt;desc&gt; [| &lt;media_url&gt; | &lt;action_url&gt; | &lt;scheduled_iso&gt;]\n"
        "/list_slides [catégorie]\n"
        "/del_slide &lt;id&gt;\n"
        "/publish_now [catégorie]",
        parse_mode=ParseMode.HTML,
    )
