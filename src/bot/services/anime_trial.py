"""'Le Procès d'anime' vertical 9:16 video generator (@actumangaanime).

Tight structure (max 45s, 6 scenes):
1. Hook (avis + "Prouve-moi le contraire." + alerte spoilers)
2. Exhibit (real Japanese anime VO quote + moving character clip/GIF inside crimson evidence card,
   source label, FR/JA subtitle — background music keeps playing continuously!)
3. Single strongest concrete fact supporting the thesis
4. Best counter-argument (presented fairly)
5. Verdict / rebuttal
6. Outro ("J'ai tort ? Dis-moi pourquoi.")

Always displays the REAL official anime character design (AniList Character PNG/artwork)
and uses an original ElevenLabs TTS voice (never impersonating any anime VA).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.cleanup import cleanup_old_videos
from bot.services.dilemma_video import fetch_character_gif
from bot.services.elevenlabs_client import (
    DEFAULT_FREE_VOICE_ID,
    ElevenLabsClient,
    WordTimestamp,
    normalize_french_tts_punctuation,
)
from bot.services.narrated_video import _probe_audio_duration, pick_background_music
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH, _load_font
from bot.services.subtitle_builder import build_tiktok_ass, escape_ass_filter_path
from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH, VideoBuildError, resolve_ffmpeg_bin
from bot.services.vo_quote_finder import VOQuerySpec, VOQuoteClip, fetch_vo_quote_clip

logger = logging.getLogger(__name__)

_COURTROOM_STYLE_SUFFIX: Final[str] = "dark anime courtroom, red dramatic light, 9:16, no text"
_ANILIST_URL: Final[str] = "https://graphql.anilist.co"
_BG_DARK: Final[tuple[int, int, int]] = (10, 6, 10)
_CRIMSON: Final[tuple[int, int, int]] = (229, 25, 35)
_BRIGHT_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_AMBER: Final[tuple[int, int, int]] = (255, 196, 46)
_WHITE: Final[tuple[int, int, int]] = (255, 255, 255)
_CHANNEL_HANDLE: Final[str] = "@actumangaanime"
_EXHIBIT_PAD_S: Final[float] = 0.25
_MIN_EXHIBIT_DUR_S: Final[float] = 2.4
_MAX_TRIAL_DURATION_S: Final[float] = 45.0
_DEFAULT_SONGS_DIR: Final[Path] = Path("data/songs")
_EXHIBIT_CARD: Final[tuple[int, int, int, int]] = (70, 580, 940, 528)  # x, y, w, h

_CHARACTER_SEARCH_ALIASES: Final[dict[str, str]] = {
    "eren jäger": "Eren Yeager",
    "eren jager": "Eren Yeager",
    "eren jaeger": "Eren Yeager",
}


@dataclass(frozen=True, slots=True)
class TrialScene:
    """One timed visual/spoken beat of a 'Le Procès d'anime' video."""

    role: str  # hook | exhibit | fact | defense | verdict | cta
    badge: str
    headline: str
    voiceover: str
    image_prompt: str


@dataclass(frozen=True, slots=True)
class TrialScript:
    """Complete production pack for one 'Le Procès d'anime' episode."""

    episode_key: str
    character: str
    anime: str
    opinion: str
    quote_ja: str
    quote_fr: str
    source_label: str
    vo_queries: tuple[VOQuerySpec, ...]
    scenes: tuple[TrialScene, ...]
    title: str
    description: str
    hashtags: tuple[str, ...]
    pinned_comment: str
    spoiler_label: str = "SPOILERS"


@dataclass(frozen=True, slots=True)
class TrialVideoResult:
    """Rendered episode MP4 + companion TikTok publishing pack."""

    mp4_path: Path
    script: TrialScript
    duration_s: float
    vo_provider: str | None
    vo_source_label: str
    used_real_character_art: bool
    used_moving_exhibit: bool


def get_trial_voice_id() -> str:
    """Return the original TTS voice ID for 'Le Procès d'anime'."""
    custom = os.environ.get("ELEVEN_LABS_TRIAL_VOICE_ID", "").strip()
    if custom:
        return custom
    return os.environ.get("ELEVEN_LABS_DILEMMA_VOICE_ID", "").strip() or DEFAULT_FREE_VOICE_ID


