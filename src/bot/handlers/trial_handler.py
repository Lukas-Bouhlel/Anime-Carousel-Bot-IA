"""Telegram /studio handlers for 'Le Procès d'anime' (@actumangaanime)."""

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
from bot.services.ai_generator import GeminiCarouselGenerator
from bot.services.anime_trial import (
    TrialScript,
    build_curated_trial_script,
    build_trial_video,
    fetch_character_assets,
    generate_custom_trial_script,
    get_trial_voice_id,
    list_curated_trials,
)
from bot.services.elevenlabs_client import ElevenLabsClient, ElevenLabsError
from bot.services.trial_sprites import (
    ensure_character_sprites,
    find_character_signature_sfx,
    find_character_sprites,
)
from bot.services.video_builder import VideoBuildError
from bot.services.vo_quote_finder import VOQuoteClip, fetch_vo_quote_clip

logger = logging.getLogger(__name__)
AWAITING_TRIAL_CHAR_KEY: Final[str] = "awaiting_trial_char"
AWAITING_TRIAL_MP3_KEY: Final[str] = "awaiting_trial_mp3"
_PENDING_TRIAL_SCRIPT_KEY: Final[str] = "pending_trial_script"
_PENDING_TRIAL_VO_KEY: Final[str] = "pending_trial_vo"
NADESHIKO_API_KEY_DATA: Final[str] = "nadeshiko_api_key"


