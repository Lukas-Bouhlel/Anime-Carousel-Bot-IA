"""Handlers for extended viral /studio formats (Story, Quiz, VS Debate, Reco, Reel, HD PNG)."""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from typing import Final

from bot.config.settings import Settings
from bot.handlers.admin import AI_GENERATOR_KEY, SETTINGS_KEY
from bot.handlers.commands import SERVICE_KEY, send_carousel
from bot.models.slide import Category
from bot.services.ai_generator import GeminiCarouselGenerator
from bot.services.carousel_service import CarouselService
from bot.services.debate_generator import DebateSlideRenderer, fetch_debate_matchups
from bot.services.elevenlabs_client import ElevenLabsClient, ElevenLabsError
from bot.services.narrated_video import (
    generate_carousel_narrated_video,
    generate_standalone_narrated_video,
)
from bot.services.quiz_generator import QuizSlideRenderer, fetch_quiz_rounds
from bot.services.reco_generator import RECO_MOODS, RecoSlideRenderer, fetch_reco_pack
from bot.services.story_generator import StorySlideRenderer, generate_true_story
from bot.services.tiktok_client import TikTokAPIError, TikTokClient
from bot.services.video_builder import CarouselVideoBuilder, VideoBuildError

logger = logging.getLogger(__name__)
ELEVENLABS_CLIENT_KEY: Final[str] = "elevenlabs_client"


