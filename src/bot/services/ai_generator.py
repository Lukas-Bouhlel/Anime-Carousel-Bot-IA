"""Google Gemini AI generator for anime carousel slides (text + images)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from bot.models.slide import Category, Slide
from bot.services.anime_sources import AniListClient, AnimeSourceError, RawAnimeItem, fetch_raw_items
from bot.services.carousel_service import CarouselService
from bot.services.image_enhancer import enhance_image_bytes
from bot.services.slide_renderer import SlideRenderer, SlideRenderInput

logger = logging.getLogger(__name__)

GEMINI_API_BASE: Final[str] = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_GENERATED_SLIDES: Final[int] = 5
_FALLBACK_TEXT_MODELS: Final[tuple[str, ...]] = (
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
)
_RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})


class AIGenerationError(RuntimeError):
    """Raised when AI slide text generation fails or returns invalid data."""


@dataclass(frozen=True, slots=True)
class GeneratedSlideDraft:
    """Structured draft returned by the text model."""

    title: str
    description: str
    image_prompt: str


@dataclass(frozen=True, slots=True)
class EnrichedSlideDraft:
    """Multimodal enrichment output from raw anime data + raw cover image."""

    title: str
    description: str
    key_points: tuple[str, ...]
    image_prompt: str
    source_url: str | None = None
    credit: str | None = None


def _clamp_count(count: int) -> int:
    return max(1, min(count, MAX_GENERATED_SLIDES))


def _build_text_prompt(category: Category, topic: str | None, count: int) -> str:
    topic_line = f"Thème précis : {topic.strip()}." if topic and topic.strip() else "Thème : au choix, actuel et captivant."
    return (
        f"Tu es un rédacteur expert en anime et manga.\n"
        f"Génère exactement {count} slide(s) de carrousel Telegram en français.\n"
        f"Catégorie : {category.label} ({category.value}).\n"
        f"{topic_line}\n"
        "Contraintes :\n"
        "- Réponds uniquement en JSON valide sous forme de liste d'objets.\n"
        "- Chaque objet doit contenir exactement les clés :\n"
        '  - "title" : titre court et accrocheur (max 80 caractères)\n'
        '  - "description" : texte concis et engageant (max 320 caractères, sans HTML)\n'
        '  - "image_prompt" : prompt visuel en anglais pour générer une illustration anime (style éditorial vibrant, sans texte dans l\'image)\n'
    )


def _parse_drafts(raw_text: str) -> list[GeneratedSlideDraft]:
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AIGenerationError(f"Invalid JSON returned by Gemini: {exc}") from exc

    if not isinstance(payload, list) or not payload:
        raise AIGenerationError("Gemini did not return a non-empty JSON array of slides.")

    drafts: list[GeneratedSlideDraft] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        description = str(item.get("description", "")).strip()
        image_prompt = str(item.get("image_prompt", "")).strip()
        if title and description:
            drafts.append(
                GeneratedSlideDraft(
                    title=title[:120],
                    description=description[:800],
                    image_prompt=image_prompt or f"Vibrant anime illustration of {title}, no text",
                )
            )
    if not drafts:
        raise AIGenerationError("No valid slide drafts could be parsed from Gemini response.")
    return drafts


class GeminiCarouselGenerator:
    """Async Google Gemini REST client for carousel text and image generation."""

    def __init__(
        self,
        *,
        api_key: str,
        text_model: str = "gemini-3.1-flash-lite",
        image_model: str = "gemini-3.1-flash-image",
        media_dir: str | Path = "data/media",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("GEMINI_API_KEY must not be empty.")
        self._api_key = api_key.strip()
        self._text_model = text_model
        self._image_model = image_model
        self._media_dir = Path(media_dir)
        self._external_client = http_client

    async def _post_json(self, url: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}
        candidate_urls = [url]
        if ":generateContent" in url:
            for alt_model in _FALLBACK_TEXT_MODELS:
                alt_url = f"{GEMINI_API_BASE}/{alt_model}:generateContent"
                if alt_url not in candidate_urls:
                    candidate_urls.append(alt_url)

        last_exc: httpx.HTTPError | None = None
        for idx, target_url in enumerate(candidate_urls):
            if idx > 0:
                await asyncio.sleep(0.8)
            try:
                if self._external_client is not None:
                    response = await self._external_client.post(
                        target_url, json=body, headers=headers, timeout=timeout
                    )
                else:
                    async with httpx.AsyncClient() as client:
                        response = await client.post(
                            target_url, json=body, headers=headers, timeout=timeout
                        )
            except httpx.HTTPError as exc:
                last_exc = exc
                logger.warning(
                    "Gemini transport error on %s (%s); trying fallback model.",
                    target_url,
                    exc,
                )
                continue
            if response.status_code in _RETRYABLE_STATUS_CODES and idx < len(candidate_urls) - 1:
                logger.warning(
                    "Gemini returned %s on %s; trying fallback model.",
                    response.status_code,
                    target_url,
                )
                continue
            try:
                response.raise_for_status()
            except httpx.HTTPError as exc:
                last_exc = exc
                if idx < len(candidate_urls) - 1 and response.status_code in _RETRYABLE_STATUS_CODES:
                    continue
                raise AIGenerationError(f"Gemini HTTP error: {exc}") from exc
            data = response.json()
            if not isinstance(data, dict):
                raise AIGenerationError("Unexpected non-object JSON payload from Gemini.")
            return data

        raise AIGenerationError(f"Gemini HTTP error: {last_exc}")

    async def generate_slides(
        self,
        category: Category,
        topic: str | None = None,
        count: int = 3,
    ) -> list[GeneratedSlideDraft]:
        """Generate structured slide drafts via Gemini text model."""
        safe_count = _clamp_count(count)
        url = f"{GEMINI_API_BASE}/{self._text_model}:generateContent"
        body: dict[str, Any] = {
            "contents": [{"parts": [{"text": _build_text_prompt(category, topic, safe_count)}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.8,
            },
        }
        data = await self._post_json(url, body, timeout=45.0)
        try:
            raw_text = str(data["candidates"][0]["content"]["parts"][0]["text"])
        except (KeyError, IndexError, TypeError) as exc:
            raise AIGenerationError("Gemini response missing generated text content.") from exc
        return _parse_drafts(raw_text)[:safe_count]

    async def generate_image(self, prompt: str) -> str | None:
        """Generate an anime illustration and save it as PNG in `media_dir`."""
        url = f"{GEMINI_API_BASE}/{self._image_model}:predict"
        body: dict[str, Any] = {
            "instances": [{"prompt": prompt}],
            "parameters": {"sampleCount": 1, "aspectRatio": "16:9"},
        }
        try:
            data = await self._post_json(url, body, timeout=60.0)
            b64_bytes = str(data["predictions"][0]["bytesBase64Encoded"])
            image_bytes = base64.b64decode(b64_bytes)
        except (AIGenerationError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("Image generation failed, continuing without image: %s", exc)
            return None

        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"{uuid.uuid4().hex}.png"
        out_path.write_bytes(image_bytes)
        return str(out_path)

    def save_media_bytes(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
        """Persist downloaded image bytes inside `media_dir` and return the path."""
        ext_map = {
            "image/png": ".png",
            "image/webp": ".webp",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
        }
        ext = ext_map.get(mime_type.lower(), ".jpg")
        self._media_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._media_dir / f"{uuid.uuid4().hex}{ext}"
        out_path.write_bytes(image_bytes)
        return str(out_path)

    async def enrich_with_image(
        self,
        item: RawAnimeItem,
        category: Category,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
    ) -> EnrichedSlideDraft:
        """Send raw image + raw text to Gemini multimodal for enrichment."""
        if category is Category.ANECDOTE:
            editorial_rules = (
                "Format spécial : « ANECDOTE DRÔLE & ULTRA COURTE » sur un anime/manga ULTRA CONNU.\n"
                "INTERDIT : les faits sérieux, tristes, scolaires ou déjà connus de tous.\n"
                "OBLIGATOIRE : une anecdote VRAIE, vérifiée et HILARANTE / WTF / absurde "
                "(gaffe ou délire de doublage, flemme/humour du mangaka, détail comique caché, "
                "censure ridicule, inspiration complètement folle, record insolite). N'invente RIEN.\n"
                '- "title" : « Le savais-tu dans <anime> ? » (ULTRA COURT, max 46 caractères)\n'
                '- "description" : UNE seule phrase ultra courte, drôle et percutante (max 115 caractères, texte brut sans HTML)\n'
                '- "key_points" : [] (OBLIGATOIRE : liste vide, aucun bullet point !)\n'
                '- "image_prompt" : prompt en anglais pour une scène drôle de cet anime sans texte\n'
            )
        else:
            editorial_rules = (
                "Réponds UNIQUEMENT en JSON valide (objet) avec les clés :\n"
                '- "title" : titre court et percutant en français (max 70 caractères)\n'
                '- "description" : accroche reformulée en français (max 260 caractères, sans HTML)\n'
                '- "key_points" : liste de 2 à 3 points clés très courts en français\n'
                '- "image_prompt" : prompt en anglais pour adapter/sublimer cette image en 9:16 sans texte\n'
            )
        prompt = (
            "Tu es un directeur éditorial expert en anime/manga pour Telegram et TikTok.\n"
            "Analyse l'image jointe ET les informations brutes ci-dessous.\n"
            f"Catégorie cible : {category.label} ({category.value}).\n"
            f"Titre source : {item.title}\n"
            f"Personnage principal : {item.main_character_name or 'N/A'}\n"
            f"Description brute : {item.raw_description[:700]}\n"
            f"Note moyenne : {item.score if item.score is not None else 'N/A'}\n"
            f"Année : {item.year if item.year is not None else 'N/A'}\n\n"
            "Réponds UNIQUEMENT en JSON valide (objet).\n"
            f"{editorial_rules}"
        )
        encoded_img = base64.b64encode(image_bytes).decode("ascii")
        url = f"{GEMINI_API_BASE}/{self._text_model}:generateContent"
        body: dict[str, Any] = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime_type, "data": encoded_img}},
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.7,
            },
        }
        data = await self._post_json(url, body, timeout=45.0)
        try:
            raw_text = str(data["candidates"][0]["content"]["parts"][0]["text"])
            parsed = json.loads(raw_text)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise AIGenerationError(f"Invalid multimodal JSON returned by Gemini: {exc}") from exc
        if not isinstance(parsed, dict):
            raise AIGenerationError("Gemini multimodal response must be a JSON object.")

        title = str(parsed.get("title", item.title)).strip()[:120] or item.title
        description = str(parsed.get("description", item.raw_description)).strip()[:800]
        raw_points = parsed.get("key_points")
        if category is Category.ANECDOTE:
            key_points: tuple[str, ...] = ()
        else:
            key_points = (
                tuple(str(p).strip()[:80] for p in raw_points if str(p).strip())[:3]
                if isinstance(raw_points, list)
                else ()
            )
        image_prompt = (
            str(parsed.get("image_prompt", "")).strip()
            or f"Enhanced vertical 9:16 anime visual based on {item.title}, vibrant lighting, no text"
        )
        return EnrichedSlideDraft(
            title=title,
            description=description or item.raw_description[:260],
            key_points=key_points,
            image_prompt=image_prompt,
            source_url=item.source_url,
            credit=f"Source : {item.title} ({item.source})",
        )


async def enrich_and_store_from_sources(
    service: CarouselService,
    generator: GeminiCarouselGenerator,
    *,
    category: Category,
    count: int = 3,
    source_client: AniListClient | None = None,
    renderer: SlideRenderer | None = None,
) -> list[Slide]:
    """AI-First orchestrator: AniList real image + text -> Gemini multimodal -> Pillow 9:16 -> SQLite."""
    anilist = source_client or AniListClient()
    items = await fetch_raw_items(category, limit=count, client=anilist)
    prepared: list[tuple[RawAnimeItem, bytes, str, EnrichedSlideDraft]] = []

    for item in items:
        if not item.image_url and not item.candidate_image_urls:
            continue
        try:
            image_bytes, mime_type = await anilist.select_best_image(
                item,
                prefer_aesthetic_art=(category is Category.ANECDOTE),
            )
        except AnimeSourceError as exc:
            logger.warning("Skipping %s (image download failed): %s", item.title, exc)
            continue

        enriched = await generator.enrich_with_image(
            item=item,
            category=category,
            image_bytes=image_bytes,
            mime_type=mime_type,
        )
        prepared.append((item, image_bytes, mime_type, enriched))

    total = len(prepared)
    created: list[Slide] = []
    for idx, (_item, image_bytes, mime_type, enriched) in enumerate(prepared, start=1):
        if renderer is not None:
            hd_bytes, _ = await enhance_image_bytes(image_bytes, mode="anime", min_width=1080)
            media_path = renderer.render_to_file(
                SlideRenderInput(
                    category=category,
                    title=enriched.title,
                    description=enriched.description,
                    index=idx,
                    total=total,
                    key_points=enriched.key_points,
                    credit=enriched.credit,
                    image_bytes=hd_bytes,
                )
            )
        else:
            media_path = generator.save_media_bytes(image_bytes, mime_type=mime_type)

        bullets = "\n".join(f"• {pt}" for pt in enriched.key_points)
        full_desc = f"{enriched.description}\n\n{bullets}" if bullets else enriched.description
        if enriched.credit:
            full_desc = f"{full_desc}\n\n{enriched.credit}"

        slide = service.create_slide(
            category=category,
            title=enriched.title,
            description=full_desc[:800],
            media_url=media_path,
            action_url=enriched.source_url,
            action_label="Fiche AniList" if enriched.source_url else None,
        )
        created.append(slide)
    return created


def build_fallback_tiktok_caption(slides: list[Slide], category: Category) -> str:
    """Build a tone-matched French TikTok caption without calling Gemini."""
    joined_titles = " ".join(s.title.lower() for s in slides)
    if "hommage" in joined_titles or "en mémoire" in joined_titles:
        header = "🕊️ HOMMAGES AUX LÉGENDES DE L'ANIMATION & DU MANGA 🕊️"
        intro = "Merci pour leurs mondes, leurs traits et leurs voix éternelles. 🖤"
        cta = "💬 Quelle œuvre ou quel personnage t'a le plus marqué ?"
        tags = "#anime #animefr #manga #hommage #actuanime"
    elif "quiz" in joined_titles:
        header = "❓ QUIZ ANIME — TU VAS FAIRE 3/3 ? ❓"
        intro = "Teste ta culture manga ! Swipe pour découvrir chaque réponse 👀👇"
        cta = "💬 Commente ton score /3 sans tricher !"
        tags = "#anime #animefr #quizanime #manga #otaku"
    elif " vs " in joined_titles:
        header = "⚔️ DUELS ANIME — TU CHOISIS QUI ? ⚔️"
        intro = "Des affrontements impossibles ! Donne ton verdict slide par slide 🔥👇"
        cta = "💬 Dis tes choix en commentaire et tag un pote !"
        tags = "#anime #animefr #duelanime #manga #debat"
    elif "histoire vraie" in joined_titles:
        header = "📖 HISTOIRE VRAIE — LA GENÈSE D'UN CHEF-D'ŒUVRE 📖"
        intro = "Tu ne verras plus jamais cet anime de la même façon 👀👇"
        cta = "💬 Tu connaissais cette histoire ? Dis-le en commentaire !"
        tags = "#anime #animefr #histoireanime #manga #anecdote"
    elif "3 anime" in joined_titles or "sélection" in joined_titles:
        header = "🔥 3 ANIME À VOIR ABSOLUMENT ! 🔥"
        intro = "Enregistre ce carrousel pour ne plus jamais te demander quoi regarder 👀👇"
        cta = "💬 Lequel tu vas lancer ce soir ? Dis-le en commentaire !"
        tags = "#anime #animefr #recommandationanime #manga #pourtoi"
    elif "annonce film" in joined_titles:
        header = "🎬 ANNONCE FILM ANIME À NE PAS RATER ! 🎬"
        intro = "Date de sortie, studio et infos juste ici 👀👇"
        cta = "💬 Tu vas aller le voir au cinéma ? Dis-le en commentaire !"
        tags = "#anime #animefr #filmanime #actuanime #manga"
    else:
        header = f"🔥 {category.label.upper()} — LES SORTIES & ACTUS ANIME À NE PAS RATER ! 🔥"
        intro = "Les fans d'anime sont gâtés ! Voici les temps forts de ce carrousel 👀👇"
        cta = "💬 Lequel tu attends le plus ? Dis-le en commentaire !"
        tags = "#anime #animefr #manga #otaku #pourtoi"

    lines = [header, "", intro, ""]
    for s in slides[:12]:
        lines.append(f"• {s.title}")
    lines.extend(["", cta, tags])
    return "\n".join(lines)[:3800]


async def generate_tiktok_caption(
    slides: list[Slide],
    category: Category,
    generator: GeminiCarouselGenerator | None = None,
) -> str:
    """Generate a viral French TikTok description matching the carousel slides."""
    if not slides:
        return build_fallback_tiktok_caption(slides, category)
    if generator is None:
        return build_fallback_tiktok_caption(slides, category)

    summary = "\n".join(f"- {s.title}: {s.description[:280]}" for s in slides[:12])
    prompt = (
        "Tu es un créateur de contenu anime/manga viral sur TikTok en français.\n"
        f"Catégorie du carrousel : {category.label}.\n"
        "Voici les slides exactes :\n"
        f"{summary}\n\n"
        "Écris UNE description TikTok en français dans ce style précis :\n"
        "- Accroche majuscules avec emojis 🔥 (ex: « 🔥 SORTIES ANIME DU MOIS ! 🔥 »)\n"
        "- 1 courte phrase d'intro dynamique avec emojis\n"
        "- 1 ligne par anime avec un emoji adapté : « <emoji> Titre (date si connue) — mini accroche punchy en 1 phrase ! »\n"
        "- 1 question finale engageante invitant à commenter\n"
        "- À la fin, ajoute EXACTEMENT 5 hashtags maximum optimisés pour l'algorithme TikTok FR "
        "(combine 3 hashtags majeurs de la niche anime comme #anime #animefr #sortiesanime #actuanime #manga "
        "+ 2 hashtags des animes les plus populaires du carrousel). Ne mets JAMAIS plus de 5 hashtags.\n"
        "Règles : texte brut uniquement (pas de Markdown, pas de HTML), max 2200 caractères, n'invente aucun anime absent de la liste."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    body: dict[str, Any] = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.75},
    }
    try:
        data = await generator._post_json(url, body, timeout=30.0)
        raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        if raw:
            return raw[:3800]
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
        logger.warning("TikTok caption generation failed, using fallback: %s", exc)
    return build_fallback_tiktok_caption(slides, category)


async def generate_and_store_carousel(
    service: CarouselService,
    generator: GeminiCarouselGenerator,
    *,
    category: Category,
    topic: str | None = None,
    count: int = 3,
    with_images: bool = True,
) -> list[Slide]:
    """Generate slides (text + optional images) and persist them via CarouselService."""
    drafts = await generator.generate_slides(category=category, topic=topic, count=count)
    created: list[Slide] = []
    for draft in drafts:
        media_url: str | None = None
        if with_images:
            media_url = await generator.generate_image(draft.image_prompt)
        slide = service.create_slide(
            category=category,
            title=draft.title,
            description=draft.description,
            media_url=media_url,
        )
        created.append(slide)
    return created
