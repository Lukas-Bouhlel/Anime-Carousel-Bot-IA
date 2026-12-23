"""100% inline-button /studio workflow: AniList -> Gemini multimodal -> Pillow 9:16."""

from __future__ import annotations

import html
import logging
from datetime import date
from pathlib import Path
from typing import Final

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.config.settings import Settings
from bot.handlers.admin import AI_GENERATOR_KEY, SETTINGS_KEY
from bot.handlers.commands import SERVICE_KEY, send_carousel
from bot.models.slide import Category
from bot.services.ai_generator import (
    AIGenerationError,
    GeminiCarouselGenerator,
    enrich_and_store_from_sources,
    generate_tiktok_caption,
)
from bot.services.anime_sources import AnimeSourceError
from bot.services.carousel_service import CarouselService, ValidationError
from bot.services.github_pages_host import GitHubPagesHost, MediaHostError
from bot.services.monthly_releases import (
    RELEASES_PER_SLIDE,
    download_release_images,
    fetch_all_month_releases,
    paginate_releases,
)
from bot.services.monthly_renderer import MonthlySlideRenderer
from bot.services.slide_renderer import SlideRenderer
from bot.services.tiktok_client import TikTokAPIError, TikTokClient
from bot.services.video_builder import CarouselVideoBuilder, VideoBuildError

logger = logging.getLogger(__name__)

SLIDE_RENDERER_KEY: Final[str] = "slide_renderer"
VIDEO_BUILDER_KEY: Final[str] = "video_builder"
TIKTOK_CLIENT_KEY: Final[str] = "tiktok_client"
MEDIA_HOST_KEY: Final[str] = "media_host"

_CAT_TO_CODE: Final[dict[Category, str]] = {
    Category.TOP_MOIS: "tm",
    Category.ACTUS: "ac",
    Category.POWER_LEVEL: "pl",
    Category.ANECDOTE: "an",
}
_CODE_TO_CAT: Final[dict[str, Category]] = {v: k for k, v in _CAT_TO_CODE.items()}


def _is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings):
        return False
    return user.id in settings.admin_ids


def build_studio_category_keyboard() -> InlineKeyboardMarkup:
    """Build the streamlined /studio editorial menu (no redundant Top 5)."""
    rows = [
        [
            InlineKeyboardButton(
                "📅 Actualité du mois (4 animes/page)",
                callback_data="s:month",
            )
        ],
        [
            InlineKeyboardButton(
                "💡 Anecdote (Le savais-tu ?)",
                callback_data=f"s:cat:{_CAT_TO_CODE[Category.ANECDOTE]}",
            ),
            InlineKeyboardButton(
                "⚡ Power Levels",
                callback_data=f"s:cat:{_CAT_TO_CODE[Category.POWER_LEVEL]}",
            ),
        ],
        [
            InlineKeyboardButton(
                "🕊️ Hommages (bientôt)",
                callback_data="s:soon:trib",
            ),
            InlineKeyboardButton(
                "📢 Annonce Film (bientôt)",
                callback_data="s:soon:film",
            ),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def build_studio_count_keyboard(category: Category) -> InlineKeyboardMarkup:
    """Build the slide-count selection keyboard for a chosen category."""
    code = _CAT_TO_CODE[category]
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1 slide", callback_data=f"s:run:{code}:1"),
                InlineKeyboardButton("3 slides ⭐", callback_data=f"s:run:{code}:3"),
                InlineKeyboardButton("5 slides", callback_data=f"s:run:{code}:5"),
            ],
            [InlineKeyboardButton("◀️ Retour", callback_data="s:menu")],
        ]
    )


def build_studio_actions_keyboard(category: Category) -> InlineKeyboardMarkup:
    """Build post-generation action buttons (TikTok Photo/MP4 Draft / export / regenerate)."""
    code = _CAT_TO_CODE[category]
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🖼️ Carrousel Photo TikTok (swipe)",
                    callback_data=f"s:ttp:{code}",
                )
            ],
            [
                InlineKeyboardButton(
                    "📤 Vidéo MP4 brouillon TikTok",
                    callback_data=f"s:tt:{code}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🎬 Exporter MP4 (Telegram)",
                    callback_data=f"s:vid:{code}",
                )
            ],
            [
                InlineKeyboardButton("🔄 Régénérer", callback_data=f"s:cat:{code}"),
                InlineKeyboardButton("◀️ Menu", callback_data="s:menu"),
            ],
        ]
    )


