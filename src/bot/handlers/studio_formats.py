"""Handlers for the new /studio pillars ('Attentes 2027' & '1 Actu en 30s') + exports."""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Final

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from bot.config.settings import Settings
from bot.handlers.admin import AI_GENERATOR_KEY, SETTINGS_KEY
from bot.handlers.commands import SERVICE_KEY, send_carousel
from bot.models.slide import Category
from bot.services.actu_30s import (
    Actu30Candidate,
    build_actu_30s_video,
    fetch_hot_announcements,
    search_announcements,
)
from bot.services.ai_generator import GeminiCarouselGenerator
from bot.services.carousel_service import CarouselService
from bot.services.elevenlabs_client import ElevenLabsClient, ElevenLabsError
from bot.services.expected_2027 import Expected2027Renderer, fetch_expected_2027
from bot.services.narrated_video import generate_carousel_narrated_video, list_background_music
from bot.services.tiktok_client import TikTokAPIError, TikTokClient
from bot.services.video_builder import CarouselVideoBuilder, VideoBuildError

logger = logging.getLogger(__name__)
ELEVENLABS_CLIENT_KEY: Final[str] = "elevenlabs_client"
_PENDING_ACTU30_KEY: Final[str] = "pending_actu30_candidates"
_PENDING_ACTU30_SONGS_KEY: Final[str] = "pending_actu30_songs"
AWAITING_ACTU30_SEARCH_KEY: Final[str] = "awaiting_actu30_search"


def _build_actu30_list_markup(items: list[Actu30Candidate]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, cand in enumerate(items[:25]):
        tag = "OFF" if cand.is_official else "ANN"
        icon = "🎬" if cand.trailer_id else "⚡"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{icon} [{tag}] {cand.title[:34]}",
                    callback_data=f"s:a30ok:{idx}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("🔍 Rechercher un anime", callback_data="s:a30search")])
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return InlineKeyboardMarkup(rows)


def _build_actu30_music_markup(cand_idx: int, tracks: list[Path]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for m_idx, track in enumerate(tracks[:10]):
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎵 {track.name[:34]}",
                    callback_data=f"s:a30m:{cand_idx}:{m_idx}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("🎲 Musique aléatoire", callback_data=f"s:a30m:{cand_idx}:r")])
    rows.append([InlineKeyboardButton("◀️ Retour aux annonces", callback_data="s:actu30")])
    return InlineKeyboardMarkup(rows)


async def _run_actu30_generation(
    cand: Actu30Candidate,
    chosen_music: Path | None,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    safe_edit: Callable[..., object],
    menu_keyboard: Callable[[], InlineKeyboardMarkup],
    ai_gen: GeminiCarouselGenerator | None,
) -> None:
    query = update.callback_query
    if query is None:
        return
    eleven = context.bot_data.get(ELEVENLABS_CLIENT_KEY)
    if not isinstance(eleven, ElevenLabsClient):
        await query.answer("ELEVEN_LABS_API_KEY manquante dans .env.", show_alert=True)
        return
    music_lbl = html.escape(chosen_music.name) if chosen_music is not None else "aléatoire"
    await query.answer("Montage 1 Actu en 30s lancé...")
    await safe_edit(  # type: ignore[misc]
        query.edit_message_text,
        f"⚡ <b>1 Actu en 30s : {html.escape(cand.title)}</b>\n"
        f"♪ Musique : <code>{music_lbl}</code>\n"
        "1/3 Script + extrait trailer • 2/3 Couverture + Trailer continu (muet) + Fermeture • 3/3 Voix & Karaoké",
        None,
    )
    try:
        result = await build_actu_30s_video(
            cand,
            elevenlabs=eleven,
            generator=ai_gen,
            music_path=chosen_music,
            include_trailer_excerpt=True,
        )
    except (ElevenLabsError, VideoBuildError) as exc:
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"❌ Vidéo 30s impossible : {html.escape(str(exc)[:260])}",
            menu_keyboard(),
        )
        return
    except Exception as exc:
        logger.exception("Actu 30s generation failed")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"❌ Erreur inattendue : {html.escape(str(exc)[:220])}",
            menu_keyboard(),
        )
        return

    fb_note = (
        "\n<i>(Voix de secours Liam utilisée car la voix choisie nécessite un plan payant API.)</i>"
        if result.voice_fallback_used
        else ""
    )
    if result.used_trailer_clips:
        src_note = "Trailer officiel en continu (muet)"
    elif result.used_local_clips:
        src_note = "Clips locaux coupés du son + visuels HD"
    else:
        src_note = "Visuels officiels HD (zoom lent)"
    if result.music_name and result.music_bpm:
        music_note = (
            f" • ♪ {html.escape(result.music_name)} "
            f"({result.music_bpm:.0f} BPM • drop @{result.music_start_s:.0f}s)"
        )
    elif result.music_name:
        music_note = f" • ♪ {html.escape(result.music_name)}"
    else:
        music_note = ""
    struct_line = (
        f"<i>Structure : Couverture • Trailer + infos • Extrait trailer pur ({result.excerpt_duration_s:.1f}s) • « Ton avis ? »</i>"
        if result.excerpt_duration_s > 0.0
        else "<i>Structure : 0–3s Couverture • Trailer continu (muet) • 26–30s « Ton avis ? »</i>"
    )
    msg = update.effective_message
    details_part = "" if result.used_trailer_clips else f"{result.body_shot_count} plans détails • "
    if msg is not None:
        await msg.reply_video(
            video=result.mp4_path.read_bytes(),
            caption=(
                f"⚡ <b>1 Actu en 30s — {html.escape(result.title)}</b>\n"
                f"⏱ {result.duration_s:.1f}s • {details_part}"
                f"{src_note}{music_note}\n"
                f"{struct_line}"
                f"{fb_note}"
            ),
            parse_mode=ParseMode.HTML,
            supports_streaming=True,
        )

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
        f"✅ <b>Vidéo 1 Actu en 30s prête !</b>{draft_note}{fb_note}",
        menu_keyboard(),
    )


