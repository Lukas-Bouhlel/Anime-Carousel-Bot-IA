"""Telegram /studio handlers for 'Dilemmes Anime (Choix %)' videos."""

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
from bot.services.dilemma_video import (
    AnimeDilemma,
    build_dilemma_video,
    download_youtube_audio,
    extract_youtube_video_id,
    generate_dilemmas,
)
from bot.services.elevenlabs_client import ElevenLabsClient, ElevenLabsError
from bot.services.narrated_video import list_background_music
from bot.services.video_builder import VideoBuildError

logger = logging.getLogger(__name__)
AWAITING_DILEMMA_YT_KEY: Final[str] = "awaiting_dilemma_yt"
_PENDING_DILEMMAS_KEY: Final[str] = "pending_dilemmas"
_PENDING_DILEMMA_MUSIC_KEY: Final[str] = "pending_dilemma_music"
_PENDING_DILEMMA_SONGS_KEY: Final[str] = "pending_dilemma_songs"
_ELEVENLABS_KEY: Final[str] = "elevenlabs_client"


def build_dilemma_music_keyboard(tracks: list[Path]) -> InlineKeyboardMarkup:
    """Build music-choice buttons (YouTube link via text, local MP3s, or no music)."""
    rows: list[list[InlineKeyboardButton]] = []
    for idx, tr in enumerate(tracks[:6]):
        rows.append([InlineKeyboardButton(f"🎵 {tr.name[:32]}", callback_data=f"s:dlm:l:{idx}")])
    rows.append([InlineKeyboardButton("⏭️ Sans musique", callback_data="s:dlm:nomus")])
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return InlineKeyboardMarkup(rows)


def _build_dilemma_preview_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎬 Générer la vidéo MP4", callback_data="s:dlm:go")],
            [InlineKeyboardButton("🔄 Autres dilemmes", callback_data="s:dlm:regen")],
            [InlineKeyboardButton("◀️ Changer la musique", callback_data="s:dilemma")],
        ]
    )


def _format_dilemma_preview(dilemmas: list[AnimeDilemma], music_label: str) -> str:
    lines = [
        "🔴 <b>Dilemmes Anime — Aperçu</b>",
        f"♪ Musique : <code>{html.escape(music_label)}</code>",
        "<i>Voix dédiée • GIFs exacts des persos • Texte surligné sur la voix • Timer 3 s + gling + % vert</i>\n",
    ]
    for i, d in enumerate(dilemmas, start=1):
        chars = (
            f" [{html.escape(d.benefit_character)} vs {html.escape(d.downside_character)}]"
            if (d.benefit_character and d.downside_character)
            else ""
        )
        hook_tag = ""
        if d.difficulty == "partage":
            hook_tag = " 🔁 <b>[HOOK PARTAGE]</b>"
        elif d.difficulty == "abonne":
            hook_tag = " 🔔 <b>[HOOK ABONNÉ]</b>"
        elif d.difficulty == "enregistre":
            hook_tag = " 💾 <b>[HOOK LIKE/ENREG.]</b>"
        lines.append(
            f"<b>{i}.</b> {html.escape(d.benefit_text)} / {html.escape(d.downside_text)} "
            f"→ <b>{d.percentage}%</b> <i>({html.escape(d.difficulty)}){chars}</i>{hook_tag}"
        )
    return "\n".join(lines)