def build_reco_mood_keyboard() -> InlineKeyboardMarkup:
    """Build mood selector buttons for '3 Anime à voir'."""
    moods = list(RECO_MOODS.values())
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(moods), 2):
        row = [
            InlineKeyboardButton(
                f"{m.emoji} {m.label}",
                callback_data=f"s:reco:{m.code}",
            )
            for m in moods[i : i + 2]
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return InlineKeyboardMarkup(rows)


async def handle_extra_studio_callback(
    data: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    safe_edit: Callable[..., object],
    code_to_cat: dict[str, Category],
    actions_keyboard: Callable[[Category], InlineKeyboardMarkup],
    menu_keyboard: Callable[[], InlineKeyboardMarkup],
) -> bool:
    """Handle `s:story`, `s:quiz`, `s:debate`, `s:reco*`, `s:reel:*`, `s:hd:*`.

    Returns `True` if handled, `False` otherwise.
    """
    query = update.callback_query
    if query is None:
        return False

    settings = context.bot_data.get(SETTINGS_KEY)
    media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
    service = context.bot_data.get(SERVICE_KEY)
    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None

    if data == "s:voice":
        eleven = context.bot_data.get(ELEVENLABS_CLIENT_KEY)
        if not isinstance(eleven, ElevenLabsClient):
            await query.answer("ELEVEN_LABS_API_KEY manquante dans .env.", show_alert=True)
            return True
        await query.answer("Création Vidéo Voix Off + Sous-titres...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🎙️ <b>Vidéo TikTok Voix Off en cours</b>...\n"
            "1/3 Script viral Gemini • 2/3 Voix ElevenLabs + timestamps • 3/3 Sous-titres karaoké & MP4 9:16",
            None,
        )
        try:
            result = await generate_standalone_narrated_video(elevenlabs=eleven, generator=ai_gen)
        except (ElevenLabsError, VideoBuildError) as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Vidéo Voix Off impossible : {html.escape(str(exc)[:260])}",
                menu_keyboard(),
            )
            return True
        except Exception as exc:
            logger.exception("Standalone narrated video failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur inattendue : {html.escape(str(exc)[:220])}",
                menu_keyboard(),
            )
            return True

        fb_note = "\n<i>(Voix de secours Liam utilisée car la voix choisie nécessite un plan payant API.)</i>" if result.voice_fallback_used else ""
        clip_note = " • Clips locaux" if result.used_local_clips else " • Visuels HD Ken Burns"
        music_note = f" • ♪ {html.escape(result.music_name)}" if result.music_name else ""
        msg = update.effective_message
        if msg is not None:
            await msg.reply_video(
                video=result.mp4_path.read_bytes(),
                caption=(
                    f"🎙️ <b>{html.escape(result.title)}</b>\n"
                    f"⏱ {result.duration_s:.1f}s{clip_note}{music_note} • Sous-titres karaoké{fb_note}"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        # Optional auto-push hint & keep menu ready
        tiktok = context.bot_data.get("tiktok_client")
        draft_note = ""
        if isinstance(tiktok, TikTokClient):
            try:
                draft = await tiktok.upload_draft(result.mp4_path)
                draft_note = f"\n✅ Envoyée aussi en <b>brouillon TikTok</b> : <code>{html.escape(draft.publish_id)}</code>"
            except TikTokAPIError as exc:
                draft_note = f"\n⚠️ Brouillon TikTok ignoré : {html.escape(str(exc)[:140])}"
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"✅ <b>Vidéo Voix Off prête !</b>{draft_note}{fb_note}",
            menu_keyboard(),
        )
        return True

    if data == "s:story":
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        await query.answer("Création de l'Histoire Vraie (4 slides)...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "📖 Recherche d'une <b>histoire vraie</b> documentée + visuels HD (Real-ESRGAN)...",
            None,
        )
        try:
            pack = await generate_true_story(ai_gen)
            paths = StorySlideRenderer(media_dir=media_dir).render_pack_to_files(pack)
        except Exception as exc:
            logger.exception("True story generation failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur Histoire Vraie : {html.escape(str(exc)[:200])}",
                menu_keyboard(),
            )
            return True

        prev = service.list_slides(category=Category.ANECDOTE, active_only=False)
        for content, media_path in zip(pack.slides, paths, strict=True):
            service.create_slide(
                category=Category.ANECDOTE,
                title=f"Histoire vraie : {pack.anime_title} — {content.headline}"[:110],
                description=content.body,
                media_url=media_path,
                action_url=pack.source_url,
                action_label="Fiche AniList" if pack.source_url else None,
            )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"📖 <b>Histoire vraie prête</b> : <b>{html.escape(pack.anime_title)}</b> (4 slides 1080×1920 HD) !",
            actions_keyboard(Category.ANECDOTE),
        )
        await send_carousel(update, context, category=Category.ANECDOTE, start_index=0)
        return True

    if data == "s:quiz":
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        await query.answer("Création du Quiz Anime (6 slides)...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "❓ Sélection de 3 anime cultes + floutage question & révélation 4K...",
            None,
        )
        try:
            rounds = await fetch_quiz_rounds(rounds=3)
            if not rounds:
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    "⚠️ Impossible de récupérer des anime pour le quiz.",
                    menu_keyboard(),
                )
                return True
            rendered = QuizSlideRenderer(media_dir=media_dir).render_rounds_to_files(rounds)
        except Exception as exc:
            logger.exception("Quiz generation failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur Quiz : {html.escape(str(exc)[:200])}",
                menu_keyboard(),
            )
            return True

        prev = service.list_slides(category=Category.ANECDOTE, active_only=False)
        for idx, (rnd, q_path, a_path) in enumerate(rendered, start=1):
            service.create_slide(
                category=Category.ANECDOTE,
                title=f"Quiz Anime #{idx} — Devine l'affiche !",
                description=f"Indices : {rnd.genre_label}, {rnd.year or '?'}, {rnd.studio or '?'}.",
                media_url=q_path,
                action_url=rnd.source_url,
                action_label="Fiche AniList" if rnd.source_url else None,
            )
            service.create_slide(
                category=Category.ANECDOTE,
                title=f"Réponse Quiz #{idx} : {rnd.title}",
                description=f"Note AniList : {rnd.score or '?'}/100 • {rnd.year or '?'}",
                media_url=a_path,
                action_url=rnd.source_url,
                action_label="Fiche AniList" if rnd.source_url else None,
            )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"❓ <b>Quiz Anime prêt</b> : {len(rendered)} manches (<b>{len(rendered) * 2} slides</b> 1080×1920 HD) !",
            actions_keyboard(Category.ANECDOTE),
        )
        await send_carousel(update, context, category=Category.ANECDOTE, start_index=0)
        return True

    if data == "s:debate":
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        await query.answer("Création des Duels VS (3 slides)...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "⚔️ Sélection de 3 duels mythiques + rendu split-screen diagonal HD...",
            None,
        )
        try:
            matchups = await fetch_debate_matchups(count=3)
            if not matchups:
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    "⚠️ Impossible de créer des duels VS pour le moment.",
                    menu_keyboard(),
                )
                return True
            paths = DebateSlideRenderer(media_dir=media_dir).render_matchups_to_files(matchups)
        except Exception as exc:
            logger.exception("Debate generation failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur Duel VS : {html.escape(str(exc)[:200])}",
                menu_keyboard(),
            )
            return True

        prev = service.list_slides(category=Category.ANECDOTE, active_only=False)
        for matchup, m_path in zip(matchups, paths, strict=True):
            service.create_slide(
                category=Category.ANECDOTE,
                title=f"{matchup.left.name} VS {matchup.right.name}"[:110],
                description=f"{matchup.question} ({matchup.left.anime_title} vs {matchup.right.anime_title})",
                media_url=m_path,
                action_url=matchup.left.source_url,
                action_label="Fiche AniList" if matchup.left.source_url else None,
            )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"⚔️ <b>{len(matchups)} Duel(s) VS prêt(s)</b> (split-screen HD 1080×1920) !",
            actions_keyboard(Category.ANECDOTE),
        )
        await send_carousel(update, context, category=Category.ANECDOTE, start_index=0)
        return True

    if data == "s:reco":
        await query.answer()
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🔥 <b>3 Anime à Voir</b>\nChoisis l'ambiance pour générer ta sélection (1 couverture + 3 fiches HD) :",
            build_reco_mood_keyboard(),
        )
        return True

    if data.startswith("s:reco:"):
        mood_code = data.split(":")[-1]
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        mood_obj = RECO_MOODS.get(mood_code)
        if mood_obj is None:
            await query.answer("Ambiance inconnue.", show_alert=True)
            return True
        await query.answer(f"Sélection {mood_obj.label}...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"{mood_obj.emoji} Sélection de <b>3 anime « {html.escape(mood_obj.label)} »</b> (note ≥ 78, HD)...",
            None,
        )
        try:
            mood, items = await fetch_reco_pack(mood_code, count=3, generator=ai_gen)
            if not items:
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    "⚠️ Aucune recommandation trouvée pour cette ambiance.",
                    menu_keyboard(),
                )
                return True
            cover_path, item_paths = RecoSlideRenderer(media_dir=media_dir).render_pack_to_files(mood, items)
        except Exception as exc:
            logger.exception("Reco generation failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur Recommandations : {html.escape(str(exc)[:200])}",
                menu_keyboard(),
            )
            return True

        prev = service.list_slides(category=Category.ANECDOTE, active_only=False)
        service.create_slide(
            category=Category.ANECDOTE,
            title=f"3 Anime à voir — {mood.label}",
            description=mood.cover_headline,
            media_url=cover_path,
        )
        for item, ipath in zip(items, item_paths, strict=True):
            service.create_slide(
                category=Category.ANECDOTE,
                title=f"Sélection : {item.title}"[:110],
                description=f"{item.pitch_fr}\n(Note AniList : {item.score or '?'}/100)",
                media_url=ipath,
                action_url=item.source_url,
                action_label="Fiche AniList" if item.source_url else None,
            )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"{mood.emoji} <b>Sélection « {html.escape(mood.label)} » prête</b> (1 couverture + {len(items)} fiches HD) !",
            actions_keyboard(Category.ANECDOTE),
        )
        await send_carousel(update, context, category=Category.ANECDOTE, start_index=0)
        return True

    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "vo" and parts[2] in code_to_cat:
        category = code_to_cat[parts[2]]
        eleven = context.bot_data.get(ELEVENLABS_CLIENT_KEY)
        if not isinstance(eleven, ElevenLabsClient):
            await query.answer("ELEVEN_LABS_API_KEY manquante dans .env.", show_alert=True)
            return True
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        slides = service.list_slides(category=category, active_only=True)
        if not slides:
            await query.answer("Aucune slide à narrer.", show_alert=True)
            return True

        await query.answer("Génération Vidéo Voix Off + Sous-titres...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🎙️ Narration <b>{html.escape(category.label)}</b> (ElevenLabs + sous-titres karaoké MP4)...",
            None,
        )
        try:
            result = await generate_carousel_narrated_video(
                slides, category, elevenlabs=eleven, generator=ai_gen
            )
        except (ElevenLabsError, VideoBuildError) as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Vidéo Voix Off impossible : {html.escape(str(exc)[:260])}",
                actions_keyboard(category),
            )
            return True

        fb_note = "\n<i>(Voix de secours Liam utilisée car la voix choisie nécessite un plan payant API.)</i>" if result.voice_fallback_used else ""
        music_note = f" • ♪ {html.escape(result.music_name)}" if result.music_name else ""
        msg = update.effective_message
        if msg is not None:
            await msg.reply_video(
                video=result.mp4_path.read_bytes(),
                caption=(
                    f"🎙️ <b>{html.escape(category.label)}</b> — Voix off ElevenLabs + sous-titres karaoké "
                    f"({result.duration_s:.1f}s){music_note}{fb_note}"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"✅ Vidéo Voix Off envoyée pour <b>{html.escape(category.label)}</b> !{fb_note}",
            actions_keyboard(category),
        )
        return True

    if len(parts) == 3 and parts[1] == "reel" and parts[2] in code_to_cat:
        category = code_to_cat[parts[2]]
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        slides = service.list_slides(category=category, active_only=True)
        local_paths = [Path(s.media_url) for s in slides if s.media_url and Path(s.media_url).is_file()]
        if not local_paths:
            await query.answer("Aucune slide image locale à animer.", show_alert=True)
            return True

        builder = context.bot_data.get("video_builder")
        if not isinstance(builder, CarouselVideoBuilder):
            builder = CarouselVideoBuilder()

        await query.answer("Montage Reel Animé 9:16...")
        music = builder.pick_music_for_anime(f"{slides[0].title} {slides[0].description}")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🎥 Rendu <b>Reel Animé MP4</b> ({len(local_paths)} slides • Ken Burns + transitions + barre rouge)...",
            None,
        )
        try:
            mp4_path = await builder.build_dynamic_reel_mp4(local_paths, music_path=music)
        except VideoBuildError as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Export Reel impossible : {html.escape(str(exc))}",
                actions_keyboard(category),
            )
            return True

        msg = update.effective_message
        if msg is not None:
            await msg.reply_video(
                video=mp4_path.read_bytes(),
                caption=(
                    f"🎥 <b>{html.escape(category.label)}</b> — Reel Animé 1080×1920 prêt pour TikTok !\n"
                    "<i>(Ken Burns + transitions xfade + barre de progression)</i>"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"✅ Reel Animé MP4 envoyé pour <b>{html.escape(category.label)}</b> !",
            actions_keyboard(category),
        )
        return True

    if len(parts) == 3 and parts[1] == "hd" and parts[2] in code_to_cat:
        category = code_to_cat[parts[2]]
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        slides = service.list_slides(category=category, active_only=True)
        local_paths = [Path(s.media_url) for s in slides if s.media_url and Path(s.media_url).is_file()]
        if not local_paths:
            await query.answer("Aucune slide image locale à envoyer.", show_alert=True)
            return True
        await query.answer(f"Envoi de {len(local_paths)} PNG HD sans compression...")
        msg = update.effective_message
        if msg is not None:
            for idx, p in enumerate(local_paths[:10], start=1):
                await msg.reply_document(
                    document=p.read_bytes(),
                    filename=f"{category.value}_{idx:02d}_1080x1920.png",
                    caption=f"Slide {idx}/{len(local_paths)} (PNG HD sans compression)" if idx == 1 else None,
                )
        return True

    return False