def build_trial_menu_keyboard() -> InlineKeyboardMarkup:
    """Build inline picker for the 3 curated launch episodes + custom character input."""
    rows: list[list[InlineKeyboardButton]] = []
    for idx, ep in enumerate(list_curated_trials(), start=1):
        rows.append(
            [
                InlineKeyboardButton(
                    f"⚖️ Ép. {idx} : {ep.character} ({ep.anime})",
                    callback_data=f"s:tr:cur:{ep.episode_key}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("✍️ Nouveau personnage (texte)", callback_data="s:tr:custom")])
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return InlineKeyboardMarkup(rows)


def _build_trial_preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎬 Générer la vidéo MP4", callback_data="s:tr:go")],
            [InlineKeyboardButton("🎨 Générer les sprites animés", callback_data="s:tr:sprites")],
            [InlineKeyboardButton("🎙️ Remplacer par mon MP3 VO", callback_data="s:tr:mp3")],
            [InlineKeyboardButton("◀️ Retour aux épisodes", callback_data="s:trial")],
        ]
    )


def _format_trial_preview(script: TrialScript, vo_clip: VOQuoteClip | None) -> str:
    if vo_clip is not None:
        vo_line = (
            f"✅ <b>Audio VO trouvé</b> (<code>{html.escape(vo_clip.provider)}</code> · "
            f"{html.escape(vo_clip.source_label)})"
        )
        img_line = " • capture anime incluse" if vo_clip.image_bytes else ""
    else:
        vo_line = "⚠️ <b>Aucun audio VO auto trouvé</b> — envoie ton MP3 ou lance sans audio VO"
        img_line = ""
    sprites = find_character_sprites(script.character)
    if sprites.has_both:
        sprite_line = "✅ <b>Sprites animés prêts</b> (réaction + voix)"
    elif sprites.has_any:
        sprite_line = "🟡 <b>1 sprite trouvé</b> (le 2e sera généré auto via Gemini)"
    else:
        sprite_line = "✨ <b>Génération auto</b> des sprites via Gemini au montage"
    sig_sfx = find_character_signature_sfx(script.character)
    sig_lbl = script.signature_label or "Moment culte"
    if sig_sfx is not None:
        sig_line = f"✅ <b>Prêt</b> ({html.escape(sig_lbl)})"
    elif script.signature_yt_query:
        sig_line = f"✨ <b>Auto-extraction</b> ({html.escape(sig_lbl)})"
    else:
        sig_line = "—"
    tags_str = " ".join(html.escape(t) for t in script.hashtags)
    return (
        f"⚖️ <b>Le Procès d'anime — {html.escape(script.character)}</b>\n"
        f"<i>{html.escape(script.anime)}</i>\n\n"
        f"<b>Avis :</b> {html.escape(script.opinion)}\n"
        f"<b>Réplique :</b> {html.escape(script.quote_fr)}"
        + (f" (<i>{html.escape(script.quote_ja)}</i>)" if script.quote_ja else "")
        + f"\n<b>VO :</b> {vo_line}{img_line}\n"
        f"<b>Sprites :</b> {sprite_line}\n"
        f"<b>Son culte :</b> {sig_line}\n\n"
        f"<b>Titre :</b> {html.escape(script.title)}\n"
        f"<b>Hashtags :</b> {tags_str}\n"
        f"<b>Commentaire épinglé :</b> <i>{html.escape(script.pinned_comment)}</i>"
    )


def _build_trial_elevenlabs(settings: Settings) -> ElevenLabsClient | None:
    if not settings.elevenlabs_api_key:
        return None
    return ElevenLabsClient(
        api_key=settings.elevenlabs_api_key,
        voice_id=get_trial_voice_id(),
        model_id=settings.elevenlabs_model_id,
    )


async def handle_trial_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture user-typed character (and optional `| avis`) for a custom trial episode."""
    user_data = context.user_data
    if not isinstance(user_data, dict) or not user_data.get(AWAITING_TRIAL_CHAR_KEY):
        return
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings) or user.id not in settings.admin_ids:
        return
    message = update.effective_message
    if message is None or not message.text:
        return

    raw = message.text.strip()
    user_data.pop(AWAITING_TRIAL_CHAR_KEY, None)
    if "|" in raw:
        char_part, op_part = raw.split("|", 1)
        character, opinion = char_part.strip(), op_part.strip() or None
    else:
        character, opinion = raw, None

    status = await message.reply_text(
        f"⏳ Préparation du procès de <b>{html.escape(character)}</b> + recherche audio VO...",
        parse_mode=ParseMode.HTML,
    )
    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None
    script = await generate_custom_trial_script(character, opinion, generator=ai_gen)
    nade_key = context.bot_data.get(NADESHIKO_API_KEY_DATA) or settings.nadeshiko_api_key
    vo_clip = (
        await fetch_vo_quote_clip(script.vo_queries, nadeshiko_api_key=str(nade_key) if nade_key else None)
        if script.vo_queries
        else None
    )
    context.bot_data[_PENDING_TRIAL_SCRIPT_KEY] = script
    context.bot_data[_PENDING_TRIAL_VO_KEY] = vo_clip
    await status.edit_text(
        _format_trial_preview(script, vo_clip),
        parse_mode=ParseMode.HTML,
        reply_markup=_build_trial_preview_keyboard(),
    )


async def handle_trial_vo_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow the admin to override the VO exhibit audio with a Telegram MP3/voice upload."""
    user_data = context.user_data
    if not isinstance(user_data, dict) or not user_data.get(AWAITING_TRIAL_MP3_KEY):
        return
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings) or user.id not in settings.admin_ids:
        return
    message = update.effective_message
    script = context.bot_data.get(_PENDING_TRIAL_SCRIPT_KEY)
    if message is None or not isinstance(script, TrialScript):
        user_data.pop(AWAITING_TRIAL_MP3_KEY, None)
        return

    media = message.audio or message.voice or message.document
    if media is None:
        return
    user_data.pop(AWAITING_TRIAL_MP3_KEY, None)
    status = await message.reply_text("⏳ Import de ton extrait audio VO...")
    tg_file = await media.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())
    ext = ".ogg" if message.voice is not None else ".mp3"
    if message.audio is not None and message.audio.file_name:
        ext = Path(message.audio.file_name).suffix.lower() or ".mp3"
    elif message.document is not None and message.document.file_name:
        ext = Path(message.document.file_name).suffix.lower() or ".mp3"

    prev_vo = context.bot_data.get(_PENDING_TRIAL_VO_KEY)
    prev_img = prev_vo.image_bytes if isinstance(prev_vo, VOQuoteClip) else None
    prev_img_ext = prev_vo.image_ext if isinstance(prev_vo, VOQuoteClip) else ".jpg"
    vo_clip = VOQuoteClip(
        audio_bytes=raw_bytes,
        audio_ext=ext,
        source_label=script.source_label,
        text_ja=script.quote_ja,
        provider="manual",
        image_bytes=prev_img,
        image_ext=prev_img_ext,
    )
    context.bot_data[_PENDING_TRIAL_VO_KEY] = vo_clip
    await status.edit_text(
        _format_trial_preview(script, vo_clip),
        parse_mode=ParseMode.HTML,
        reply_markup=_build_trial_preview_keyboard(),
    )


