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
from bot.handlers.dilemma_handler import handle_dilemma_callback
from bot.handlers.studio_formats import handle_extra_studio_callback
from bot.handlers.trial_handler import handle_trial_callback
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
from bot.services.movie_announcement import (
    MovieAnnouncement,
    MovieSlideRenderer,
    download_movie_images,
    fetch_upcoming_movies,
)
from bot.services.slide_renderer import SlideRenderer
from bot.services.tiktok_client import TikTokAPIError, TikTokClient
from bot.services.tribute_service import (
    TributeCandidate,
    TributeSlideRenderer,
    fetch_period_tributes,
    fetch_staff_tribute_assets,
    fetch_today_tributes,
    format_french_date,
    restore_portrait_with_ai,
)
from bot.services.video_builder import CarouselVideoBuilder, VideoBuildError

logger = logging.getLogger(__name__)

SLIDE_RENDERER_KEY: Final[str] = "slide_renderer"
VIDEO_BUILDER_KEY: Final[str] = "video_builder"
TIKTOK_CLIENT_KEY: Final[str] = "tiktok_client"
MEDIA_HOST_KEY: Final[str] = "media_host"
_PENDING_TRIBUTES_KEY: Final[str] = "pending_tributes"
_PENDING_TRIBUTE_SEL_KEY: Final[str] = "pending_tribute_selected"
_PENDING_TRIBUTE_MODE_KEY: Final[str] = "pending_tribute_period"
_PENDING_MOVIES_KEY: Final[str] = "pending_movies"