def build_curated_trial_script(key: str) -> TrialScript:
    """Return one of the 3 verified, punchy launch episodes (max 45s, 1 strong fact, clean VO)."""
    norm = key.strip().lower()
    if norm == "light":
        return TrialScript(
            episode_key="light",
            character="Light Yagami",
            anime="Death Note",
            opinion="Light Yagami n'est pas un héros : c'est un criminel qui confond justice et pouvoir absolu.",
            quote_ja="僕は正義だ！",
            quote_fr="« Je suis la justice ! »",
            source_label="Death Note · Ép. 12",
            vo_queries=(
                VOQuerySpec(
                    query_ja="僕は正義だ",
                    anime_en="Death Note",
                    ik_deck_slug="death_note",
                    ik_example_id="anime_death_note_000000455",
                    episode=12,
                ),
            ),
            scenes=(
                TrialScene(
                    role="hook",
                    badge="LE PROCÈS D'ANIME",
                    headline="LIGHT = CRIMINEL",
                    voiceover="Light Yagami n'est pas un héros. C'est un criminel. Prouve-moi le contraire. Spoilers Death Note.",
                    image_prompt=f"young male mastermind anime character standing in a wooden defendant dock, cold smirk, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="exhibit",
                    badge="PIÈCE À CONVICTION",
                    headline="« Je suis la justice ! »",
                    voiceover="",
                    image_prompt=f"open black leather notebook resting on a courtroom lectern, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact",
                    badge="LE FAIT",
                    headline="FBI & NAOMI MISORA",
                    voiceover="Il élimine Raye Penber, son équipe du FBI, puis pousse Naomi Misora au suicide. Des innocents qui faisaient juste leur métier.",
                    image_prompt=f"scattered detective folders and metal badges on a stone courtroom floor, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="defense",
                    badge="DÉFENSE",
                    headline="MOINS DE CRIMES ?",
                    voiceover="Ses fans disent que la peur a fait baisser la criminalité. C'est vrai, mais à quel prix ?",
                    image_prompt=f"heavy brass scales of justice tilted sharply wrapped in dark iron chains, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="verdict",
                    badge="VERDICT",
                    headline="PEUR ≠ JUSTICE",
                    voiceover="Un lycéen qui décide seul qui vit ou meurt, sans procès, c'est une dictature.",
                    image_prompt=f"wooden judge gavel slamming down on a sound block, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="cta",
                    badge="DÉBAT",
                    headline="J'AI TORT ?",
                    voiceover="J'ai tort ? Dis-moi pourquoi.",
                    image_prompt=f"empty courtroom wide symmetrical shot, lone male silhouette facing camera, {_COURTROOM_STYLE_SUFFIX}",
                ),
            ),
            title="Le Procès de Light Yagami : criminel, pas héros ⚖️",
            description="⚠ Spoilers Death Note. Beaucoup le voient comme un justicier… mais les faits racontent autre chose. J'ai tort ? Défends Light en commentaire 👇",
            hashtags=("#DeathNote", "#LightYagami", "#LeProcesDanime", "#ActuAnime", "#DebatAnime"),
            pinned_comment="Si tu avais le Death Note, tu l'appellerais héros ou dictateur ? Défends ton camp 👇",
        )

    if norm == "eren":
        return TrialScript(
            episode_key="eren",
            character="Eren Jäger",
            anime="L'Attaque des Titans",
            opinion="Eren Jäger avait tort : même piégé dans un monde cruel, un génocide n'est jamais justifiable.",
            quote_ja="俺は進み続ける",
            quote_fr="« Je continue d'avancer. »",
            source_label="L'Attaque des Titans · S4 Ép. 5",
            vo_queries=(
                VOQuerySpec(
                    query_ja="俺は進み続ける",
                    anime_en="Attack on Titan Final Season",
                    nadeshiko_media_id="cqlbG1y3oMcS",
                    episode=5,
                ),
            ),
            scenes=(
                TrialScene(
                    role="hook",
                    badge="LE PROCÈS D'ANIME",
                    headline="EREN AVAIT TORT",
                    voiceover="Eren Jäger avait tort. Prouve-moi le contraire. Spoilers L'Attaque des Titans.",
                    image_prompt=f"long-haired male anime prisoner standing in a courtroom dock wearing dark coat, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="exhibit",
                    badge="PIÈCE À CONVICTION",
                    headline="« Je continue d'avancer. »",
                    voiceover="",
                    image_prompt=f"clenched scarred male hand inside a foggy courtroom hall, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact",
                    badge="LE FAIT",
                    headline="80 % DE L'HUMANITÉ",
                    voiceover="Le Grand Terrassement écrase quatre-vingts pour cent de l'humanité hors de Paradis. Des milliards de civils et d'enfants qui n'avaient rien décidé.",
                    image_prompt=f"enormous colossal titan silhouette behind towering cracked courtroom windows, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="defense",
                    badge="DÉFENSE",
                    headline="SAUVER SES AMIS ?",
                    voiceover="Le monde voulait raser Paradis. Eren voulait offrir une vie longue à ses amis.",
                    image_prompt=f"worn dark red scarf folded on a wooden witness railing under a spotlight, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="verdict",
                    badge="VERDICT",
                    headline="SURVIE ≠ GÉNOCIDE",
                    voiceover="Protéger ses proches ne justifie jamais un génocide. Et même Paradis finit bombardée plus tard.",
                    image_prompt=f"cracked glass hourglass spilling red sand beside a wooden gavel, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="cta",
                    badge="DÉBAT",
                    headline="J'AI TORT ?",
                    voiceover="J'ai tort ? Dis-moi pourquoi.",
                    image_prompt=f"massive ancient tree silhouette through open courtroom double doors, {_COURTROOM_STYLE_SUFFIX}",
                ),
            ),
            title="Le Procès d'Eren Jäger : il avait tort ⚖️",
            description="⚠ Spoilers fin SNK. Il a écrasé 80 % de l'humanité… et même après ça, la guerre n'a pas cessé. J'ai tort ? Défends Eren en commentaire 👇",
            hashtags=("#AttaqueDesTitans", "#ErenJaeger", "#LeProcesDanime", "#ActuAnime", "#DebatAnime"),
            pinned_comment="Honnêtement : à la place d'Eren, tu aurais choisi le Grand Terrassement ou un autre plan ? 👇",
        )

    return TrialScript(
        episode_key="itachi",
        character="Itachi Uchiha",
        anime="Naruto",
        opinion="Itachi Uchiha est un personnage tragique, pas un héros : ses actes restent impardonnables.",
        quote_ja="許せ サスケ また今度だ",
        quote_fr="« Pardonne-moi, Sasuke… à la prochaine fois. »",
        source_label="Naruto · Ép. 84",
        vo_queries=(
            VOQuerySpec(
                query_ja="許せサスケ",
                anime_en="Naruto",
                nadeshiko_media_id="aciGP3wVIjWj",
                episode=84,
            ),
        ),
        scenes=(
            TrialScene(
                role="hook",
                badge="LE PROCÈS D'ANIME",
                headline="ITACHI ≠ HÉROS",
                voiceover="Itachi Uchiha n'est pas un héros. Prouve-moi le contraire. Spoilers Naruto.",
                image_prompt=f"calm dark-haired male anime shinobi in black cloak in a courtroom dock, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="exhibit",
                badge="PIÈCE À CONVICTION",
                headline="« Pardonne-moi, Sasuke… »",
                voiceover="",
                image_prompt=f"flock of black crows exploding upward inside a tall shadowed courtroom hall, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="fact",
                badge="LE FAIT",
                headline="MASSACRE DU CLAN",
                voiceover="Sur ordre de Konoha, il massacre tout son clan, des innocents compris. Puis il torture Sasuke avec le Tsukuyomi.",
                image_prompt=f"cracked porcelain mask and broken clan fan on a courtroom evidence table, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="defense",
                badge="DÉFENSE",
                headline="GUERRE ÉVITÉE ?",
                voiceover="Il était très jeune, coincé par Konoha, et a porté la honte seul pour éviter une guerre civile.",
                image_prompt=f"scratched metal shinobi headband beside a torn blank photo frame, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="verdict",
                badge="VERDICT",
                headline="VICTIME ≠ HÉROS",
                voiceover="C'est tragique, oui. Mais être victime du système ne transforme pas un massacre en acte héroïque.",
                image_prompt=f"two gentle fingers silhouette reaching forward in quiet courtroom shadows, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="cta",
                badge="DÉBAT",
                headline="J'AI TORT ?",
                voiceover="J'ai tort ? Dis-moi pourquoi.",
                image_prompt=f"empty defendant dock with black crow feathers scattered across the floor, {_COURTROOM_STYLE_SUFFIX}",
            ),
        ),
        title="Le Procès d'Itachi Uchiha : ce n'est pas un héros ⚖️",
        description="⚠ Spoilers Naruto Shippuden. Il s'est sacrifié… mais un personnage tragique n'est pas automatiquement un héros. J'ai tort ? Viens débattre 👇",
        hashtags=("#NarutoShippuden", "#ItachiUchiha", "#LeProcesDanime", "#ActuAnime", "#DebatAnime"),
        pinned_comment="Pour toi, Itachi est un héros sacrifié ou un anti-héros impardonnable ? Une seule raison 👇",
    )