async def handle_trial_callback(
    data: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    safe_edit: Callable[..., object],
    menu_keyboard: Callable[[], InlineKeyboardMarkup],
) -> bool:
    """Handle `s:trial` and `s:tr:*` callbacks. Returns True if handled."""
    if data != "s:trial" and not data.startswith("s:tr:"):
        return False
    query = update.callback_query
    if query is None:
        return False

    settings = context.bot_data.get(SETTINGS_KEY)
    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None
    nade_key_raw = context.bot_data.get(NADESHIKO_API_KEY_DATA) or (
        settings.nadeshiko_api_key if isinstance(settings, Settings) else None
    )
    nade_key = str(nade_key_raw).strip() if nade_key_raw else None

    if data == "s:trial":
        if isinstance(context.user_data, dict):
            context.user_data.pop(AWAITING_TRIAL_CHAR_KEY, None)
            context.user_data.pop(AWAITING_TRIAL_MP3_KEY, None)
        await query.answer()
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "⚖️ <b>Le Procès d'anime — Série TikTok (max 45 s)</b>\n\n"
            "Choisis un épisode vérifié (audio VO auto via <b>Immersion Kit + Nadeshiko</b>) "
            "ou tape un nouveau personnage :",
            build_trial_menu_keyboard(),
        )
        return True

    if data == "s:tr:custom":
        if isinstance(context.user_data, dict):
            context.user_data[AWAITING_TRIAL_CHAR_KEY] = True
            context.user_data.pop(AWAITING_TRIAL_MP3_KEY, None)
        await query.answer()
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "✍️ Envoie-moi le nom du personnage (et optionnellement ton avis après <code>|</code>).\n"
            "<i>Ex : Lelouch | Ses méthodes étaient trop cruelles</i>",
            InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Retour", callback_data="s:trial")]]),
        )
        return True

    if data.startswith("s:tr:cur:"):
        ep_key = data.split(":")[-1]
        if ep_key not in {"light", "eren", "itachi"}:
            await query.answer("Épisode inconnu.", show_alert=True)
            return True
        await query.answer("Recherche de l'extrait VO...")
        script = build_curated_trial_script(ep_key)
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🔎 Recherche de la réplique VO de <b>{html.escape(script.character)}</b> "
            "(Immersion Kit v2 → Nadeshiko)...",
            None,
        )
        vo_clip = await fetch_vo_quote_clip(script.vo_queries, nadeshiko_api_key=nade_key)
        context.bot_data[_PENDING_TRIAL_SCRIPT_KEY] = script
        context.bot_data[_PENDING_TRIAL_VO_KEY] = vo_clip
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            _format_trial_preview(script, vo_clip),
            _build_trial_preview_keyboard(),
        )
        return True

    if data == "s:tr:sprites":
        script_obj = context.bot_data.get(_PENDING_TRIAL_SCRIPT_KEY)
        vo_obj = context.bot_data.get(_PENDING_TRIAL_VO_KEY)
        if not isinstance(script_obj, TrialScript):
            await query.answer("Session expirée, relance Le Procès d'anime.", show_alert=True)
            return True
        if ai_gen is None and not (isinstance(settings, Settings) and settings.gemini_api_key):
            await query.answer("GEMINI_API_KEY manquante dans .env.", show_alert=True)
            return True
        await query.answer("Génération des sprites animés...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🎨 Génération des sprites animés (réaction + voix) pour <b>{html.escape(script_obj.character)}</b>...",
            None,
        )
        portrait_bytes, _ = await fetch_character_assets(script_obj.character, script_obj.anime)
        await ensure_character_sprites(
            script_obj.character,
            script_obj.anime,
            portrait_bytes=portrait_bytes,
            generator=ai_gen,
            api_key=settings.gemini_api_key if isinstance(settings, Settings) else None,
            image_model=settings.gemini_image_model if isinstance(settings, Settings) else "gemini-3.1-flash-image",
            auto_generate=True,
        )
        vo_clip = vo_obj if isinstance(vo_obj, VOQuoteClip) else None
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            _format_trial_preview(script_obj, vo_clip),
            _build_trial_preview_keyboard(),
        )
        return True

    if data == "s:tr:mp3":
        if isinstance(context.user_data, dict):
            context.user_data[AWAITING_TRIAL_MP3_KEY] = True
        await query.answer()
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🎙️ Envoie-moi maintenant un fichier audio (<b>MP3 / WAV / note vocale</b>) "
            "pour remplacer la pièce à conviction VO.",
            InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Retour", callback_data="s:trial")]]),
        )
        return True

    if data == "s:tr:go":
        script_obj = context.bot_data.get(_PENDING_TRIAL_SCRIPT_KEY)
        vo_obj = context.bot_data.get(_PENDING_TRIAL_VO_KEY)
        if not isinstance(script_obj, TrialScript):
            await query.answer("Session expirée, relance Le Procès d'anime.", show_alert=True)
            return True
        if not isinstance(settings, Settings):
            await query.answer("Configuration manquante.", show_alert=True)
            return True
        eleven = _build_trial_elevenlabs(settings)
        if eleven is None:
            await query.answer("ELEVEN_LABS_API_KEY manquante dans .env.", show_alert=True)
            return True

        vo_clip = vo_obj if isinstance(vo_obj, VOQuoteClip) else None
        await query.answer("Montage Le Procès d'anime lancé...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🎬 Montage de <b>Le Procès de {html.escape(script_obj.character)}</b>...\n"
            "<i>Tribunal gothique • Sprites animés • Balance & Marteau • Musique continue • ≤ 45 s</i>",
            None,
        )
        try:
            result = await build_trial_video(
                script_obj,
                elevenlabs=eleven,
                generator=ai_gen,
                vo_clip=vo_clip,
                nadeshiko_api_key=nade_key,
            )
        except (ElevenLabsError, VideoBuildError) as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Vidéo impossible : {html.escape(str(exc)[:260])}",
                menu_keyboard(),
            )
            return True
        except Exception as exc:
            logger.exception("Trial video build failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur inattendue : {html.escape(str(exc)[:220])}",
                menu_keyboard(),
            )
            return True

        msg = update.effective_message
        size_mb = result.mp4_path.stat().st_size / (1024 * 1024)
        tags_str = " ".join(html.escape(t) for t in result.script.hashtags)
        vo_tag = result.vo_provider or "aucune VO"
        caption = (
            f"⚖️ <b>{html.escape(result.script.title)}</b>\n"
            f"⏱ {result.duration_s:.1f}s • VO : {html.escape(vo_tag)} ({html.escape(result.vo_source_label)})\n\n"
            f"{html.escape(result.script.description)}\n\n"
            f"{tags_str}\n\n"
            f"📌 <b>Commentaire à épingler :</b>\n<i>{html.escape(result.script.pinned_comment)}</i>"
        )
        if msg is not None:
            try:
                with result.mp4_path.open("rb") as video_fh:
                    await msg.reply_video(
                        video=video_fh,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        supports_streaming=True,
                        read_timeout=180,
                        write_timeout=180,
                        connect_timeout=30,
                    )
            except Exception as exc:
                logger.exception("Failed to upload trial video (%0.1f MB)", size_mb)
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    f"⚠️ Vidéo générée (<b>{size_mb:.1f} Mo</b>) mais envoi Telegram échoué : "
                    f"{html.escape(str(exc)[:180])}\n"
                    f"Fichier local : <code>{html.escape(str(result.mp4_path))}</code>",
                    menu_keyboard(),
                )
                return True
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"✅ <b>Le Procès d'anime prêt et envoyé !</b> ({size_mb:.1f} Mo · VO : {html.escape(vo_tag)})",
            menu_keyboard(),
        )
        return True

    return False