async def _safe_edit(query_edit: object, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await query_edit(text=text, parse_mode=ParseMode.HTML, reply_markup=markup)  # type: ignore[operator]
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


async def studio_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open the button-driven AI-First carousel studio (admin only)."""
    message = update.effective_message
    if message is None:
        return
    if not _is_admin(update, context):
        await message.reply_text("⛔ Accès réservé aux administrateurs.")
        return

    await message.reply_text(
        "🎬 <b>Studio IA Anime</b>\n"
        "Choisis une catégorie : le bot récupère les vraies images HD (AniList), "
        "enrichit via Gemini multimodal et génère des slides 1080×1920 prêtes pour Telegram & TikTok.",
        parse_mode=ParseMode.HTML,
        reply_markup=build_studio_category_keyboard(),
    )


async def studio_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle all `s:*` inline button callbacks for the /studio workflow."""
    query = update.callback_query
    if query is None:
        return

    if not _is_admin(update, context):
        await query.answer("⛔ Accès réservé aux administrateurs.", show_alert=True)
        return

    data = query.data or ""
    if data.startswith("s:soon:"):
        await query.answer("Module en cours de préparation !", show_alert=True)
        return

    if data == "s:menu":
        await query.answer()
        await _safe_edit(
            query.edit_message_text,
            "🎬 <b>Studio IA Anime</b>\nChoisis une catégorie :",
            build_studio_category_keyboard(),
        )
        return

    if data == "s:month":
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        today = date.today()
        settings = context.bot_data.get(SETTINGS_KEY)
        media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
        await query.answer("Récupération AniList + Kitsu en cours...")
        await _safe_edit(
            query.edit_message_text,
            f"📅 Collecte complète <b>{today.month:02d}/{today.year}</b> (AniList + Kitsu)...\n"
            "Dédoublonnage • Vérification dates officielles vs leaks • Rendu 4/page",
            None,
        )

        releases = await fetch_all_month_releases(today.year, today.month, today=today)
        if not releases:
            await _safe_edit(
                query.edit_message_text,
                "Aucune sortie anime trouvée pour ce mois.",
                build_studio_category_keyboard(),
            )
            return

        # Dynamic page count matching ALL releases of the month (TikTok max = 35 slides)
        pages = paginate_releases(releases, per_page=RELEASES_PER_SLIDE)[:35]
        total_pages = len(pages)
        monthly_renderer = MonthlySlideRenderer(media_dir=media_dir)

        previous_slides = service.list_slides(category=Category.ACTUS, active_only=False)
        for p_idx, page_entries in enumerate(pages, start=1):
            with_imgs = await download_release_images(page_entries)
            png_path = monthly_renderer.render_page_to_file(
                with_imgs,
                year=today.year,
                month=today.month,
                page_index=p_idx,
                total_pages=total_pages,
            )
            summary_lines = []
            for e in with_imgs:
                tag = "OFFICIEL" if e.is_official else "LEAK"
                dt_str = e.release_date.strftime("%d/%m") if e.release_date else "À venir"
                summary_lines.append(f"• {e.title} ({dt_str} • {tag})")
            service.create_slide(
                category=Category.ACTUS,
                title=f"Sorties Anime {today.month:02d}/{today.year} ({p_idx}/{total_pages})",
                description="\n".join(summary_lines)[:800],
                media_url=png_path,
            )

        for old in previous_slides:
            if old.id is not None:
                service.delete_slide(old.id)

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>{len(releases)} anime(s) unique(s)</b> répartis sur "
            f"<b>{total_pages} slide(s)</b> (4/page, 1080×1920) dans <b>Actus</b> !",
            build_studio_actions_keyboard(Category.ACTUS),
        )
        await send_carousel(update, context, category=Category.ACTUS, start_index=0)
        return

    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "cat" and parts[2] in _CODE_TO_CAT:
        category = _CODE_TO_CAT[parts[2]]
        await query.answer()
        tip = (
            "\n\n💡 <b>Conseil TikTok :</b> <b>3 slides ⭐</b> est le format idéal "
            "(rétention + swipes). Les animes les plus populaires peuvent être réutilisés "
            "avec des anecdotes différentes !\n"
            "• <b>1 slide</b> = focus rapide sur 1 secret choc\n"
            "• <b>3 slides ⭐</b> = meilleur équilibre viral\n"
            "• <b>5 slides</b> = carrousel marathon (fort temps de lecture)"
            if category is Category.ANECDOTE
            else ""
        )
        await _safe_edit(
            query.edit_message_text,
            f"{category.emoji} <b>{html.escape(category.label)}</b>\nCombien de slides générer ?{tip}",
            build_studio_count_keyboard(category),
        )
        return

    if len(parts) == 4 and parts[1] == "run" and parts[2] in _CODE_TO_CAT and parts[3].isdigit():
        category = _CODE_TO_CAT[parts[2]]
        count = max(1, min(int(parts[3]), 5))
        generator = context.bot_data.get(AI_GENERATOR_KEY)
        if not isinstance(generator, GeminiCarouselGenerator):
            await query.answer("GEMINI_API_KEY non configurée dans .env.", show_alert=True)
            return

        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        renderer = context.bot_data.get(SLIDE_RENDERER_KEY)
        if not isinstance(renderer, SlideRenderer):
            settings = context.bot_data.get(SETTINGS_KEY)
            media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
            renderer = SlideRenderer(media_dir=media_dir)

        await query.answer("Pipeline IA lancé...")
        await _safe_edit(
            query.edit_message_text,
            f"🤖 Pipeline AI-First en cours pour <b>{html.escape(category.label)}</b> ({count} slide(s))...\n"
            "1/3 Récupération AniList • 2/3 Enrichissement Gemini • 3/3 Rendu 1080×1920",
            None,
        )

        # Replace previous slides in this category so count always matches the button pressed
        previous_slides = service.list_slides(category=category, active_only=False)
        try:
            created = await enrich_and_store_from_sources(
                service,
                generator,
                category=category,
                count=count,
                renderer=renderer,
            )
        except (AIGenerationError, AnimeSourceError, ValidationError) as exc:
            logger.exception("Studio pipeline failed")
            await _safe_edit(
                query.edit_message_text,
                f"❌ Erreur pipeline : {html.escape(str(exc))}",
                build_studio_category_keyboard(),
            )
            return

        if not created:
            await _safe_edit(
                query.edit_message_text,
                "Aucune slide n'a pu être générée (images indisponibles).",
                build_studio_category_keyboard(),
            )
            return

        # Delete old slides only after the new batch succeeded
        for old in previous_slides:
            if old.id is not None:
                service.delete_slide(old.id)

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>{len(created)} slide(s) 1080×1920 prête(s)</b> dans <b>{html.escape(category.label)}</b> !",
            build_studio_actions_keyboard(category),
        )
        await send_carousel(update, context, category=category, start_index=0)
        return

    if len(parts) == 3 and parts[1] == "vid" and parts[2] in _CODE_TO_CAT:
        category = _CODE_TO_CAT[parts[2]]
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        slides = service.list_slides(category=category, active_only=True)
        local_paths = [
            Path(s.media_url)
            for s in slides
            if s.media_url and Path(s.media_url).is_file()
        ]
        if not local_paths:
            await query.answer("Aucune slide image locale à exporter.", show_alert=True)
            return

        builder = context.bot_data.get(VIDEO_BUILDER_KEY)
        if not isinstance(builder, CarouselVideoBuilder):
            builder = CarouselVideoBuilder()

        await query.answer("Montage MP4 9:16 en cours...")
        top_slide = slides[0]
        anime_hint = f"{top_slide.title} {top_slide.description}"
        music = builder.pick_music_for_anime(anime_hint)
        music_note = f"avec {music.name}" if music else "sans son (ajoute un son tendance sur TikTok)"
        await _safe_edit(
            query.edit_message_text,
            f"🎬 Montage vidéo TikTok en cours ({len(local_paths)} slide(s), {music_note})...",
            None,
        )

        try:
            mp4_path = await builder.build_mp4(local_paths, music_path=music)
        except VideoBuildError as exc:
            await _safe_edit(
                query.edit_message_text,
                f"❌ Export vidéo impossible : {html.escape(str(exc))}",
                build_studio_actions_keyboard(category),
            )
            return

        msg = update.effective_message
        if msg is not None:
            await msg.reply_video(
                video=mp4_path.read_bytes(),
                caption=(
                    f"🎬 <b>{html.escape(category.label)}</b> — MP4 1080×1920 prêt pour TikTok !\n"
                    f"({music_note})"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        await _safe_edit(
            query.edit_message_text,
            f"✅ Vidéo TikTok exportée pour <b>{html.escape(category.label)}</b> !",
            build_studio_actions_keyboard(category),
        )
        return

    if len(parts) == 3 and parts[1] == "tt" and parts[2] in _CODE_TO_CAT:
        category = _CODE_TO_CAT[parts[2]]
        tiktok = context.bot_data.get(TIKTOK_CLIENT_KEY)
        if not isinstance(tiktok, TikTokClient):
            await query.answer(
                "TIKTOK_ACCESS_TOKEN non configuré dans .env (lance scripts/tiktok_auth.py).",
                show_alert=True,
            )
            return

        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        slides = service.list_slides(category=category, active_only=True)
        local_paths = [
            Path(s.media_url)
            for s in slides
            if s.media_url and Path(s.media_url).is_file()
        ]
        if not local_paths:
            await query.answer("Aucune slide image locale à envoyer.", show_alert=True)
            return

        builder = context.bot_data.get(VIDEO_BUILDER_KEY)
        if not isinstance(builder, CarouselVideoBuilder):
            builder = CarouselVideoBuilder()

        await query.answer("Préparation du brouillon TikTok...")
        await _safe_edit(
            query.edit_message_text,
            f"📤 Création du MP4 9:16 (sans son) + envoi en <b>brouillon TikTok</b>...",
            None,
        )

        generator = context.bot_data.get(AI_GENERATOR_KEY)
        ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None
        caption = await generate_tiktok_caption(slides, category, ai_gen)
        try:
            mp4_path = await builder.build_mp4(local_paths, music_path=None)
            draft = await tiktok.upload_draft(mp4_path)
        except (VideoBuildError, TikTokAPIError) as exc:
            await _safe_edit(
                query.edit_message_text,
                f"❌ Envoi TikTok impossible : {html.escape(str(exc))}",
                build_studio_actions_keyboard(category),
            )
            return

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>Brouillon envoyé sur TikTok !</b>\n"
            f"ID : <code>{html.escape(draft.publish_id)}</code>\n\n"
            "Ouvre <b>TikTok → Boîte de réception / Brouillons</b>, ajoute une "
            "<b>cover piano tendance</b> et clique sur <b>Publier</b>.",
            build_studio_actions_keyboard(category),
        )
        if update.effective_message is not None:
            await update.effective_message.reply_text(
                f"📝 <b>Description TikTok prête à copier :</b>\n\n{html.escape(caption)}",
                parse_mode=ParseMode.HTML,
            )
        return

    if len(parts) == 3 and parts[1] == "ttp" and parts[2] in _CODE_TO_CAT:
        category = _CODE_TO_CAT[parts[2]]
        tiktok = context.bot_data.get(TIKTOK_CLIENT_KEY)
        if not isinstance(tiktok, TikTokClient):
            await query.answer("TIKTOK_ACCESS_TOKEN non configuré dans .env.", show_alert=True)
            return
        host = context.bot_data.get(MEDIA_HOST_KEY)
        if not isinstance(host, GitHubPagesHost):
            await query.answer("GITHUB_PAGES_BASE_URL non configurée dans .env.", show_alert=True)
            return
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        slides = service.list_slides(category=category, active_only=True)
        local_paths = [
            Path(s.media_url)
            for s in slides
            if s.media_url and Path(s.media_url).is_file()
        ]
        if not local_paths:
            await query.answer("Aucune slide image locale à publier.", show_alert=True)
            return

        await query.answer("Publication GitHub Pages + Carrousel Photo TikTok...")
        await _safe_edit(
            query.edit_message_text,
            f"🖼️ Envoi de {len(local_paths)} slide(s) vers GitHub Pages → "
            "création du <b>carrousel Photo swipeable</b> en brouillon TikTok (30–60s)...",
            None,
        )

        top_title = slides[0].title
        generator = context.bot_data.get(AI_GENERATOR_KEY)
        ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None
        caption = await generate_tiktok_caption(slides, category, ai_gen)
        try:
            public_urls = await host.publish_slides(local_paths)
            draft = await tiktok.upload_photo_carousel_draft(
                public_urls,
                title=top_title,
                description=caption,
            )
        except (MediaHostError, TikTokAPIError) as exc:
            await _safe_edit(
                query.edit_message_text,
                f"❌ Carrousel Photo TikTok impossible : {html.escape(str(exc))}",
                build_studio_actions_keyboard(category),
            )
            return

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>Carrousel Photo swipeable envoyé en brouillon TikTok !</b>\n"
            f"Slides : {len(public_urls)} • ID : <code>{html.escape(draft.publish_id)}</code>\n\n"
            "Ouvre <b>TikTok → Boîte de réception → Notifications système</b>, "
            "ajoute une <b>cover piano tendance</b> et clique sur <b>Publier</b> !",
            build_studio_actions_keyboard(category),
        )
        if update.effective_message is not None:
            await update.effective_message.reply_text(
                f"📝 <b>Description TikTok prête à copier :</b>\n\n{html.escape(caption)}",
                parse_mode=ParseMode.HTML,
            )
        return

    await query.answer("Action studio inconnue.")
