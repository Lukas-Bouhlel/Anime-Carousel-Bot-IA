"""'Le Procès d'anime' vertical 9:16 video generator (@actumangaanime).

Structure (45–60s):
1. Hook (opinion + "Prouve-moi le contraire" + spoiler alert)
2. Exhibit (real Japanese anime VO quote via Immersion Kit v2 -> Nadeshiko -> manual MP3,
   original anime screenshot framed in red courtroom evidence card, source label, FR/JA subtitle)
3. Fact #1 & Fact #2 (concrete verified facts supporting the thesis)
4. Best counter-argument (presented fairly) + rebuttal / verdict
5. Outro ("J'ai tort ? Dis-moi pourquoi.")

Narration ALWAYS uses an original ElevenLabs TTS voice (never impersonating any anime VA).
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
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.cleanup import cleanup_old_videos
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
_BG_DARK: Final[tuple[int, int, int]] = (10, 6, 10)
_CRIMSON: Final[tuple[int, int, int]] = (229, 25, 35)
_BRIGHT_RED: Final[tuple[int, int, int]] = (255, 42, 42)
_AMBER: Final[tuple[int, int, int]] = (255, 196, 46)
_WHITE: Final[tuple[int, int, int]] = (255, 255, 255)
_CHANNEL_HANDLE: Final[str] = "@actumangaanime"
_EXHIBIT_PAD_S: Final[float] = 0.35
_MIN_EXHIBIT_DUR_S: Final[float] = 2.6
_TELEGRAM_SAFE_BYTES: Final[int] = 46 * 1024 * 1024
_DEFAULT_SONGS_DIR: Final[Path] = Path("data/songs")


@dataclass(frozen=True, slots=True)
class TrialScene:
    """One timed visual/spoken beat of a 'Le Procès d'anime' video."""

    role: str  # hook | exhibit | fact1 | fact2 | defense | verdict | cta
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
    used_ai_images: int


def get_trial_voice_id() -> str:
    """Return the original TTS voice ID for 'Le Procès d'anime'."""
    custom = os.environ.get("ELEVEN_LABS_TRIAL_VOICE_ID", "").strip()
    if custom:
        return custom
    return os.environ.get("ELEVEN_LABS_DILEMMA_VOICE_ID", "").strip() or DEFAULT_FREE_VOICE_ID