def list_curated_trials() -> tuple[TrialScript, ...]:
    """Return the curated launch episodes."""
    return (
        build_curated_trial_script("light"),
        build_curated_trial_script("eren"),
        build_curated_trial_script("itachi"),
    )


def _enforce_style_suffix(raw_prompt: str) -> str:
    base = re.sub(r"\s+", " ", raw_prompt).strip().rstrip(",.")
    if "dark anime courtroom" in base.lower() and "9:16" in base.lower():
        return base
    return f"{base}, {_COURTROOM_STYLE_SUFFIX}" if base else _COURTROOM_STYLE_SUFFIX


async def generate_custom_trial_script(
    character: str,
    opinion: str | None,
    *,
    generator: GeminiCarouselGenerator | None,
) -> TrialScript:
    """Build a concise custom 'Le Procès d'anime' episode (max 45s, 1 strong fact, natural VO quote)."""
    char_clean = " ".join(character.split()).strip()[:60] or "Lelouch"
    op_line = f"Avis imposé par le créateur : {opinion.strip()}" if (opinion and opinion.strip()) else (
        "Propose un avis tranché, honnête et débattu en 1 phrase."
    )
    if generator is None:
        thesis = (opinion or "").strip() or f"{char_clean} a fait plus de mal que de bien."
        return TrialScript(
            episode_key=re.sub(r"[^a-z0-9]+", "_", char_clean.lower()).strip("_") or "custom",
            character=char_clean,
            anime=char_clean,
            opinion=thesis,
            quote_ja="",
            quote_fr="« Extrait VO à ajouter ou vérifier »",
            source_label=f"{char_clean} · Épisode à vérifier",
            vo_queries=(),
            scenes=(
                TrialScene("hook", "LE PROCÈS D'ANIME", char_clean.upper()[:22], f"{thesis} Prouve-moi le contraire. Spoilers.", f"anime character silhouette representing {char_clean} in defendant dock, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("exhibit", "PIÈCE À CONVICTION", "EXTRAIT VO", "", f"dramatic spotlight on empty wooden evidence lectern, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("fact", "LE FAIT", "PREUVE PRINCIPALE", "Ses choix ont coûté très cher à des innocents qui n'avaient rien demandé.", f"broken scales of justice wrapped in iron chains, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("defense", "DÉFENSE", "SON ARGUMENT", "Son meilleur argument ? Il affrontait un système cruel pour protéger les siens.", f"narrow beam of light over witness bench, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("verdict", "VERDICT", "NUANCE OBLIGATOIRE", "Mais de bonnes intentions n'effacent pas des méthodes impardonnables.", f"wooden judge gavel striking sound block, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("cta", "DÉBAT", "J'AI TORT ?", "J'ai tort ? Dis-moi pourquoi.", f"empty dark courtroom wide symmetrical shot, {_COURTROOM_STYLE_SUFFIX}"),
            ),
            title=f"Le Procès de {char_clean} ⚖️",
            description=f"⚠ Spoilers. {thesis} J'ai tort ? Défends ton camp en commentaire 👇",
            hashtags=("#LeProcesDanime", "#ActuAnime", "#DebatAnime", "#Anime", "#Manga"),
            pinned_comment=f"Pour toi, {char_clean} a eu raison ou tort ? Une seule raison 👇",
        )

    prompt = (
        "Tu es le scénariste de « Le Procès d'anime » (@actumangaanime), format TikTok 9:16 de 35 à 42 secondes MAX.\n"
        "Écris en français, phrases courtes, ton direct, ZERO remplissage.\n"
        f"Personnage : {char_clean}\n"
        f"{op_line}\n\n"
        "RÈGLES STRICTES :\n"
        "- TOTAL VOIX OFF <= 70 mots (la vidéo doit durer MAX 45 secondes !).\n"
        "- 1 SEUL fait précis avéré (n'invente AUCUN chiffre ni épisode incertain ; si tu doutes, écris « à vérifier »).\n"
        "- Réplique VO (`quote_ja`) : prends une réplique COURTE, NORMALE et naturelle du personnage si 100% sûre (sinon vide).\n"
        "- Structure exacte (6 scènes) : hook (avis + « Prouve-moi le contraire. » + spoilers), exhibit (muet), "
        "fact (1 seul fait fort), defense (meilleur argument adverse), verdict (réponse tranchée), cta (« J'ai tort ? Dis-moi pourquoi. »).\n"
        "- Chaque `image_prompt` en anglais finit par `dark anime courtroom, red dramatic light, 9:16, no text`.\n"
        "- Réponds UNIQUEMENT en JSON valide :\n"
        '{"character": "...", "anime": "...", "anime_en": "...", "opinion": "...", '
        '"quote_ja": "...", "quote_fr": "...", "source_label": "...", "episode": null, '
        '"scenes": {"hook": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"exhibit": {"headline": "...", "image_prompt": "..."}, '
        '"fact": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"defense": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"verdict": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"cta": {"headline": "J\'AI TORT ?", "voiceover": "J\'ai tort ? Dis-moi pourquoi.", "image_prompt": "..."}}, '
        '"title": "...", "description": "...", "hashtags": ["#...", "#...", "#...", "#...", "#..."], "pinned_comment": "..."}'
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    try:
        data = await generator._post_json(
            url,
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"},
            },
            timeout=30.0,
        )
        raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
        obj = json.loads(raw)
        if not isinstance(obj, dict) or not isinstance(obj.get("scenes"), dict):
            raise ValueError("Invalid trial JSON")
        s_map = obj["scenes"]
        anime_name = str(obj.get("anime") or char_clean).strip()
        anime_en = str(obj.get("anime_en") or anime_name).strip()
        q_ja = str(obj.get("quote_ja") or "").strip()
        q_fr = str(obj.get("quote_fr") or "").strip()
        src_lbl = str(obj.get("source_label") or f"{anime_name} · Épisode à vérifier").strip()
        ep_raw = obj.get("episode")
        ep_num = int(ep_raw) if isinstance(ep_raw, int) and ep_raw > 0 else None
        vo_queries = (VOQuerySpec(query_ja=q_ja, anime_en=anime_en, episode=ep_num),) if q_ja else ()

        role_meta = (
            ("hook", "LE PROCÈS D'ANIME"),
            ("exhibit", "PIÈCE À CONVICTION"),
            ("fact", "LE FAIT"),
            ("defense", "DÉFENSE"),
            ("verdict", "VERDICT"),
            ("cta", "DÉBAT"),
        )
        built_scenes: list[TrialScene] = []
        for role, badge in role_meta:
            raw_s = s_map.get(role) or {}
            if not isinstance(raw_s, dict):
                raw_s = {}
            vo = "" if role == "exhibit" else str(raw_s.get("voiceover") or "").strip()
            if role == "cta" and not vo:
                vo = "J'ai tort ? Dis-moi pourquoi."
            hl = str(raw_s.get("headline") or badge).strip()[:28]
            ip = _enforce_style_suffix(str(raw_s.get("image_prompt") or f"moody silhouette of {char_clean}"))
            built_scenes.append(TrialScene(role=role, badge=badge, headline=hl, voiceover=vo, image_prompt=ip))

        tags_raw = obj.get("hashtags") or []
        tags = tuple(
            (t if str(t).startswith("#") else f"#{t}").replace(" ", "")
            for t in tags_raw
            if str(t).strip()
        )[:5]
        while len(tags) < 5:
            filler = ("#LeProcesDanime", "#ActuAnime", "#DebatAnime", "#Anime", "#Manga")[len(tags)]
            tags = (*tags, filler if filler not in tags else f"#Anime{len(tags)}")

        return TrialScript(
            episode_key=re.sub(r"[^a-z0-9]+", "_", char_clean.lower()).strip("_") or "custom",
            character=str(obj.get("character") or char_clean).strip(),
            anime=anime_name,
            opinion=str(obj.get("opinion") or f"{char_clean} n'est pas irréprochable.").strip(),
            quote_ja=q_ja,
            quote_fr=q_fr or "« Extrait VO vérifié »",
            source_label=src_lbl,
            vo_queries=vo_queries,
            scenes=tuple(built_scenes),
            title=str(obj.get("title") or f"Le Procès de {char_clean} ⚖️").strip(),
            description=str(obj.get("description") or "⚠ Spoilers. J'ai tort ? Défends ton camp 👇").strip(),
            hashtags=tags,
            pinned_comment=str(obj.get("pinned_comment") or f"Tu défends ou tu condamnes {char_clean} ? 👇").strip(),
        )
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("Custom trial script generation fallback used (%s): %s", char_clean, exc)
        return await generate_custom_trial_script(char_clean, opinion, generator=None)


async def fetch_character_assets(
    character_name: str,
    anime_name: str = "",
    *,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[bytes | None, bytes | None]:
    """Fetch official `(character_portrait_bytes, anime_banner_or_cover_bytes)` from AniList GraphQL."""
    search_name = _CHARACTER_SEARCH_ALIASES.get(character_name.strip().lower(), character_name.strip())
    gql = (
        "query($s: String) {"
        " Character(search: $s) {"
        "  image { large }"
        "  media(perPage: 1, sort: POPULARITY_DESC) { nodes { bannerImage coverImage { extraLarge large } } }"
        " }"
        "}"
    )
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=True)
    try:
        r = await client.post(_ANILIST_URL, json={"query": gql, "variables": {"s": search_name}})
        if r.status_code != 200:
            return (None, None)
        ch = (r.json().get("data") or {}).get("Character") or {}
        portrait_url = str((ch.get("image") or {}).get("large") or "").strip()
        nodes = (ch.get("media") or {}).get("nodes") or []
        key_url = ""
        if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict):
            key_url = str(nodes[0].get("bannerImage") or "").strip()
            if not key_url:
                cov = nodes[0].get("coverImage") or {}
                key_url = str(cov.get("extraLarge") or cov.get("large") or "").strip()

        portrait_bytes: bytes | None = None
        if portrait_url:
            pr = await client.get(portrait_url)
            if pr.status_code == 200 and len(pr.content) > 1024:
                portrait_bytes = pr.content

        key_bytes: bytes | None = None
        if key_url:
            kr = await client.get(key_url)
            if kr.status_code == 200 and len(kr.content) > 1024:
                key_bytes = kr.content
        return (portrait_bytes, key_bytes)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("AniList character asset fetch failed for %s (%s): %s", character_name, anime_name, exc)
        return (None, None)
    finally:
        if owns_client:
            await client.aclose()


def render_courtroom_backdrop(role: str, seed: int = 0) -> bytes:
    """Render a moody dark-crimson 1080×1920 courtroom backdrop."""
    img = Image.new("RGB", (SLIDE_WIDTH, SLIDE_HEIGHT), _BG_DARK)
    draw = ImageDraw.Draw(img, "RGBA")
    rng = random.Random(seed + sum(ord(c) for c in role))

    cx = SLIDE_WIDTH // 2
    for r in range(980, 40, -24):
        alpha = int(max(4, 92 * (1.0 - (r / 980.0)) ** 1.7))
        draw.ellipse([cx - r, 240 - int(r * 0.7), cx + r, 240 + int(r * 1.1)], fill=(195, 18, 28, alpha))

    for px in (40, 170, 880, 1000):
        draw.rectangle([px, 0, px + 46, SLIDE_HEIGHT], fill=(22, 10, 14, 215))
        draw.line([(px + 46, 0), (px + 46, SLIDE_HEIGHT)], fill=(150, 22, 32, 95), width=2)

    bench_y = 1220
    draw.rectangle([0, bench_y, SLIDE_WIDTH, SLIDE_HEIGHT], fill=(14, 7, 10, 245))
    draw.line([(0, bench_y), (SLIDE_WIDTH, bench_y)], fill=(210, 32, 42, 175), width=4)

    for _ in range(55):
        ex = rng.randint(40, SLIDE_WIDTH - 40)
        ey = rng.randint(120, SLIDE_HEIGHT - 160)
        er = rng.randint(2, 6)
        draw.ellipse([ex - er, ey - er, ex + er, ey + er], fill=(255, rng.randint(40, 110), 40, rng.randint(60, 195)))

    buf = io.BytesIO()
    img.filter(ImageFilter.GaussianBlur(radius=0.6)).save(buf, format="PNG")
    return buf.getvalue()


def _compose_character_courtroom_scene(
    backdrop_bytes: bytes,
    portrait_bytes: bytes | None,
    *,
    role: str,
) -> bytes:
    """Showcase the REAL official anime character design framed inside the dark red courtroom."""
    with Image.open(io.BytesIO(backdrop_bytes)) as raw_bg:
        bg = ImageOps.fit(raw_bg.convert("RGB"), (SLIDE_WIDTH, SLIDE_HEIGHT)).convert("RGBA")
    if portrait_bytes is None:
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()
    try:
        with Image.open(io.BytesIO(portrait_bytes)) as raw_char:
            char_rgba = raw_char.convert("RGBA")
    except OSError:
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()

    # Softly bleed a moody red-tinted copy behind the sharp framed character portrait
    bleed = ImageOps.fit(char_rgba.convert("RGB"), (SLIDE_WIDTH, SLIDE_HEIGHT))
    bleed = ImageEnhance.Brightness(bleed).enhance(0.28)
    bleed = bleed.filter(ImageFilter.GaussianBlur(radius=14)).convert("RGBA")
    red_tint = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (150, 10, 18, 95))
    bg = Image.alpha_composite(bg, bleed)
    bg = Image.alpha_composite(bg, red_tint)

    if role == "cta":
        card_w, card_h, card_y = 660, 880, 380
        opacity_dim = 125
    elif role in {"fact", "defense"}:
        card_w, card_h, card_y = 860, 620, 420
        opacity_dim = 0
    else:
        card_w, card_h, card_y = 640, 860, 470
        opacity_dim = 0

    card_x = (SLIDE_WIDTH - card_w) // 2
    framed = ImageOps.fit(char_rgba.convert("RGB"), (card_w, card_h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.2))
    framed = ImageEnhance.Contrast(framed).enhance(1.08)

    # Outer crimson glow behind the official portrait
    glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    glow_col = (255, 196, 46, 125) if role == "defense" else (255, 32, 40, 150)
    gd.rounded_rectangle(
        [card_x - 16, card_y - 16, card_x + card_w + 16, card_y + card_h + 16],
        radius=30,
        fill=glow_col,
    )
    bg = Image.alpha_composite(bg, glow.filter(ImageFilter.GaussianBlur(radius=24)))

    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, card_w, card_h], radius=24, fill=255)
    bg.paste(framed, (card_x, card_y), mask)

    border = ImageDraw.Draw(bg, "RGBA")
    b_col = (*_AMBER, 240) if role == "defense" else (*_BRIGHT_RED, 245)
    border.rounded_rectangle([card_x, card_y, card_x + card_w, card_y + card_h], radius=24, outline=b_col, width=6)

    if opacity_dim > 0:
        bg = Image.alpha_composite(bg, Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (10, 4, 8, opacity_dim)))

    buf = io.BytesIO()
    bg.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def _compose_exhibit_base(
    backdrop_bytes: bytes,
    vo_image_bytes: bytes | None,
    *,
    video_overlay_mode: bool = False,
) -> bytes:
    """Prepare the exhibit scene background; leave clear framed box when compositing a moving clip."""
    with Image.open(io.BytesIO(backdrop_bytes)) as raw_bg:
        bg = ImageOps.fit(raw_bg.convert("RGB"), (SLIDE_WIDTH, SLIDE_HEIGHT)).convert("RGBA")

    shade = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 4, 8, 165))
    bg = Image.alpha_composite(bg, shade)

    card_x, card_y, card_w, card_h = _EXHIBIT_CARD
    glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle(
        [card_x - 16, card_y - 16, card_x + card_w + 16, card_y + card_h + 16],
        radius=20,
        fill=(255, 30, 38, 155),
    )
    bg = Image.alpha_composite(bg, glow.filter(ImageFilter.GaussianBlur(radius=22)))

    if not video_overlay_mode and vo_image_bytes is not None:
        try:
            with Image.open(io.BytesIO(vo_image_bytes)) as raw_vo:
                framed = ImageOps.fit(raw_vo.convert("RGB"), (card_w, card_h), method=Image.Resampling.LANCZOS)
                bg.paste(framed, (card_x, card_y))
        except OSError:
            pass

    border = ImageDraw.Draw(bg, "RGBA")
    border.rectangle([card_x - 3, card_y - 3, card_x + card_w + 3, card_y + card_h + 3], outline=(*_BRIGHT_RED, 250), width=6)

    buf = io.BytesIO()
    bg.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def _load_jp_font(size: int) -> ImageFont.FreeTypeFont | None:
    """Load an installed CJK font for Japanese subtitles (returns None if unavailable)."""
    candidates = (
        Path("C:/Windows/Fonts/YuGothB.ttc"),
        Path("C:/Windows/Fonts/YuGothM.ttc"),
        Path("C:/Windows/Fonts/msgothic.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
    )
    for fp in candidates:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except OSError:
                continue
    return None


def render_trial_overlay(
    scene: TrialScene,
    script: TrialScript,
    *,
    source_label: str,
    draw_exhibit_border: bool = False,
    fonts_dir: str | Path | None = "assets/fonts",
) -> bytes:
    """Render transparent 1080×1920 RGBA overlay for one 'Le Procès d'anime' scene."""
    fdir = Path(fonts_dir) if fonts_dir else None
    ov = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ov, "RGBA")

    for y in range(0, 320):
        a = int(185 * (1.0 - y / 320.0))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 4, 8, a))
    for y in range(1340, SLIDE_HEIGHT):
        a = int(205 * ((y - 1340) / (SLIDE_HEIGHT - 1340)))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 4, 8, a))

    badge_color = _AMBER if scene.role == "defense" else (_BRIGHT_RED if scene.role in {"hook", "verdict", "exhibit"} else _CRIMSON)
    badge_fg = (15, 10, 10, 255) if scene.role == "defense" else (255, 255, 255, 255)
    b_font = _load_font(28, "display", fdir)
    bbox = draw.textbbox((0, 0), scene.badge, font=b_font)
    bw = int(bbox[2] - bbox[0]) + 48
    draw.rounded_rectangle([68, 96, 68 + bw, 152], radius=14, fill=(*badge_color, 252))
    draw.text((68 + bw // 2, 124), scene.badge, font=b_font, fill=badge_fg, anchor="mm")

    h_font = _load_font(24, "semibold", fdir)
    draw.text((SLIDE_WIDTH - 68, 124), _CHANNEL_HANDLE, font=h_font, fill=(255, 255, 255, 225), anchor="rm")

    if scene.role == "hook":
        sp_font = _load_font(24, "display", fdir)
        sp_txt = script.spoiler_label.replace("⚠", "").strip() or "SPOILERS"
        sbox = draw.textbbox((0, 0), sp_txt, font=sp_font)
        sw = int(sbox[2] - sbox[0]) + 62
        draw.rounded_rectangle([68, 170, 68 + sw, 214], radius=10, fill=(20, 12, 14, 235), outline=(*_AMBER, 245), width=2)
        tx, ty = 92, 192
        draw.polygon([(tx, ty - 11), (tx - 12, ty + 10), (tx + 12, ty + 10)], fill=(*_AMBER, 255))
        draw.line([(tx, ty - 5), (tx, ty + 3)], fill=(15, 10, 10, 255), width=3)
        draw.ellipse([tx - 1, ty + 5, tx + 2, ty + 8], fill=(15, 10, 10, 255))
        draw.text((112, 192), sp_txt, font=sp_font, fill=(*_AMBER, 255), anchor="lm")

        title_font = _load_font(78, "impact", fdir)
        draw.text((SLIDE_WIDTH // 2 + 4, 344), scene.headline, font=title_font, fill=(0, 0, 0, 240), anchor="mm")
        draw.text((SLIDE_WIDTH // 2, 340), scene.headline, font=title_font, fill=_WHITE, anchor="mm")
        sub_font = _load_font(34, "display", fdir)
        draw.text((SLIDE_WIDTH // 2, 418), "PROUVE-MOI LE CONTRAIRE", font=sub_font, fill=_BRIGHT_RED, anchor="mm")
    elif scene.role == "exhibit":
        card_x, card_y, card_w, card_h = _EXHIBIT_CARD
        if draw_exhibit_border:
            draw.rectangle(
                [card_x - 3, card_y - 3, card_x + card_w + 3, card_y + card_h + 3],
                outline=(*_BRIGHT_RED, 250),
                width=6,
            )
        src_font = _load_font(28, "display", fdir)
        sbox = draw.textbbox((0, 0), source_label, font=src_font)
        sw = int(sbox[2] - sbox[0]) + 48
        cx = SLIDE_WIDTH // 2
        draw.rounded_rectangle([cx - sw // 2, 492, cx + sw // 2, 548], radius=14, fill=(14, 8, 12, 235), outline=(*_BRIGHT_RED, 230), width=3)
        draw.text((cx, 520), source_label, font=src_font, fill=_WHITE, anchor="mm")

        if script.quote_ja:
            jp_font = _load_jp_font(32)
            if jp_font is not None:
                jp_txt = script.quote_ja
                while len(jp_txt) > 8 and draw.textbbox((0, 0), jp_txt, font=jp_font)[2] > 940:
                    jp_font = _load_jp_font(max(20, int(jp_font.size) - 2)) or jp_font
                    if int(jp_font.size) <= 20:
                        break
                draw.text((cx + 2, 1172), jp_txt, font=jp_font, fill=(0, 0, 0, 230), anchor="mm")
                draw.text((cx, 1170), jp_txt, font=jp_font, fill=(255, 224, 224, 240), anchor="mm")

        q_font = _load_font(48, "display", fdir)
        words = script.quote_fr.split()
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if cur and (draw.textbbox((0, 0), cand, font=q_font)[2] > 900):
                lines.append(cur)
                cur = w
            else:
                cur = cand
        if cur:
            lines.append(cur)
        y_q = 1265
        for ln in lines[:3]:
            draw.text((cx + 3, y_q + 3), ln, font=q_font, fill=(0, 0, 0, 240), anchor="mm")
            draw.text((cx, y_q), ln, font=q_font, fill=_WHITE, anchor="mm")
            y_q += 62
    elif scene.role == "cta":
        cx = SLIDE_WIDTH // 2
        big_font = _load_font(118, "impact", fdir)
        draw.text((cx + 5, 705), "J'AI TORT ?", font=big_font, fill=(0, 0, 0, 245), anchor="mm")
        draw.text((cx, 700), "J'AI TORT ?", font=big_font, fill=_WHITE, anchor="mm")
        draw.rounded_rectangle([cx - 120, 790, cx + 120, 802], radius=6, fill=(*_BRIGHT_RED, 255))
        p_font = _load_font(32, "display", fdir)
        p_txt = "DIS-MOI POURQUOI"
        pb = draw.textbbox((0, 0), p_txt, font=p_font)
        pw = int(pb[2] - pb[0]) + 56
        draw.rounded_rectangle([cx - pw // 2, 836, cx + pw // 2, 902], radius=16, fill=(*_BRIGHT_RED, 252))
        draw.text((cx, 869), p_txt, font=p_font, fill=_WHITE, anchor="mm")
        f_font = _load_font(28, "semibold", fdir)
        draw.text((cx, 954), f"ABONNE-TOI · {_CHANNEL_HANDLE}", font=f_font, fill=(255, 255, 255, 232), anchor="mm")
    else:
        hl_font = _load_font(62, "impact", fdir)
        draw.text((SLIDE_WIDTH // 2 + 4, 244), scene.headline, font=hl_font, fill=(0, 0, 0, 240), anchor="mm")
        draw.text((SLIDE_WIDTH // 2, 240), scene.headline, font=hl_font, fill=_WHITE, anchor="mm")
        draw.rounded_rectangle([SLIDE_WIDTH // 2 - 90, 286, SLIDE_WIDTH // 2 + 90, 294], radius=4, fill=(*badge_color, 255))

    buf = io.BytesIO()
    ov.save(buf, format="PNG")
    return buf.getvalue()


def _make_silence_wav(path: Path, duration_s: float) -> None:
    ff = resolve_ffmpeg_bin()
    subprocess.run(
        [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", f"{duration_s:.3f}", str(path)],
        check=True,
        timeout=20,
    )


def _convert_gif_or_video_to_card_mp4(src_path: Path, dest_mp4: Path, *, fps: int = 30) -> bool:
    """Preconvert an exhibit anime clip/GIF into a clean muted 940×528 H.264 MP4 for reliable overlay."""
    ff = resolve_ffmpeg_bin()
    _, _, card_w, card_h = _EXHIBIT_CARD
    is_gif = src_path.suffix.lower() == ".gif"
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error"]
    if is_gif:
        cmd.extend(["-ignore_loop", "0", "-t", "6.0"])
    cmd.extend(
        [
            "-i",
            str(src_path),
            "-an",
            "-vf",
            f"scale={card_w}:{card_h}:force_original_aspect_ratio=increase,crop={card_w}:{card_h},fps={fps},setsar=1,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-movflags",
            "+faststart",
            str(dest_mp4),
        ]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=35)
        return proc.returncode == 0 and dest_mp4.is_file() and dest_mp4.stat().st_size > 1024
    except (OSError, subprocess.TimeoutExpired):
        return False


def _run_ffmpeg_resilient(cmd: list[str], *, timeout_s: float = 180.0) -> subprocess.CompletedProcess[str]:
    attempts = [
        [cmd[0], "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1", *cmd[1:]],
        [cmd[0], "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1", *cmd[1:]],
    ]
    last_proc: subprocess.CompletedProcess[str] | None = None
    for idx, argv in enumerate(attempts):
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout_s)
        last_proc = proc
        if proc.returncode == 0:
            return proc
        if proc.returncode not in {3221225501, 3221225477} or idx == len(attempts) - 1:
            return proc
        logger.warning("Trial FFmpeg crash (%s); retrying with -threads 1.", proc.returncode)
    assert last_proc is not None
    return last_proc


def build_trial_ffmpeg_cmd(
    ffmpeg_bin: str,
    *,
    base_paths: Sequence[Path],
    overlay_paths: Sequence[Path],
    durations: Sequence[float],
    audio_paths: Sequence[Path],
    ass_path: Path,
    output_path: Path,
    exhibit_video_path: Path | None = None,
    music_path: Path | None = None,
    music_volume: float = 0.09,
    fps: int = 30,
) -> list[str]:
    """Assemble the 6-scene 'Le Procès d'anime' MP4 (max 45s, continuous BGM, moving exhibit clip)."""
    n = len(base_paths)
    total_d = min(_MAX_TRIAL_DURATION_S, sum(durations))
    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for bp in base_paths:
        cmd.extend(["-i", str(bp)])
    for op in overlay_paths:
        cmd.extend(["-i", str(op)])
    for ap in audio_paths:
        cmd.extend(["-i", str(ap)])
    next_idx = n * 2 + len(audio_paths)

    ex_vid_idx: int | None = None
    if exhibit_video_path is not None:
        ex_vid_idx = next_idx
        cmd.extend(["-stream_loop", "-1", "-i", str(exhibit_video_path)])
        next_idx += 1

    bgm_idx: int | None = None
    if music_path is not None:
        bgm_idx = next_idx
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    card_x, card_y, card_w, card_h = _EXHIBIT_CARD
    filters: list[str] = []
    v_labels: list[str] = []
    for i in range(n):
        d = durations[i]
        frames = max(1, int(round(d * fps)))
        z_expr = f"1.0+0.055*(on/{frames})" if i % 2 == 0 else f"1.055-0.055*(on/{frames})"
        ov_i = n + i
        if i == 1 and ex_vid_idx is not None:
            filters.append(
                f"[{i}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps={fps},loop=loop={frames}:size=1:start=0,"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS,setsar=1,format=rgba[bg{i}];"
                f"[{ex_vid_idx}:v]scale={card_w}:{card_h}:force_original_aspect_ratio=increase,"
                f"crop={card_w}:{card_h},fps={fps},trim=end_frame={frames},setpts=PTS-STARTPTS,setsar=1,format=rgba[ev{i}];"
                f"[bg{i}][ev{i}]overlay=x={card_x}:y={card_y}:shortest=1[be{i}];"
                f"[{ov_i}:v]format=rgba[ov{i}];"
                f"[be{i}][ov{i}]overlay=0:0:format=auto:repeatlast=1,format=yuv420p[v{i}]"
            )
        else:
            filters.append(
                f"[{i}:v]scale={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH * 2}:{VIDEO_HEIGHT * 2},"
                f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={frames}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={fps},"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS,setsar=1,format=rgba[b{i}];"
                f"[{ov_i}:v]format=rgba[ov{i}];"
                f"[b{i}][ov{i}]overlay=0:0:format=auto:repeatlast=1,format=yuv420p[v{i}]"
            )
        v_labels.append(f"[v{i}]")

    a_labels: list[str] = []
    for j in range(len(audio_paths)):
        a_in = n * 2 + j
        is_exhibit = j == 1
        vol = "1.25,alimiter=limit=0.92" if is_exhibit else "1.0"
        filters.append(
            f"[{a_in}:a]aresample=44100,aformat=channel_layouts=stereo,volume={vol},asetpts=PTS-STARTPTS[a{j}]"
        )
        a_labels.append(f"[a{j}]")

    ass_escaped = escape_ass_filter_path(ass_path)
    filters.append(
        f"{''.join(v_labels)}concat=n={n}:v=1:a=0,"
        f"drawbox=x=74:y=1528:w=900:h=8:color=white@0.20:t=fill[vbase];"
        f"color=c=black@0.0:s=900x8:r={fps}:d={total_d:.3f},format=rgba[trk];"
        f"color=c=#FF2A2A@0.95:s=900x8:r={fps}:d={total_d:.3f},format=rgba[bar];"
        f"[trk][bar]overlay=x='-900+900*t/{total_d:.3f}':y=0:shortest=1[prog];"
        f"[vbase][prog]overlay=x=74:y=1528:shortest=1,"
        f"ass='{ass_escaped}'[vout]"
    )

    filters.append(f"{''.join(a_labels)}concat=n={len(audio_paths)}:v=0:a=1[narration]")
    audio_map = "[narration]"
    if bgm_idx is not None:
        fade_out_d = min(1.8, max(0.3, total_d * 0.15))
        fade_start = max(0.0, total_d - fade_out_d)
        # Keep music playing continuously even while the anime character speaks!
        filters.append(
            f"[{bgm_idx}:a]volume={music_volume:.2f},"
            f"afade=t=in:st=0:d=0.45,afade=t=out:st={fade_start:.2f}:d={fade_out_d:.2f}[bgm];"
            f"[narration][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
        )
        audio_map = "[aout]"

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "21",
            "-maxrate",
            "4500k",
            "-bufsize",
            "9000k",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            "-t",
            f"{total_d:.3f}",
            str(output_path),
        ]
    )
    return cmd


async def build_trial_video(
    script: TrialScript,
    *,
    elevenlabs: ElevenLabsClient,
    generator: GeminiCarouselGenerator | None = None,
    vo_clip: VOQuoteClip | None = None,
    nadeshiko_api_key: str | None = None,
    songs_dir: str | Path = _DEFAULT_SONGS_DIR,
    output_dir: str | Path = "data/videos",
    output_name: str | None = None,
) -> TrialVideoResult:
    """Render a <= 45s 'Le Procès d'anime' MP4 with official character designs & moving VO clip."""
    ffmpeg_bin = resolve_ffmpeg_bin()
    resolved_vo = vo_clip
    if resolved_vo is None and script.vo_queries:
        resolved_vo = await fetch_vo_quote_clip(script.vo_queries, nadeshiko_api_key=nadeshiko_api_key)

    portrait_bytes, anime_key_bytes = await fetch_character_assets(script.character, script.anime)
    source_lbl = resolved_vo.source_label if resolved_vo is not None else script.source_label
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / (output_name or f"trial_{script.episode_key}_{uuid.uuid4().hex[:8]}.mp4")
    chosen_music = pick_background_music(songs_dir)

    with tempfile.TemporaryDirectory(prefix="trial_") as td:
        tmp = Path(td)
        # Prepare moving exhibit clip (Nadeshiko MP4 -> else HD animated character GIF via 5-source engine)
        exhibit_mp4: Path | None = None
        if resolved_vo is not None and resolved_vo.video_bytes:
            raw_vid = tmp / f"ex_raw{resolved_vo.video_ext or '.mp4'}"
            raw_vid.write_bytes(resolved_vo.video_bytes)
            cand_mp4 = tmp / "exhibit_card.mp4"
            if await asyncio.to_thread(_convert_gif_or_video_to_card_mp4, raw_vid, cand_mp4):
                exhibit_mp4 = cand_mp4
        if exhibit_mp4 is None:
            gif_path = await fetch_character_gif(
                script.character,
                f"{script.character} {script.anime} talking anime gif",
                tmp,
                "exhibit_char",
                serious_only=True,
                generator=generator,
            )
            if gif_path is not None and gif_path.is_file():
                cand_mp4 = tmp / "exhibit_card.mp4"
                if await asyncio.to_thread(_convert_gif_or_video_to_card_mp4, gif_path, cand_mp4):
                    exhibit_mp4 = cand_mp4

        base_paths: list[Path] = []
        ov_paths: list[Path] = []
        audio_paths: list[Path] = []
        durations: list[float] = []
        all_words: list[WordTimestamp] = []
        cum_t = 0.0

        for idx, scene in enumerate(script.scenes):
            bg_bytes = render_courtroom_backdrop(scene.role, seed=idx * 17)
            if scene.role == "exhibit":
                bg_bytes = _compose_exhibit_base(
                    bg_bytes,
                    resolved_vo.image_bytes if resolved_vo else None,
                    video_overlay_mode=(exhibit_mp4 is not None),
                )
            elif scene.role in {"fact", "defense"} and anime_key_bytes is not None:
                bg_bytes = _compose_character_courtroom_scene(bg_bytes, anime_key_bytes, role=scene.role)
            else:
                bg_bytes = _compose_character_courtroom_scene(bg_bytes, portrait_bytes, role=scene.role)

            bp = tmp / f"base_{idx}.png"
            bp.write_bytes(bg_bytes)
            base_paths.append(bp)

            op = tmp / f"ov_{idx}.png"
            op.write_bytes(
                render_trial_overlay(
                    scene,
                    script,
                    source_label=source_lbl,
                    draw_exhibit_border=(scene.role == "exhibit" and exhibit_mp4 is not None),
                )
            )
            ov_paths.append(op)

            if scene.role == "exhibit":
                if resolved_vo is not None:
                    raw_vo_p = tmp / f"vo_raw{resolved_vo.audio_ext or '.mp3'}"
                    raw_vo_p.write_bytes(resolved_vo.audio_bytes)
                    vo_dur = _probe_audio_duration(raw_vo_p, 2.0)
                    seg_dur = max(_MIN_EXHIBIT_DUR_S, min(6.0, vo_dur + (_EXHIBIT_PAD_S * 2)))
                    padded_vo_p = tmp / "vo_exhibit.wav"
                    pad_ms = int(round(_EXHIBIT_PAD_S * 1000))
                    subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(raw_vo_p),
                            "-af",
                            f"adelay={pad_ms}|{pad_ms},apad=pad_dur={seg_dur:.3f}",
                            "-t",
                            f"{seg_dur:.3f}",
                            "-ar",
                            "44100",
                            "-ac",
                            "2",
                            str(padded_vo_p),
                        ],
                        check=True,
                        timeout=25,
                    )
                    audio_paths.append(padded_vo_p)
                else:
                    seg_dur = _MIN_EXHIBIT_DUR_S
                    sil_p = tmp / "exhibit_silence.wav"
                    _make_silence_wav(sil_p, seg_dur)
                    audio_paths.append(sil_p)
                durations.append(seg_dur)
                cum_t += seg_dur
            else:
                spoken = normalize_french_tts_punctuation(scene.voiceover)
                speech = await elevenlabs.synthesize_with_timestamps(spoken)
                ap = tmp / f"voice_{idx}.mp3"
                ap.write_bytes(speech.audio_bytes)
                raw_d = _probe_audio_duration(ap, max(1.0, speech.duration_s))
                seg_dur = raw_d + (0.2 if scene.role != "cta" else 0.55)
                padded_p = tmp / f"voice_pad_{idx}.wav"
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(ap),
                        "-af",
                        f"apad=pad_dur={seg_dur:.3f}",
                        "-t",
                        f"{seg_dur:.3f}",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        str(padded_p),
                    ],
                    check=True,
                    timeout=25,
                )
                audio_paths.append(padded_p)
                for w in speech.words:
                    all_words.append(WordTimestamp(w.word, cum_t + w.start_s, cum_t + w.end_s))
                durations.append(seg_dur)
                cum_t += seg_dur

        ass_path = tmp / "trial.ass"
        ass_path.write_text(build_tiktok_ass(all_words), encoding="utf-8")

        cmd = build_trial_ffmpeg_cmd(
            ffmpeg_bin,
            base_paths=base_paths,
            overlay_paths=ov_paths,
            durations=durations,
            audio_paths=audio_paths,
            ass_path=ass_path,
            output_path=final_path,
            exhibit_video_path=exhibit_mp4,
            music_path=chosen_music,
        )
        proc = await asyncio.to_thread(_run_ffmpeg_resilient, cmd)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:320]
            raise VideoBuildError(f"FFmpeg Procès d'anime failed ({proc.returncode}): {detail}")

    cleanup_old_videos(out_dir)
    return TrialVideoResult(
        mp4_path=final_path,
        script=script,
        duration_s=min(_MAX_TRIAL_DURATION_S, sum(durations)),
        vo_provider=resolved_vo.provider if resolved_vo is not None else None,
        vo_source_label=source_lbl,
        used_real_character_art=(portrait_bytes is not None),
        used_moving_exhibit=(exhibit_mp4 is not None),
    )