async def handle_actu30_search_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle admin free-text anime search after tapping '🔍 Rechercher un anime'."""
    user_data = context.user_data
    if not isinstance(user_data, dict) or not user_data.get(AWAITING_ACTU30_SEARCH_KEY):
        return
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings) or user.id not in settings.admin_ids:
        return
    message = update.effective_message
    if message is None or not message.text:
        return

    user_data.pop(AWAITING_ACTU30_SEARCH_KEY, None)
    query_text = message.text.strip()
    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None

    status_msg = await message.reply_text(
        f"🔍 Recherche de <b>{html.escape(query_text)}</b> sur AniList...",
        parse_mode=ParseMode.HTML,
    )
    results = await search_announcements(query_text, limit=8, generator=ai_gen)
    if not results:
        await status_msg.edit_text(
            f"⚠️ Aucun anime trouvé pour <b>{html.escape(query_text)}</b>.\nEssaie le titre anglais ou romaji.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔍 Nouvelle recherche", callback_data="s:a30search")],
                    [InlineKeyboardButton("◀️ Retour", callback_data="s:actu30")],
                ]
            ),
        )
        return

    context.bot_data[_PENDING_ACTU30_KEY] = results
    await status_msg.edit_text(
        f"🔍 Résultats pour <b>{html.escape(query_text)}</b> (🎬 = trailer vidéo auto) :",
        parse_mode=ParseMode.HTML,
        reply_markup=_build_actu30_list_markup(results),
    )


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
    """Handle `s:2027`, `s:actu30`, `s:a30ok:*`, `s:vo:*`, `s:reel:*`, `s:hd:*`.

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

    if data == "s:2027":
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return True
        await query.answer("Génération Attentes 2027 (Top 5)...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🔥 Collecte des <b>5 animes les plus attendus de 2027</b> (AniList + Kitsu HD + Real-ESRGAN)...\n"
            "Rendu : 1 couverture mosaïque + 5 affiches cinéma 1080×1920",
            None,
        )
        try:
            items = await fetch_expected_2027(year=2027, limit=5, generator=ai_gen)
            if not items:
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    "⚠️ Aucune sortie 2027 trouvée sur AniList pour le moment.",
                    menu_keyboard(),
                )
                return True
            renderer = Expected2027Renderer(media_dir=media_dir)
            cover_path, item_paths = renderer.render_pack_to_files(items, year=2027)
            outro_path = renderer.render_outro_to_file(items, year=2027)
        except Exception as exc:
            logger.exception("Expected 2027 generation failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur Attentes 2027 : {html.escape(str(exc)[:220])}",
                menu_keyboard(),
            )
            return True

        prev = service.list_slides(category=Category.TOP_MOIS, active_only=False)
        service.create_slide(
            category=Category.TOP_MOIS,
            title="Attentes 2027 — Les 5 animes à surveiller",
            description="Les 5 sorties anime les plus attendues de 2027 (dates officielles et annoncées).",
            media_url=cover_path,
        )
        for item, ipath in zip(items, item_paths, strict=True):
            status_tag = "OFFICIEL" if item.is_official else "ANNONCÉ"
            studio_txt = f" • {item.studio}" if item.studio else ""
            service.create_slide(
                category=Category.TOP_MOIS,
                title=f"#{item.rank} {item.title}"[:110],
                description=f"{item.pitch_fr}\n({item.date_label} • {status_tag}{studio_txt})",
                media_url=ipath,
                action_url=item.source_url,
                action_label="Fiche AniList" if item.source_url else None,
            )
        service.create_slide(
            category=Category.TOP_MOIS,
            title="Abonne-toi — @actumangaanime",
            description="Et toi, quelles sont tes attentes pour 2027 ? Like & enregistre pour ne rien rater !",
            media_url=outro_path,
        )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🔥 <b>Attentes 2027 prêt</b> : 1 couverture + <b>{len(items)} slides HD</b> + 1 slide Abonne-toi !",
            actions_keyboard(Category.TOP_MOIS),
        )
        await send_carousel(update, context, category=Category.TOP_MOIS, start_index=0)
        return True

    if data == "s:actu30":
        await query.answer("Recherche des grosses annonces...")
        await _safe_edit_msg(
            safe_edit,
            query.edit_message_text,
            "⚡ Recherche des <b>annonces anime chaudes</b> sur AniList...",
            None,
        )
        hot_items = await fetch_hot_announcements(limit=25)
        if not hot_items:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                "⚠️ Aucune annonce chaude trouvée pour le moment.",
                menu_keyboard(),
            )
            return True

        context.bot_data[_PENDING_ACTU30_KEY] = hot_items
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "⚡ <b>1 Actu en 30s (Vidéo TikTok)</b>\n"
            "Choisis l'annonce à monter (🎬 = trailer vidéo + extrait pur en fin) :\n"
            "<i>Couverture • Trailer + infos • Extrait trailer (~5.5s) • « Ton avis ? »</i>",
            _build_actu30_list_markup(hot_items),
        )
        return True

    if data == "s:a30search":
        await query.answer()
        if isinstance(context.user_data, dict):
            context.user_data[AWAITING_ACTU30_SEARCH_KEY] = True
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🔍 <b>Rechercher un anime</b>\n"
            "Envoie-moi son nom (français, anglais ou japonais) :\n"
            "<i>Ex : Les Carnets de l'Apothicaire • Apothecary Diaries • Dandadan</i>",
            InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Retour", callback_data="s:actu30")]]),
        )
        return True

    if data.startswith("s:a30ok:"):
        raw_idx = data.split(":")[-1]
        cands_obj = context.bot_data.get(_PENDING_ACTU30_KEY)
        if not raw_idx.isdigit() or not isinstance(cands_obj, list):
            await query.answer("Session expirée, relance ⚡ 1 Actu en 30s.", show_alert=True)
            return True
        idx = int(raw_idx)
        if idx >= len(cands_obj) or not isinstance(cands_obj[idx], Actu30Candidate):
            await query.answer("Annonce introuvable.", show_alert=True)
            return True
        cand = cands_obj[idx]
        tracks = list_background_music()
        if len(tracks) >= 2:
            context.bot_data[_PENDING_ACTU30_SONGS_KEY] = tracks
            await query.answer()
            studio_txt = f" • {html.escape(cand.studio)}" if cand.studio else ""
            tr_txt = " • 🎬 Trailer + extrait pur (~5.5s)" if cand.trailer_id else " • Visuels HD"
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"⚡ <b>{html.escape(cand.title)}</b>\n"
                f"<i>{html.escape(cand.date_label)}{studio_txt}{tr_txt}</i>\n\n"
                "Choisis la musique de fond :",
                _build_actu30_music_markup(idx, tracks),
            )
            return True
        await _run_actu30_generation(
            cand,
            tracks[0] if tracks else None,
            update,
            context,
            safe_edit=safe_edit,
            menu_keyboard=menu_keyboard,
            ai_gen=ai_gen,
        )
        return True

    if data.startswith("s:a30m:"):
        m_parts = data.split(":")
        cands_obj = context.bot_data.get(_PENDING_ACTU30_KEY)
        songs_obj = context.bot_data.get(_PENDING_ACTU30_SONGS_KEY)
        if len(m_parts) != 4 or not m_parts[2].isdigit() or not isinstance(cands_obj, list):
            await query.answer("Session expirée, relance ⚡ 1 Actu en 30s.", show_alert=True)
            return True
        idx = int(m_parts[2])
        if idx >= len(cands_obj) or not isinstance(cands_obj[idx], Actu30Candidate):
            await query.answer("Annonce introuvable.", show_alert=True)
            return True
        cand = cands_obj[idx]
        chosen_music: Path | None = None
        if m_parts[3] != "r":
            if not m_parts[3].isdigit() or not isinstance(songs_obj, list):
                await query.answer("Liste musiques expirée.", show_alert=True)
                return True
            m_idx = int(m_parts[3])
            if m_idx >= len(songs_obj) or not isinstance(songs_obj[m_idx], Path):
                await query.answer("Musique introuvable.", show_alert=True)
                return True
            chosen_music = songs_obj[m_idx]
        await _run_actu30_generation(
            cand,
            chosen_music,
            update,
            context,
            safe_edit=safe_edit,
            menu_keyboard=menu_keyboard,
            ai_gen=ai_gen,
        )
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
            result_vo = await generate_carousel_narrated_video(
                slides, category, elevenlabs=eleven, generator=ai_gen
            )
        except (ElevenLabsError, VideoBuildError) as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Vidéo Voix Off impossible : {html.escape(str(exc)[:260])}",
                actions_keyboard(category),
            )
            return True

        fb_note = (
            "\n<i>(Voix de secours Liam utilisée car la voix choisie nécessite un plan payant API.)</i>"
            if result_vo.voice_fallback_used
            else ""
        )
        music_note = f" • ♪ {html.escape(result_vo.music_name)}" if result_vo.music_name else ""
        msg = update.effective_message
        if msg is not None:
            await msg.reply_video(
                video=result_vo.mp4_path.read_bytes(),
                caption=(
                    f"🎙️ <b>{html.escape(category.label)}</b> — Voix off ElevenLabs + sous-titres karaoké "
                    f"({result_vo.duration_s:.1f}s){music_note}{fb_note}"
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


async def _safe_edit_msg(
    safe_edit: Callable[..., object],
    edit_fn: object,
    text: str,
    markup: InlineKeyboardMarkup | None,
) -> None:
    await safe_edit(edit_fn, text, markup)  # type: ignore[misc]