def build_curated_trial_script(key: str) -> TrialScript:
    """Return one of the 3 verified launch episodes (`light`, `eren`, `itachi`)."""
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
                    voiceover="Light Yagami n'est pas un héros. C'est un criminel. Prouve-moi le contraire. Attention, spoilers Death Note.",
                    image_prompt=f"young male mastermind anime character standing in a wooden defendant dock, cold smirk, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="exhibit",
                    badge="PIÈCE À CONVICTION",
                    headline="« Je suis la justice ! »",
                    voiceover="",
                    image_prompt=f"open black leather notebook resting on a courtroom lectern, glowing dust particles, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact1",
                    badge="FAIT N°1",
                    headline="LIND L. TAILOR (ÉP. 2)",
                    voiceover="Premier fait. Dès l'épisode 2, il tue Lind L. Tailor en direct. Il pense tuer L. Son seul tort ? L'avoir contredit à la télé. Un vrai justicier ne condamne pas à mort pour une insulte.",
                    image_prompt=f"cracked giant television monitor looming behind a high wooden judge bench, shadowy silhouettes, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact2",
                    badge="FAIT N°2",
                    headline="FBI & NAOMI MISORA",
                    voiceover="Deuxième fait. Il ne tue pas que des criminels. Il élimine Raye Penber et toute son équipe du FBI. Puis il manipule sa fiancée, Naomi Misora, jusqu'au suicide. Des innocents qui faisaient juste leur métier.",
                    image_prompt=f"scattered detective folders and metal badges lying on a stone courtroom floor, long shadows, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="defense",
                    badge="DÉFENSE",
                    headline="MOINS DE CRIMES ?",
                    voiceover="L'argument des fans de Kira ? La peur aurait fait chuter la criminalité dans le monde. C'est vrai que l'œuvre montre un recul massif du crime. Mais à quel prix ?",
                    image_prompt=f"heavy brass scales of justice tilted sharply wrapped in dark iron chains, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="verdict",
                    badge="VERDICT",
                    headline="PEUR ≠ JUSTICE",
                    voiceover="La peur, ce n'est pas de la justice. Un monde où un seul lycéen décide qui vit ou meurt, sans procès, et supprime qui lui résiste… c'est une dictature.",
                    image_prompt=f"wooden judge gavel slamming down on a sound block, sharp red rim lighting and sparks, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="cta",
                    badge="DÉBAT",
                    headline="J'AI TORT ?",
                    voiceover="J'ai tort ? Dis-moi pourquoi.",
                    image_prompt=f"wide symmetrical view of an empty courtroom, lone shadowed male silhouette facing camera, {_COURTROOM_STYLE_SUFFIX}",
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
            quote_ja="俺は進み続ける… 敵を駆逐するまで",
            quote_fr="« Je continuerai d'avancer… jusqu'à détruire mes ennemis. »",
            source_label="L'Attaque des Titans · S4 Ép. 5",
            vo_queries=(
                VOQuerySpec(
                    query_ja="俺は進み続ける",
                    anime_en="Attack on Titan Final Season",
                    nadeshiko_media_id="cqlbG1y3oMcS",
                    episode=5,
                ),
                VOQuerySpec(
                    query_ja="敵を駆逐するまで",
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
                    voiceover="Eren Jäger avait tort. Du début à la fin. Prouve-moi le contraire. Attention, spoilers L'Attaque des Titans.",
                    image_prompt=f"long-haired male anime prisoner standing in a courtroom dock wearing dark coat, iron wrist cuffs, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="exhibit",
                    badge="PIÈCE À CONVICTION",
                    headline="« J'avancerai jusqu'au bout »",
                    voiceover="",
                    image_prompt=f"clenched scarred male hand inside a foggy courtroom hall, faint crimson lightning outside windows, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact1",
                    badge="FAIT N°1",
                    headline="80 % DE L'HUMANITÉ",
                    voiceover="Premier fait. Le Grand Terrassement écrase quatre-vingts pour cent de l'humanité hors de Paradis. Des milliards de civils, dont des enfants qui n'avaient aucun pouvoir et rien décidé.",
                    image_prompt=f"enormous colossal titan silhouette looming behind towering cracked stained-glass courtroom windows, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="fact2",
                    badge="FAIT N°2",
                    headline="PARADIS FINIT DÉTRUITE",
                    voiceover="Deuxième fait. Son plan n'apporte même pas une paix durable. Dans la scène post-générique du final, l'île de Paradis finit bombardée et détruite des années plus tard. La guerre continue.",
                    image_prompt=f"broken miniature stone walled island model covered in ash on a courtroom evidence table, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="defense",
                    badge="DÉFENSE",
                    headline="SAUVER SES AMIS ?",
                    voiceover="L'argument pour Eren est honnête. Le monde voulait raser Paradis. Il a voulu protéger ses amis, leur offrir une vie longue et supprimer le pouvoir des Titans.",
                    image_prompt=f"worn dark red cloth scarf folded on a wooden witness railing under a narrow spotlight beam, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="verdict",
                    badge="VERDICT",
                    headline="SURVIE ≠ GÉNOCIDE",
                    voiceover="Mais protéger les siens ne légitime pas l'extermination des autres. Et face à Armin, Eren reconnaît lui-même qu'il a aussi suivi sa propre obsession de liberté.",
                    image_prompt=f"cracked glass hourglass spilling red sand beside a heavy wooden gavel, {_COURTROOM_STYLE_SUFFIX}",
                ),
                TrialScene(
                    role="cta",
                    badge="DÉBAT",
                    headline="J'AI TORT ?",
                    voiceover="J'ai tort ? Dis-moi pourquoi.",
                    image_prompt=f"massive ancient tree silhouette visible through towering open courtroom double doors, drifting embers, {_COURTROOM_STYLE_SUFFIX}",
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
        quote_fr="« Pardonne-moi, Sasuke… ce sera pour une prochaine fois. »",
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
                voiceover="Itachi Uchiha n'est pas un héros. C'est un personnage tragique, pas un modèle. Prouve-moi le contraire. Spoilers Naruto.",
                image_prompt=f"calm dark-haired male anime shinobi in black high-collared cloak standing in a courtroom dock, floating feathers, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="exhibit",
                badge="PIÈCE À CONVICTION",
                headline="« Pardonne-moi, Sasuke… »",
                voiceover="",
                image_prompt=f"flock of black crows exploding upward inside a tall shadowed courtroom hall, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="fact1",
                badge="FAIT N°1",
                headline="MASSACRE DU CLAN",
                voiceover="Premier fait. Dans Naruto Shippuden, épisodes 139 à 141, on apprend qu'il a massacré son propre clan sur ordre des dirigeants de Konoha. Pas seulement des comploteurs : des civils innocents aussi.",
                image_prompt=f"cracked porcelain mask and broken wooden clan fan resting on a dark courtroom evidence table, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="fact2",
                badge="FAIT N°2",
                headline="TSUKUYOMI SUR SASUKE",
                voiceover="Deuxième fait. À l'épisode 85 de Naruto classique, il enferme son petit frère Sasuke dans le Tsukuyomi. Il le force à revivre le meurtre de leurs parents pour nourrir sa haine. Un traumatisme à vie.",
                image_prompt=f"surreal warped courtroom corridor lit by a giant red moon overhead, floating mirror shards, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="defense",
                badge="DÉFENSE",
                headline="GUERRE ÉVITÉE ?",
                voiceover="L'argument pour Itachi est fort. Il était encore adolescent, coincé par la direction de Konoha. Il a porté toute la honte seul pour éviter une guerre civile et sauver Sasuke.",
                image_prompt=f"scratched metal shinobi headband resting beside a torn blank photo frame on a witness stand, {_COURTROOM_STYLE_SUFFIX}",
            ),
            TrialScene(
                role="verdict",
                badge="VERDICT",
                headline="VICTIME ≠ HÉROS",
                voiceover="C'est tragique, oui. Mais être manipulé par un système ne transforme pas un massacre en acte héroïque. On peut avoir de la peine pour Itachi… sans l'appeler un héros.",
                image_prompt=f"two gentle fingers silhouette reaching forward in quiet shadows above a wooden courtroom rail, {_COURTROOM_STYLE_SUFFIX}",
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
    """Build a structured custom 'Le Procès d'anime' episode for any anime character."""
    char_clean = " ".join(character.split()).strip()[:60] or "Lelouch"
    op_line = f"Avis imposé par le créateur : {opinion.strip()}" if (opinion and opinion.strip()) else (
        "Propose un avis tranché, honnête et très débattu en 1 phrase."
    )
    if generator is None:
        thesis = (opinion or "").strip() or f"{char_clean} a fait plus de mal que de bien malgré ses intentions."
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
                TrialScene("fact1", "FAIT N°1", "PREMIER FAIT", f"Premier fait : ses choix ont eu un coût énorme pour des innocents.", f"broken scales of justice wrapped in iron chains, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("fact2", "FAIT N°2", "DEUXIÈME FAIT", "Deuxième fait : même quand il voulait bien faire, la méthode reste discutable.", f"scattered sealed case files on stone courtroom floor, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("defense", "DÉFENSE", "SON ARGUMENT", "Son meilleur argument ? Il était face à un système cruel et cherchait à protéger les siens.", f"narrow beam of light over witness bench, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("verdict", "VERDICT", "NUANCE OBLIGATOIRE", "Mais de bonnes intentions ne suffisent pas à effacer les conséquences.", f"wooden judge gavel striking sound block with red sparks, {_COURTROOM_STYLE_SUFFIX}"),
                TrialScene("cta", "DÉBAT", "J'AI TORT ?", "J'ai tort ? Dis-moi pourquoi.", f"empty dark courtroom wide symmetrical shot, {_COURTROOM_STYLE_SUFFIX}"),
            ),
            title=f"Le Procès de {char_clean} ⚖️",
            description=f"⚠ Spoilers. {thesis} J'ai tort ? Défends ton camp en commentaire 👇",
            hashtags=("#LeProcesDanime", "#ActuAnime", "#DebatAnime", "#Anime", "#Manga"),
            pinned_comment=f"Pour toi, {char_clean} a eu raison ou tort ? Une seule raison 👇",
        )

    prompt = (
        "Tu es le scénariste de la série TikTok « Le Procès d'anime » (@actumangaanime).\n"
        "Écris en français avec des phrases courtes et un ton direct (vidéo 9:16 de 45 à 58 secondes).\n"
        f"Personnage : {char_clean}\n"
        f"{op_line}\n\n"
        "RÈGLES CRITIQUES :\n"
        "- N'invente AUCUN chiffre, numéro d'épisode incertain ni citation inventée ! Si tu n'es pas sûr de l'épisode, écris « à vérifier ».\n"
        "- Structure exacte : hook (avis + « Prouve-moi le contraire » + alerte spoilers), pièce à conviction VO (quote_ja très courte connue si 100% sûre sinon vide), "
        "fact1 (fait précis avéré), fact2 (2e fait précis avéré), defense (meilleur argument adverse présenté honnêtement), "
        "verdict (réponse tranchée), cta (« J'ai tort ? Dis-moi pourquoi. »).\n"
        "- Chaque `image_prompt` est en anglais et se termine par : `dark anime courtroom, red dramatic light, 9:16, no text`.\n"
        "- Réponds UNIQUEMENT en JSON valide :\n"
        '{"character": "...", "anime": "...", "anime_en": "...", "opinion": "...", '
        '"quote_ja": "...", "quote_fr": "...", "source_label": "...", "episode": null, '
        '"scenes": {"hook": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"exhibit": {"headline": "...", "image_prompt": "..."}, '
        '"fact1": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
        '"fact2": {"headline": "...", "voiceover": "...", "image_prompt": "..."}, '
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
            ("fact1", "FAIT N°1"),
            ("fact2", "FAIT N°2"),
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
            if filler not in tags:
                tags = (*tags, filler)
            else:
                tags = (*tags, f"#Anime{len(tags)}")

        return TrialScript(
            episode_key=re.sub(r"[^a-z0-9]+", "_", char_clean.lower()).strip("_") or "custom",
            character=str(obj.get("character") or char_clean).strip(),
            anime=anime_name,
            opinion=str(obj.get("opinion") or thesis_default(char_clean)).strip(),
            quote_ja=q_ja,
            quote_fr=q_fr or "« Extrait VO vérifié »",
            source_label=src_lbl,
            vo_queries=vo_queries,
            scenes=tuple(built_scenes),
            title=str(obj.get("title") or f"Le Procès de {char_clean} ⚖️").strip(),
            description=str(obj.get("description") or f"⚠ Spoilers. J'ai tort ? Défends ton camp 👇").strip(),
            hashtags=tags,
            pinned_comment=str(obj.get("pinned_comment") or f"Tu défends ou tu condamnes {char_clean} ? 👇").strip(),
        )
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("Custom trial script generation fallback used (%s): %s", char_clean, exc)
        return await generate_custom_trial_script(char_clean, opinion, generator=None)


def thesis_default(character: str) -> str:
    return f"{character} n'est pas aussi irréprochable que les fans le pensent."


def render_courtroom_backdrop(role: str, seed: int = 0) -> bytes:
    """Render a moody dark-crimson 1080×1920 courtroom backdrop (fallback when image AI is unavailable)."""
    img = Image.new("RGB", (SLIDE_WIDTH, SLIDE_HEIGHT), _BG_DARK)
    draw = ImageDraw.Draw(img, "RGBA")
    rng = random.Random(seed + sum(ord(c) for c in role))

    # Dramatic crimson overhead spotlight gradient
    cx = SLIDE_WIDTH // 2
    for r in range(980, 40, -24):
        alpha = int(max(4, 88 * (1.0 - (r / 980.0)) ** 1.7))
        draw.ellipse([cx - r, 220 - int(r * 0.7), cx + r, 220 + int(r * 1.1)], fill=(190, 18, 28, alpha))

    # Architectural courtroom pillars
    for px in (40, 170, 880, 1000):
        draw.rectangle([px, 0, px + 46, SLIDE_HEIGHT], fill=(22, 10, 14, 215))
        draw.line([(px + 46, 0), (px + 46, SLIDE_HEIGHT)], fill=(150, 22, 32, 95), width=2)

    # Judge bench / wooden dock silhouettes
    bench_y = 1140
    draw.rectangle([0, bench_y, SLIDE_WIDTH, SLIDE_HEIGHT], fill=(14, 7, 10, 245))
    draw.line([(0, bench_y), (SLIDE_WIDTH, bench_y)], fill=(210, 32, 42, 175), width=4)
    draw.polygon([(140, bench_y), (940, bench_y), (1040, bench_y + 180), (40, bench_y + 180)], fill=(30, 10, 14, 220))

    # Role-specific dramatic silhouette motif in center
    if role in {"defense", "fact1"}:
        # Tilted scales of justice
        draw.line([(cx, 540), (cx, 1040)], fill=(220, 40, 48, 170), width=10)
        draw.line([(cx - 260, 620), (cx + 260, 700)], fill=(235, 55, 62, 195), width=10)
        draw.polygon([(cx - 320, 820), (cx - 200, 820), (cx - 260, 620)], outline=(245, 70, 70, 170), width=4)
        draw.polygon([(cx + 200, 900), (cx + 320, 900), (cx + 260, 700)], outline=(245, 70, 70, 170), width=4)
    elif role == "verdict":
        # Stylized tilted judge gavel + sound block
        g_layer = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        gd = ImageDraw.Draw(g_layer)
        gd.rounded_rectangle([cx - 170, 560, cx + 170, 690], radius=22, fill=(52, 14, 20, 235), outline=(*_BRIGHT_RED, 235), width=6)
        gd.line([(cx - 135, 560), (cx - 135, 690)], fill=(255, 196, 46, 200), width=6)
        gd.line([(cx + 135, 560), (cx + 135, 690)], fill=(255, 196, 46, 200), width=6)
        gd.rounded_rectangle([cx - 26, 686, cx + 26, 980], radius=12, fill=(44, 12, 18, 235), outline=(*_BRIGHT_RED, 210), width=5)
        rot = g_layer.rotate(-24, center=(cx, 740), resample=Image.Resampling.BICUBIC)
        img_rgba = img.convert("RGBA")
        img_rgba = Image.alpha_composite(img_rgba, rot)
        img = img_rgba.convert("RGB")
        draw = ImageDraw.Draw(img, "RGBA")
        draw.rounded_rectangle([cx - 175, 985, cx + 175, 1038], radius=14, fill=(65, 16, 24, 245), outline=(*_BRIGHT_RED, 220), width=5)
    elif role == "cta":
        # Clean dimmed crimson halo so "J'AI TORT ?" pops with maximum contrast
        draw.ellipse([cx - 330, 510, cx + 330, 1050], fill=(95, 10, 18, 70), outline=(*_BRIGHT_RED, 110), width=4)
    elif role == "fact2":
        # Vertical courtroom bars / prison shadow
        for bx in range(180, 940, 95):
            draw.rectangle([bx, 220, bx + 20, bench_y], fill=(26, 8, 12, 230), outline=(185, 24, 34, 110), width=2)
    else:
        # Dramatic red halo + shadowed defendant silhouette behind spotlight
        draw.ellipse([cx - 250, 480, cx + 250, 980], outline=(*_BRIGHT_RED, 165), width=8)
        draw.ellipse([cx - 190, 540, cx + 190, 920], fill=(120, 12, 22, 90))
        draw.ellipse([cx - 88, 600, cx + 88, 776], fill=(18, 8, 12, 240))
        draw.chord([cx - 195, 765, cx + 195, 1210], start=180, end=360, fill=(18, 8, 12, 240))

    # Drifting crimson embers
    for _ in range(55):
        ex = rng.randint(40, SLIDE_WIDTH - 40)
        ey = rng.randint(120, SLIDE_HEIGHT - 160)
        er = rng.randint(2, 6)
        ea = rng.randint(60, 195)
        draw.ellipse([ex - er, ey - er, ex + er, ey + er], fill=(255, rng.randint(40, 110), 40, ea))

    buf = io.BytesIO()
    img.filter(ImageFilter.GaussianBlur(radius=0.6)).save(buf, format="PNG")
    return buf.getvalue()


def _compose_exhibit_base(
    backdrop_bytes: bytes,
    vo_image_bytes: bytes | None,
) -> bytes:
    """Frame the real anime VO screenshot inside a glowing crimson courtroom evidence card."""
    with Image.open(io.BytesIO(backdrop_bytes)) as raw_bg:
        bg = ImageOps.fit(raw_bg.convert("RGB"), (SLIDE_WIDTH, SLIDE_HEIGHT)).convert("RGBA")
    if vo_image_bytes is None:
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()

    try:
        with Image.open(io.BytesIO(vo_image_bytes)) as raw_vo:
            vo_rgb = raw_vo.convert("RGB")
    except OSError:
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()

    # Darken background slightly so the original anime frame pops sharply
    shade = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (8, 4, 8, 175))
    bg = Image.alpha_composite(bg, shade)

    card_w, card_h = 940, 528
    card_x = (SLIDE_WIDTH - card_w) // 2
    card_y = 580
    framed = ImageOps.fit(vo_rgb, (card_w, card_h), method=Image.Resampling.LANCZOS)

    glow = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.rounded_rectangle(
        [card_x - 16, card_y - 16, card_x + card_w + 16, card_y + card_h + 16],
        radius=28,
        fill=(255, 30, 38, 145),
    )
    bg = Image.alpha_composite(bg, glow.filter(ImageFilter.GaussianBlur(radius=22)))

    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, card_w, card_h], radius=22, fill=255)
    bg.paste(framed, (card_x, card_y), mask)

    border = ImageDraw.Draw(bg, "RGBA")
    border.rounded_rectangle(
        [card_x, card_y, card_x + card_w, card_y + card_h],
        radius=22,
        outline=(*_BRIGHT_RED, 245),
        width=6,
    )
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
    fonts_dir: str | Path | None = "assets/fonts",
) -> bytes:
    """Render transparent 1080×1920 RGBA overlay for one 'Le Procès d'anime' scene."""
    fdir = Path(fonts_dir) if fonts_dir else None
    ov = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ov, "RGBA")

    # Top & bottom subtle gradients for razor-sharp readability
    for y in range(0, 320):
        a = int(175 * (1.0 - y / 320.0))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 4, 8, a))
    for y in range(1340, SLIDE_HEIGHT):
        a = int(195 * ((y - 1340) / (SLIDE_HEIGHT - 1340)))
        draw.line([(0, y), (SLIDE_WIDTH, y)], fill=(8, 4, 8, a))

    # Top bar: role badge + @actumangaanime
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
        # Crisp vector amber warning triangle (no missing-emoji tofu box)
        tx, ty = 92, 192
        draw.polygon([(tx, ty - 11), (tx - 12, ty + 10), (tx + 12, ty + 10)], fill=(*_AMBER, 255))
        draw.line([(tx, ty - 5), (tx, ty + 3)], fill=(15, 10, 10, 255), width=3)
        draw.ellipse([tx - 1, ty + 5, tx + 2, ty + 8], fill=(15, 10, 10, 255))
        draw.text((112, 192), sp_txt, font=sp_font, fill=(*_AMBER, 255), anchor="lm")

        title_font = _load_font(78, "impact", fdir)
        draw.text((SLIDE_WIDTH // 2 + 4, 344), scene.headline, font=title_font, fill=(0, 0, 0, 235), anchor="mm")
        draw.text((SLIDE_WIDTH // 2, 340), scene.headline, font=title_font, fill=_WHITE, anchor="mm")
        sub_font = _load_font(34, "display", fdir)
        draw.text((SLIDE_WIDTH // 2, 422), "PROUVE-MOI LE CONTRAIRE", font=sub_font, fill=_BRIGHT_RED, anchor="mm")
    elif scene.role == "exhibit":
        src_font = _load_font(28, "display", fdir)
        sbox = draw.textbbox((0, 0), source_label, font=src_font)
        sw = int(sbox[2] - sbox[0]) + 48
        cx = SLIDE_WIDTH // 2
        draw.rounded_rectangle([cx - sw // 2, 492, cx + sw // 2, 548], radius=14, fill=(14, 8, 12, 235), outline=(*_BRIGHT_RED, 230), width=3)
        draw.text((cx, 520), source_label, font=src_font, fill=_WHITE, anchor="mm")

        # Real Japanese quote above FR subtitle using installed CJK font (never tofu boxes)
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
        draw.text((cx + 5, 705), "J'AI TORT ?", font=big_font, fill=(0, 0, 0, 240), anchor="mm")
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
        draw.text((SLIDE_WIDTH // 2 + 4, 244), scene.headline, font=hl_font, fill=(0, 0, 0, 235), anchor="mm")
        draw.text((SLIDE_WIDTH // 2, 240), scene.headline, font=hl_font, fill=_WHITE, anchor="mm")
        draw.rounded_rectangle([SLIDE_WIDTH // 2 - 90, 286, SLIDE_WIDTH // 2 + 90, 294], radius=4, fill=(*badge_color, 255))

    buf = io.BytesIO()
    ov.save(buf, format="PNG")
    return buf.getvalue()


def _make_silence_wav(path: Path, duration_s: float) -> None:
    ff = resolve_ffmpeg_bin()
    subprocess.run(
        [
            ff,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            f"{duration_s:.3f}",
            str(path),
        ],
        check=True,
        timeout=20,
    )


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
    exhibit_window: tuple[float, float] | None = None,
    music_path: Path | None = None,
    fps: int = 30,
) -> list[str]:
    """Assemble the 7-scene 'Le Procès d'anime' vertical MP4 with muted BGM ducking during VO exhibit."""
    n = len(base_paths)
    total_d = sum(durations)
    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for bp in base_paths:
        cmd.extend(["-i", str(bp)])
    for op in overlay_paths:
        cmd.extend(["-i", str(op)])
    for ap in audio_paths:
        cmd.extend(["-i", str(ap)])
    bgm_idx: int | None = None
    if music_path is not None:
        bgm_idx = n * 2 + len(audio_paths)
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filters: list[str] = []
    v_labels: list[str] = []
    for i in range(n):
        d = durations[i]
        frames = max(1, int(round(d * fps)))
        z_expr = f"1.0+0.055*(on/{frames})" if i % 2 == 0 else f"1.055-0.055*(on/{frames})"
        ov_i = n + i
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
        if exhibit_window is not None:
            ex_s, ex_e = exhibit_window
            vol_expr = f"if(between(t,{ex_s:.2f},{ex_e:.2f}),0.0,0.07)"
            bgm_vol = f"volume='{vol_expr}':eval=frame"
        else:
            bgm_vol = "volume=0.07"
        filters.append(
            f"[{bgm_idx}:a]{bgm_vol},afade=t=in:st=0:d=0.45,afade=t=out:st={fade_start:.2f}:d={fade_out_d:.2f}[bgm];"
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
    """Render a full 45–60s 'Le Procès d'anime' MP4 with real Japanese VO exhibit & courtroom visuals."""
    ffmpeg_bin = resolve_ffmpeg_bin()
    resolved_vo = vo_clip
    if resolved_vo is None and script.vo_queries:
        resolved_vo = await fetch_vo_quote_clip(script.vo_queries, nadeshiko_api_key=nadeshiko_api_key)

    source_lbl = resolved_vo.source_label if resolved_vo is not None else script.source_label
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / (output_name or f"trial_{script.episode_key}_{uuid.uuid4().hex[:8]}.mp4")
    chosen_music = pick_background_music(songs_dir)

    used_ai = 0
    with tempfile.TemporaryDirectory(prefix="trial_") as td:
        tmp = Path(td)
        base_paths: list[Path] = []
        ov_paths: list[Path] = []
        audio_paths: list[Path] = []
        durations: list[float] = []
        all_words: list[WordTimestamp] = []
        cum_t = 0.0
        exhibit_window: tuple[float, float] | None = None

        for idx, scene in enumerate(script.scenes):
            # 1) Visual backdrop (AI courtroom illustration when available, else dramatic Pillow courtroom)
            bg_bytes: bytes | None = None
            if generator is not None:
                img_path_str = await generator.generate_image(scene.image_prompt)
                if img_path_str:
                    p = Path(img_path_str)
                    if p.is_file():
                        bg_bytes = p.read_bytes()
                        used_ai += 1
            if bg_bytes is None:
                bg_bytes = render_courtroom_backdrop(scene.role, seed=idx * 17)
            if scene.role == "exhibit":
                bg_bytes = _compose_exhibit_base(bg_bytes, resolved_vo.image_bytes if resolved_vo else None)

            bp = tmp / f"base_{idx}.png"
            bp.write_bytes(bg_bytes)
            base_paths.append(bp)

            op = tmp / f"ov_{idx}.png"
            op.write_bytes(render_trial_overlay(scene, script, source_label=source_lbl))
            ov_paths.append(op)

            # 2) Audio & exact per-scene duration
            if scene.role == "exhibit":
                if resolved_vo is not None:
                    raw_vo_p = tmp / f"vo_raw{resolved_vo.audio_ext or '.mp3'}"
                    raw_vo_p.write_bytes(resolved_vo.audio_bytes)
                    vo_dur = _probe_audio_duration(raw_vo_p, 2.0)
                    seg_dur = max(_MIN_EXHIBIT_DUR_S, vo_dur + (_EXHIBIT_PAD_S * 2))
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
                exhibit_window = (cum_t, cum_t + seg_dur)
                durations.append(seg_dur)
                cum_t += seg_dur
            else:
                spoken = normalize_french_tts_punctuation(scene.voiceover)
                speech = await elevenlabs.synthesize_with_timestamps(spoken)
                ap = tmp / f"voice_{idx}.mp3"
                ap.write_bytes(speech.audio_bytes)
                raw_d = _probe_audio_duration(ap, max(1.2, speech.duration_s))
                seg_dur = raw_d + (0.25 if scene.role != "cta" else 0.7)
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
            exhibit_window=exhibit_window,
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
        duration_s=sum(durations),
        vo_provider=resolved_vo.provider if resolved_vo is not None else None,
        vo_source_label=source_lbl,
        used_ai_images=used_ai,
    )