def _build_tribute_selector_keyboard(
    people: list[TributeCandidate],
    selected: set[int],
    period_label: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build an interactive multi-select Telegram checklist before generating tributes."""
    lines = [
        f"🕊️ <b>Hommages trouvés {html.escape(period_label)}</b> ({len(selected)}/{len(people)} sélectionné(s)) :",
        "<i>Triés par popularité (mangaka &amp; seiyū en priorité). Max 34/carrousel (+1 couverture = 35 max TikTok).</i>\n",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for idx, cand in enumerate(people):
        checked = idx in selected
        icon = "✅" if checked else "⬜"
        date_str = format_french_date(cand.passing_date)
        lines.append(f"{icon} <b>{html.escape(cand.person_name)}</b> — {date_str}")
        rows.append(
            [
                InlineKeyboardButton(
                    f"{icon} {cand.person_name[:28]} ({cand.passing_date.strftime('%d/%m')})",
                    callback_data=f"s:tribt:{idx}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("☑️ Tout cocher", callback_data="s:triball:1"),
            InlineKeyboardButton("☐ Tout décocher", callback_data="s:triball:0"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                f"🚀 Valider & générer ({len(selected)})",
                callback_data="s:tribgo",
            )
        ]
    )
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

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


_FR_MONTHS_BTN: Final[tuple[str, ...]] = (
    "Janvier",
    "Février",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Août",
    "Septembre",
    "Octobre",
    "Novembre",
    "Décembre",
)


def build_monthly_picker_keyboard(*, today: date | None = None) -> InlineKeyboardMarkup:
    """Build a compact picker with the current month and the next 3 months (`s:mg:Y:M`)."""
    ref = today or date.today()
    rows: list[list[InlineKeyboardButton]] = []
    for offset in range(4):
        total_m = (ref.year * 12) + (ref.month - 1) + offset
        y, m_idx = divmod(total_m, 12)
        m_num = m_idx + 1
        base = f"{_FR_MONTHS_BTN[m_idx]} {y}"
        label = f"• {base} (actuel)" if offset == 0 else base
        rows.append([InlineKeyboardButton(label, callback_data=f"s:mg:{y}:{m_num}")])
    rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
    return InlineKeyboardMarkup(rows)


def build_studio_category_keyboard() -> InlineKeyboardMarkup:
    """Build the streamlined 4-pillar /studio menu (Actus, Hommages, Attentes 2027, Actu 30s)."""
    rows = [
        [
            InlineKeyboardButton(
                "📅 Actualité du mois (4 animes/page)",
                callback_data="s:month",
            )
        ],
        [
            InlineKeyboardButton(
                "🕊️ Hommages (jour)",
                callback_data="s:trib",
            )
        ],
        [
            InlineKeyboardButton(
                "🔥 Attentes 2027 (Top 5)",
                callback_data="s:2027",
            )
        ],
        [
            InlineKeyboardButton(
                "⚡ 1 Actu en 30s (Vidéo)",
                callback_data="s:actu30",
            )
        ],
        [
            InlineKeyboardButton(
                "🔴 Dilemmes Anime (Choix %)",
                callback_data="s:dilemma",
            )
        ],
        [
            InlineKeyboardButton(
                "⚖️ Le Procès d'anime (Débat VO)",
                callback_data="s:trial",
            )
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
    """Build post-generation action buttons (TikTok Photo/Reel Draft / HD PNG / regenerate)."""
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
                    "🎙️ Vidéo Voix Off + Sous-titres",
                    callback_data=f"s:vo:{code}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🎥 Reel Animé MP4 (Telegram)",
                    callback_data=f"s:reel:{code}",
                )
            ],
            [
                InlineKeyboardButton(
                    "📤 Reel MP4 → Brouillon TikTok",
                    callback_data=f"s:tt:{code}",
                )
            ],
            [
                InlineKeyboardButton(
                    "📄 Télécharger PNG HD (Telegram)",
                    callback_data=f"s:hd:{code}",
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

    if await handle_trial_callback(
        data,
        update,
        context,
        safe_edit=_safe_edit,
        menu_keyboard=build_studio_category_keyboard,
    ):
        return

    if await handle_dilemma_callback(
        data,
        update,
        context,
        safe_edit=_safe_edit,
        menu_keyboard=build_studio_category_keyboard,
    ):
        return

    if await handle_extra_studio_callback(
        data,
        update,
        context,
        safe_edit=_safe_edit,
        code_to_cat=_CODE_TO_CAT,
        actions_keyboard=build_studio_actions_keyboard,
        menu_keyboard=build_studio_category_keyboard,
    ):
        return

    if data == "s:trib":
        await query.answer("Vérification des sources du jour...")
        await _safe_edit(
            query.edit_message_text,
            "🕊️ Vérification en cours sur <b>Anime News Network</b> (décès mangaka / seiyū du jour)...",
            None,
        )
        candidates = await fetch_today_tributes(target_date=date.today(), max_age_days=2)
        if not candidates:
            today = date.today()
            await _safe_edit(
                query.edit_message_text,
                "🕊️ <b>Aucun décès signalé aujourd'hui</b> (dernières 48h sur Anime News Network).\n\n"
                "Souhaites-tu consulter les hommages du mois ou de l'année ?",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("📅 Voir ce mois-ci", callback_data="s:tribm"),
                            InlineKeyboardButton(f"🕯️ Voir {today.year}", callback_data="s:triby"),
                        ],
                        [InlineKeyboardButton("◀️ Retour", callback_data="s:menu")],
                    ]
                ),
            )
            return

        context.bot_data[_PENDING_TRIBUTES_KEY] = candidates
        lines = ["🕊️ <b>Hommages détectés (validation requise) :</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, cand in enumerate(candidates[:5]):
            lines.append(
                f"{idx + 1}. <b>{html.escape(cand.person_name)}</b> — "
                f"{format_french_date(cand.passing_date)}\n"
                f"<i>{html.escape(cand.headline)}</i>"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✅ Valider slide N&B : {cand.person_name[:26]}",
                        callback_data=f"s:tribok:{idx}",
                    )
                ]
            )
        today = date.today()
        rows.append(
            [
                InlineKeyboardButton("📅 Ce mois-ci", callback_data="s:tribm"),
                InlineKeyboardButton(f"🕯️ Toute l'année {today.year}", callback_data="s:triby"),
            ]
        )
        rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
        await _safe_edit(
            query.edit_message_text,
            "\n".join(lines),
            InlineKeyboardMarkup(rows),
        )
        return

    if data in {"s:tribm", "s:triby"}:
        today = date.today()
        is_month = data == "s:tribm"
        period_label = (
            f"en {format_french_date(today).split()[1]} {today.year}"
            if is_month
            else f"en {today.year}"
        )
        await query.answer(f"Recherche des hommages {period_label}...")
        await _safe_edit(
            query.edit_message_text,
            f"🕊️ Recherche des grands artistes qui nous ont quittés <b>{period_label}</b>...",
            None,
        )

        people = await fetch_period_tributes(
            today.year,
            today.month if is_month else None,
            limit=50,
            prioritize_popular=True,
            hydrate_assets=False,
        )
        if not people:
            if is_month:
                await _safe_edit(
                    query.edit_message_text,
                    f"🕊️ Aucun hommage trouvé <b>{period_label}</b>.\n"
                    f"Veux-tu consulter les hommages de toute l'année <b>{today.year}</b> ?",
                    InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton(f"🕯️ Voir {today.year}", callback_data="s:triby")],
                            [InlineKeyboardButton("◀️ Retour", callback_data="s:menu")],
                        ]
                    ),
                )
            else:
                await _safe_edit(
                    query.edit_message_text,
                    f"🕊️ Aucun hommage répertorié pour <b>{today.year}</b> dans nos sources vérifiées (Wikipedia / Anime News Network / AniList).",
                    build_studio_category_keyboard(),
                )
            return

        # Pre-select ALL found artists; wait for explicit admin confirmation before generating
        selected = set(range(len(people)))
        context.bot_data[_PENDING_TRIBUTES_KEY] = people
        context.bot_data[_PENDING_TRIBUTE_SEL_KEY] = selected
        context.bot_data[_PENDING_TRIBUTE_MODE_KEY] = period_label

        text, markup = _build_tribute_selector_keyboard(people, selected, period_label)
        await _safe_edit(query.edit_message_text, text, markup)
        return

    if data.startswith("s:tribt:") or data.startswith("s:triball:"):
        people_obj = context.bot_data.get(_PENDING_TRIBUTES_KEY)
        selected_obj = context.bot_data.get(_PENDING_TRIBUTE_SEL_KEY)
        period_label = str(context.bot_data.get(_PENDING_TRIBUTE_MODE_KEY, ""))
        if not isinstance(people_obj, list) or not isinstance(selected_obj, set):
            await query.answer("Session expirée, relance 🕊️ Hommages.", show_alert=True)
            return

        if data.startswith("s:triball:"):
            flag = data.split(":")[-1]
            selected_obj = set(range(len(people_obj))) if flag == "1" else set()
            context.bot_data[_PENDING_TRIBUTE_SEL_KEY] = selected_obj
        else:
            raw_idx = data.split(":")[-1]
            if raw_idx.isdigit():
                idx = int(raw_idx)
                if 0 <= idx < len(people_obj):
                    if idx in selected_obj:
                        selected_obj.remove(idx)
                    else:
                        selected_obj.add(idx)

        await query.answer()
        text, markup = _build_tribute_selector_keyboard(people_obj, selected_obj, period_label)
        await _safe_edit(query.edit_message_text, text, markup)
        return

    if data == "s:tribgo":
        people_obj = context.bot_data.get(_PENDING_TRIBUTES_KEY)
        selected_obj = context.bot_data.get(_PENDING_TRIBUTE_SEL_KEY)
        period_label = str(context.bot_data.get(_PENDING_TRIBUTE_MODE_KEY, ""))
        if not isinstance(people_obj, list) or not isinstance(selected_obj, set):
            await query.answer("Session expirée, relance 🕊️ Hommages.", show_alert=True)
            return
        chosen = [people_obj[i] for i in sorted(selected_obj) if 0 <= i < len(people_obj)][:34]
        if not chosen:
            await query.answer("Sélectionne au moins 1 artiste avant de valider.", show_alert=True)
            return

        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        await query.answer(f"Génération de {len(chosen)} hommage(s)...")
        await _safe_edit(
            query.edit_message_text,
            f"🕊️ Récupération des portraits HD & œuvres ({len(chosen)} hommage(s) {html.escape(period_label)})...",
            None,
        )

        settings = context.bot_data.get(SETTINGS_KEY)
        media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
        tribute_renderer = TributeSlideRenderer(media_dir=media_dir)
        prev = service.list_slides(category=Category.ACTUS, active_only=False)

        gemini_key = settings.gemini_api_key if isinstance(settings, Settings) else None
        img_model = settings.gemini_image_model if isinstance(settings, Settings) else "gemini-3.1-flash-image"

        # Lazy-hydrate selected artists; STRICT rule: skip anyone without portrait AND >=1 work medallion
        hydrated: list[tuple[TributeCandidate, bytes]] = []
        skipped_names: list[str] = []
        for idx, cand in enumerate(chosen, start=1):
            await _safe_edit(
                query.edit_message_text,
                f"🕊️ Préparation <b>{idx}/{len(chosen)}</b> : {html.escape(cand.person_name)} (portrait HD + œuvres)...",
                None,
            )
            p_bytes = cand.image_bytes
            byear = cand.birth_year
            pass_date = cand.passing_date
            w_imgs = cand.work_images
            w_titles = cand.work_titles
            if p_bytes is None or not w_imgs:
                ap_bytes, a_byear, a_dod, a_wimgs, a_wtitles = await fetch_staff_tribute_assets(
                    cand.person_name,
                    fallback_work_titles=w_titles,
                )
                p_bytes = p_bytes or ap_bytes
                byear = byear or a_byear
                if a_dod is not None and a_dod.year == cand.passing_date.year:
                    pass_date = a_dod
                w_imgs = w_imgs or a_wimgs
                w_titles = w_titles or a_wtitles
            if p_bytes is None or not w_imgs:
                skipped_names.append(cand.person_name)
                continue
            p_bytes = await restore_portrait_with_ai(
                p_bytes,
                api_key=gemini_key,
                model=img_model,
            )
            hydrated_cand = TributeCandidate(
                person_name=cand.person_name,
                headline=cand.headline,
                summary=cand.summary,
                passing_date=pass_date,
                source_url=cand.source_url,
                image_bytes=p_bytes,
                birth_year=byear,
                work_images=w_imgs,
                work_titles=w_titles,
            )
            hydrated.append((hydrated_cand, p_bytes))

        if not hydrated:
            await _safe_edit(
                query.edit_message_text,
                "⚠️ Aucun artiste retenu : aucune photo vérifiée ou œuvre disponible pour la sélection.",
                build_studio_category_keyboard(),
            )
            return

        # Build mosaic cover slide AFTER hydration so count & portraits match reality exactly
        if len(hydrated) >= 2:
            portrait_pool = tuple(pb for _c, pb in hydrated)
            cover_path = tribute_renderer.render_cover_to_file(
                period_label=period_label,
                total_people=len(hydrated),
                portrait_images=portrait_pool,
            )
            service.create_slide(
                category=Category.ACTUS,
                title=f"En mémoire — Hommages {period_label}",
                description=f"{len(hydrated)} grand(s) artiste(s) honoré(s). Merci pour leur héritage.",
                media_url=cover_path,
            )

        for cand, final_portrait in hydrated:
            png_path = tribute_renderer.render_to_file(
                person_name=cand.person_name,
                tribute_message=cand.summary,
                passing_date=cand.passing_date,
                image_bytes=final_portrait,
                birth_year=cand.birth_year,
                work_images=cand.work_images,
            )
            service.create_slide(
                category=Category.ACTUS,
                title=f"Hommage à {cand.person_name}",
                description=f"{cand.summary}\n\n† {format_french_date(cand.passing_date)}"[:800],
                media_url=png_path,
                action_url=cand.source_url,
                action_label="Source vérifiée" if cand.source_url else None,
            )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        cover_note = "1 couverture + " if len(hydrated) >= 2 else ""
        skip_note = (
            f"\n⚠️ Ignoré(s) (portrait ou œuvre introuvable) : {html.escape(', '.join(skipped_names[:10]))}"
            if skipped_names
            else ""
        )
        await _safe_edit(
            query.edit_message_text,
            f"🕯️ <b>Carrousel Hommage prêt</b> : {cover_note}<b>{len(hydrated)} slide(s)</b> ({html.escape(period_label)}) !{skip_note}",
            build_studio_actions_keyboard(Category.ACTUS),
        )
        await send_carousel(update, context, category=Category.ACTUS, start_index=0)
        return

    if data.startswith("s:tribok:"):
        raw_idx = data.split(":")[-1]
        candidates_obj = context.bot_data.get(_PENDING_TRIBUTES_KEY)
        if not raw_idx.isdigit() or not isinstance(candidates_obj, list):
            await query.answer("Session expirée, relance 🕊️ Hommages.", show_alert=True)
            return
        idx = int(raw_idx)
        if idx >= len(candidates_obj) or not isinstance(candidates_obj[idx], TributeCandidate):
            await query.answer("Entrée introuvable.", show_alert=True)
            return
        cand = candidates_obj[idx]
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        await query.answer("Récupération de la vraie photo & œuvres...")
        portrait_bytes, birth_year, staff_dod, work_images, work_titles = await fetch_staff_tribute_assets(
            cand.person_name,
            fallback_work_titles=cand.work_titles,
        )
        raw_portrait = portrait_bytes or cand.image_bytes
        final_works = work_images or cand.work_images
        if raw_portrait is None or not final_works:
            await _safe_edit(
                query.edit_message_text,
                f"⚠️ Slide non générée : photo vérifiée ou œuvre introuvable pour <b>{html.escape(cand.person_name)}</b>.",
                build_studio_category_keyboard(),
            )
            return
        final_date = staff_dod or cand.passing_date
        message_text = f"Auteur de {', '.join(work_titles[:2])}" if work_titles else (cand.summary or cand.headline)
        ai_gen = context.bot_data.get(AI_GENERATOR_KEY)
        if isinstance(ai_gen, GeminiCarouselGenerator):
            try:
                resp = await ai_gen._post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{ai_gen._text_model}:generateContent",
                    {
                        "contents": [
                            {
                                "parts": [
                                    {
                                        "text": (
                                            "Rédige UNE seule courte ligne d'hommage sobre en français "
                                            "(max 95 caractères, sans HTML, sans invention) citant les œuvres majeures :\n"
                                            f"Nom : {cand.person_name}\nŒuvres : {', '.join(work_titles)}\nActu : {cand.headline}"
                                        )
                                    }
                                ]
                            }
                        ]
                    },
                    timeout=20.0,
                )
                fr_msg = str(resp["candidates"][0]["content"]["parts"][0]["text"]).strip()
                if fr_msg:
                    message_text = fr_msg[:110]
            except (AIGenerationError, KeyError, IndexError, TypeError):
                pass
        settings = context.bot_data.get(SETTINGS_KEY)
        media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
        tribute_renderer = TributeSlideRenderer(media_dir=media_dir)
        if raw_portrait:
            gemini_key = settings.gemini_api_key if isinstance(settings, Settings) else None
            img_model = (
                settings.gemini_image_model
                if isinstance(settings, Settings)
                else "gemini-3.1-flash-image"
            )
            raw_portrait = await restore_portrait_with_ai(
                raw_portrait,
                api_key=gemini_key,
                model=img_model,
            )
        png_path = tribute_renderer.render_to_file(
            person_name=cand.person_name,
            tribute_message=message_text,
            passing_date=final_date,
            image_bytes=raw_portrait,
            birth_year=birth_year or cand.birth_year,
            work_images=final_works,
        )
        prev = service.list_slides(category=Category.ACTUS, active_only=False)
        service.create_slide(
            category=Category.ACTUS,
            title=f"Hommage à {cand.person_name}",
            description=f"{message_text}\n\n† {format_french_date(cand.passing_date)}"[:800],
            media_url=png_path,
            action_url=cand.source_url,
            action_label="Source ANN" if cand.source_url else None,
        )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await _safe_edit(
            query.edit_message_text,
            f"🕊️ Slide <b>Hommage à {html.escape(cand.person_name)}</b> (noir & blanc) prête !",
            build_studio_actions_keyboard(Category.ACTUS),
        )
        await send_carousel(update, context, category=Category.ACTUS, start_index=0)
        return

    if data == "s:film":
        await query.answer("Recherche des films anime à venir...")
        await _safe_edit(
            query.edit_message_text,
            "📢 Recherche des <b>films anime</b> à venir sur AniList...",
            None,
        )
        movies = await fetch_upcoming_movies(limit=6)
        if not movies:
            await _safe_edit(
                query.edit_message_text,
                "Aucun film anime trouvé pour le moment.",
                build_studio_category_keyboard(),
            )
            return

        context.bot_data[_PENDING_MOVIES_KEY] = movies
        rows = []
        for idx, mv in enumerate(movies[:6]):
            tag = "OFF" if mv.is_official else "LEAK"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🎬 [{tag}] {mv.title[:34]}",
                        callback_data=f"s:filmok:{idx}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("◀️ Retour", callback_data="s:menu")])
        await _safe_edit(
            query.edit_message_text,
            "📢 <b>Annonce Film (1 slide : Affiche + Date + Infos)</b>\nChoisis le film à générer :",
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("s:filmok:"):
        raw_idx = data.split(":")[-1]
        movies_obj = context.bot_data.get(_PENDING_MOVIES_KEY)
        if not raw_idx.isdigit() or not isinstance(movies_obj, list):
            await query.answer("Session expirée, relance 📢 Annonce Film.", show_alert=True)
            return
        idx = int(raw_idx)
        if idx >= len(movies_obj) or not isinstance(movies_obj[idx], MovieAnnouncement):
            await query.answer("Film introuvable.", show_alert=True)
            return
        movie = movies_obj[idx]
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        await query.answer("Génération de la slide Film...")
        await _safe_edit(
            query.edit_message_text,
            f"📢 Génération de l'annonce <b>{html.escape(movie.title)}</b> (1080×1920 HD)...",
            None,
        )
        movie = await download_movie_images(movie)
        ai_gen = context.bot_data.get(AI_GENERATOR_KEY)
        if isinstance(ai_gen, GeminiCarouselGenerator) and movie.description:
            try:
                resp = await ai_gen._post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{ai_gen._text_model}:generateContent",
                    {
                        "contents": [
                            {
                                "parts": [
                                    {
                                        "text": (
                                            "Traduis et résume en français ce synopsis de film anime en 1 ou 2 phrases "
                                            "ultra courtes et percutantes (max 135 caractères, texte brut sans HTML) :\n"
                                            f"{movie.description}"
                                        )
                                    }
                                ]
                            }
                        ]
                    },
                    timeout=20.0,
                )
                fr_desc = str(resp["candidates"][0]["content"]["parts"][0]["text"]).strip()
                if fr_desc:
                    movie = MovieAnnouncement(
                        title=movie.title,
                        description=fr_desc[:160],
                        release_date=movie.release_date,
                        release_year=movie.release_year,
                        is_official=movie.is_official,
                        studio=movie.studio,
                        has_trailer=movie.has_trailer,
                        image_url=movie.image_url,
                        date_cover_url=movie.date_cover_url,
                        source_url=movie.source_url,
                        image_bytes=movie.image_bytes,
                        date_cover_bytes=movie.date_cover_bytes,
                    )
            except (AIGenerationError, KeyError, IndexError, TypeError):
                pass
        settings = context.bot_data.get(SETTINGS_KEY)
        media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
        p1 = MovieSlideRenderer(media_dir=media_dir).render_announcement_to_file(movie)

        prev = service.list_slides(category=Category.ACTUS, active_only=False)
        service.create_slide(
            category=Category.ACTUS,
            title=f"Annonce Film : {movie.title}",
            description=movie.description or "Nouvelle annonce film anime !",
            media_url=p1,
            action_url=movie.source_url,
            action_label="Fiche AniList" if movie.source_url else None,
        )
        for old in prev:
            if old.id is not None:
                service.delete_slide(old.id)

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>Slide Annonce Film</b> prête pour <b>{html.escape(movie.title)}</b> !",
            build_studio_actions_keyboard(Category.ACTUS),
        )
        await send_carousel(update, context, category=Category.ACTUS, start_index=0)
        return

    if data == "s:month":
        today = date.today()
        await query.answer()
        await _safe_edit(
            query.edit_message_text,
            "📅 <b>Actualité du mois</b> — Choisis le mois à générer :\n"
            "<i>Mois actuel ou +1 / +2 / +3 mois • 4 animes/page • 1080×1920</i>",
            build_monthly_picker_keyboard(today=today),
        )
        return

    if data.startswith("s:mg:"):
        m_parts = data.split(":")
        if len(m_parts) != 4 or not m_parts[2].isdigit() or not m_parts[3].isdigit():
            await query.answer("Mois invalide.", show_alert=True)
            return
        target_year = max(2020, min(2035, int(m_parts[2])))
        target_month = int(m_parts[3])
        if not (1 <= target_month <= 12):
            await query.answer("Mois invalide.", show_alert=True)
            return
        service = context.bot_data.get(SERVICE_KEY)
        if not isinstance(service, CarouselService):
            await query.answer("Service indisponible.", show_alert=True)
            return

        today = date.today()
        month_label = _FR_MONTHS_BTN[target_month - 1]
        settings = context.bot_data.get(SETTINGS_KEY)
        media_dir = settings.media_dir if isinstance(settings, Settings) else "data/media"
        await query.answer(f"Récupération {month_label} {target_year}...")
        await _safe_edit(
            query.edit_message_text,
            f"📅 Collecte complète <b>{month_label} {target_year}</b> (AniList + Kitsu)...\n"
            "Dédoublonnage • Vérification dates officielles vs leaks • Rendu 4/page",
            None,
        )

        releases = await fetch_all_month_releases(target_year, target_month, today=today)
        if not releases:
            await _safe_edit(
                query.edit_message_text,
                f"Aucune sortie anime trouvée pour <b>{month_label} {target_year}</b>.",
                build_monthly_picker_keyboard(today=today),
            )
            return

        # Dynamic page count matching ALL releases of the chosen month (TikTok max = 35 slides)
        pages = paginate_releases(releases, per_page=RELEASES_PER_SLIDE)[:35]
        total_pages = len(pages)
        monthly_renderer = MonthlySlideRenderer(media_dir=media_dir)

        previous_slides = service.list_slides(category=Category.ACTUS, active_only=False)
        for p_idx, page_entries in enumerate(pages, start=1):
            with_imgs = await download_release_images(page_entries)
            png_path = monthly_renderer.render_page_to_file(
                with_imgs,
                year=target_year,
                month=target_month,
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
                title=f"Sorties Anime {month_label} {target_year} ({p_idx}/{total_pages})",
                description="\n".join(summary_lines)[:800],
                media_url=png_path,
            )

        for old in previous_slides:
            if old.id is not None:
                service.delete_slide(old.id)

        await _safe_edit(
            query.edit_message_text,
            f"✅ <b>{month_label} {target_year}</b> : <b>{len(releases)} anime(s) unique(s)</b> répartis sur "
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
        try:
            caption = await generate_tiktok_caption(slides, category, ai_gen)
            mp4_path = await builder.build_dynamic_reel_mp4(local_paths, music_path=None)
            draft = await tiktok.upload_draft(mp4_path)
        except (VideoBuildError, TikTokAPIError) as exc:
            await _safe_edit(
                query.edit_message_text,
                f"❌ Envoi TikTok impossible : {html.escape(str(exc))}",
                build_studio_actions_keyboard(category),
            )
            return
        except Exception as exc:
            logger.exception("Unexpected error during TikTok MP4 draft upload")
            await _safe_edit(
                query.edit_message_text,
                f"❌ Erreur inattendue TikTok : {html.escape(str(exc)[:250])}",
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
        try:
            caption = await generate_tiktok_caption(slides, category, ai_gen)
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
        except Exception as exc:
            logger.exception("Unexpected error during TikTok Photo Carousel publish")
            await _safe_edit(
                query.edit_message_text,
                f"❌ Erreur inattendue publication : {html.escape(str(exc)[:250])}",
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