async def handle_dilemma_music_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture user-pasted YouTube music URL for the Dilemma Anime video."""
    user_data = context.user_data
    if not isinstance(user_data, dict) or not user_data.get(AWAITING_DILEMMA_YT_KEY):
        return
    user = update.effective_user
    settings = context.bot_data.get(SETTINGS_KEY)
    if user is None or not isinstance(settings, Settings) or user.id not in settings.admin_ids:
        return
    message = update.effective_message
    if message is None or not message.text:
        return

    url = message.text.strip()
    if not extract_youtube_video_id(url):
        await message.reply_text(
            "⚠️ Lien YouTube invalide. Colle un vrai lien <code>https://youtu.be/...</code> "
            "ou <code>https://www.youtube.com/watch?v=...</code> (ou appuie sur Retour).",
            parse_mode=ParseMode.HTML,
        )
        return

    user_data.pop(AWAITING_DILEMMA_YT_KEY, None)
    status = await message.reply_text("⏳ Téléchargement de l'audio YouTube et création de 5 dilemmes...")
    music_path = await download_youtube_audio(url)
    if music_path is None:
        await status.edit_text(
            "⚠️ Audio YouTube inaccessible (vidéo protégée ou bloquée). Choisis une musique locale ou réessaie un autre lien.",
            reply_markup=build_dilemma_music_keyboard(list_background_music()),
        )
        return

    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None
    dilemmas = await generate_dilemmas(ai_gen, count=4)
    music_label = f"YouTube ({music_path.stem})"
    context.bot_data[_PENDING_DILEMMAS_KEY] = dilemmas
    context.bot_data[_PENDING_DILEMMA_MUSIC_KEY] = (music_path, music_label)
    await status.edit_text(
        _format_dilemma_preview(dilemmas, music_label),
        parse_mode=ParseMode.HTML,
        reply_markup=_build_dilemma_preview_markup(),
    )


async def handle_dilemma_callback(
    data: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    safe_edit: Callable[..., object],
    menu_keyboard: Callable[[], InlineKeyboardMarkup],
) -> bool:
    """Handle `s:dilemma` and `s:dlm:*` callbacks. Returns True if handled."""
    if data != "s:dilemma" and not data.startswith("s:dlm:"):
        return False
    query = update.callback_query
    if query is None:
        return False

    generator = context.bot_data.get(AI_GENERATOR_KEY)
    ai_gen = generator if isinstance(generator, GeminiCarouselGenerator) else None

    if data == "s:dilemma":
        tracks = list_background_music()
        context.bot_data[_PENDING_DILEMMA_SONGS_KEY] = tracks
        if isinstance(context.user_data, dict):
            context.user_data[AWAITING_DILEMMA_YT_KEY] = True
        await query.answer()
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🔴 <b>Dilemmes Anime (Choix %)</b>\n\n"
            "Envoie-moi un <b>lien YouTube</b> pour la musique de fond "
            "(<i>ex : https://youtu.be/...</i>), ou choisis une musique locale ci-dessous :",
            build_dilemma_music_keyboard(tracks),
        )
        return True

    if data == "s:dlm:nomus" or data.startswith("s:dlm:l:"):
        if isinstance(context.user_data, dict):
            context.user_data.pop(AWAITING_DILEMMA_YT_KEY, None)
        chosen: Path | None = None
        music_label = "sans musique"
        if data.startswith("s:dlm:l:"):
            raw_idx = data.split(":")[-1]
            songs = context.bot_data.get(_PENDING_DILEMMA_SONGS_KEY)
            if not raw_idx.isdigit() or not isinstance(songs, list) or int(raw_idx) >= len(songs):
                await query.answer("Liste expirée, relance Dilemmes Anime.", show_alert=True)
                return True
            chosen = songs[int(raw_idx)]
            if isinstance(chosen, Path):
                music_label = chosen.name
        await query.answer("Création de 5 dilemmes (dont 1 hook viral)...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🧠 Génération de <b>4 dilemmes anime équilibrés + 1 hook Abonné / Like-Enreg.-Partage</b> en 3e position (5 max)...",
            None,
        )
        dilemmas = await generate_dilemmas(ai_gen, count=4)
        context.bot_data[_PENDING_DILEMMAS_KEY] = dilemmas
        context.bot_data[_PENDING_DILEMMA_MUSIC_KEY] = (chosen, music_label)
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            _format_dilemma_preview(dilemmas, music_label),
            _build_dilemma_preview_markup(),
        )
        return True

    if data == "s:dlm:regen":
        await query.answer("Nouveaux dilemmes...")
        saved_m = context.bot_data.get(_PENDING_DILEMMA_MUSIC_KEY)
        music_label = saved_m[1] if isinstance(saved_m, tuple) and len(saved_m) == 2 else "sans musique"
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            "🔄 Génération de 5 nouveaux dilemmes...",
            None,
        )
        dilemmas = await generate_dilemmas(ai_gen, count=4)
        context.bot_data[_PENDING_DILEMMAS_KEY] = dilemmas
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            _format_dilemma_preview(dilemmas, music_label),
            _build_dilemma_preview_markup(),
        )
        return True

    if data == "s:dlm:go":
        dilemmas_obj = context.bot_data.get(_PENDING_DILEMMAS_KEY)
        saved_m = context.bot_data.get(_PENDING_DILEMMA_MUSIC_KEY)
        eleven = context.bot_data.get(_ELEVENLABS_KEY)
        if not isinstance(dilemmas_obj, list) or not dilemmas_obj:
            await query.answer("Session expirée, relance Dilemmes Anime.", show_alert=True)
            return True
        if not isinstance(eleven, ElevenLabsClient):
            await query.answer("ELEVEN_LABS_API_KEY manquante dans .env.", show_alert=True)
            return True
        music_path = saved_m[0] if isinstance(saved_m, tuple) and len(saved_m) == 2 else None
        music_label = saved_m[1] if isinstance(saved_m, tuple) and len(saved_m) == 2 else "sans musique"

        await query.answer("Montage Dilemmes Anime lancé...")
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"🎬 Montage de <b>{len(dilemmas_obj)} dilemmes anime</b>...\n"
            "<i>Sélection IA des plus beaux GIFs 16:9 • Voix dédiée • Timer 3 s + gling + % vert</i>",
            None,
        )
        try:
            result = await build_dilemma_video(
                dilemmas_obj,
                elevenlabs=eleven,
                music_path=music_path if isinstance(music_path, Path) else None,
                music_label=str(music_label),
                generator=ai_gen,
            )
        except (ElevenLabsError, VideoBuildError) as exc:
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Vidéo Dilemmes impossible : {html.escape(str(exc)[:260])}",
                menu_keyboard(),
            )
            return True
        except Exception as exc:
            logger.exception("Dilemma video build failed")
            await safe_edit(  # type: ignore[misc]
                query.edit_message_text,
                f"❌ Erreur inattendue : {html.escape(str(exc)[:220])}",
                menu_keyboard(),
            )
            return True

        msg = update.effective_message
        size_mb = result.mp4_path.stat().st_size / (1024 * 1024)
        if msg is not None:
            caption = (
                f"🔴 <b>Dilemmes Anime — Appuie sur le bouton ?</b>\n"
                f"⏱ {result.duration_s:.1f}s • {len(result.dilemmas)} dilemmes • ♪ {html.escape(result.music_label)}\n\n"
                "Tu appuies sur lesquels ? Dis ton score en commentaire !\n"
                "#AnimeFR #DilemmeAnime #PourToi #OtakuFR #ActuAnime"
            )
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
                logger.exception("Failed to upload dilemma video (%0.1f MB)", size_mb)
                await safe_edit(  # type: ignore[misc]
                    query.edit_message_text,
                    f"⚠️ Vidéo générée (<b>{size_mb:.1f} Mo</b>) mais l'envoi Telegram a échoué : "
                    f"{html.escape(str(exc)[:180])}\n"
                    f"Fichier local : <code>{html.escape(str(result.mp4_path))}</code>",
                    menu_keyboard(),
                )
                return True
        await safe_edit(  # type: ignore[misc]
            query.edit_message_text,
            f"✅ <b>Vidéo Dilemmes Anime prête et envoyée !</b> ({size_mb:.1f} Mo)",
            menu_keyboard(),
        )
        return True

    return False
