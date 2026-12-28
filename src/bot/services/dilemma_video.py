"""'Dilemmes Anime (Press The Button %)' vertical MP4 generator.

Split-screen 1080×1920 layout matching the classic viral TikTok format:
- Top half (royal blue #0B7CFF): looping character GIF + white/yellow benefit prompt
- Center divider: 3D brushed-chrome & crimson buzzer button -> 3-2-1 timer -> neon green %
- Bottom half (crimson red #E51923): white/yellow downside prompt + looping character GIF
- Audio: distinct male ElevenLabs voice + synthesized 3s tick-tock SFX + metallic GLING chime
  + optional user-provided YouTube music URL (downloaded safely via yt-dlp) or local track.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import random
import re
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx
from ddgs import DDGS
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

from bot.services.ai_generator import AIGenerationError, GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.cleanup import cleanup_old_videos
from bot.services.elevenlabs_client import (
    DEFAULT_FREE_VOICE_ID,
    ElevenLabsClient,
    WordTimestamp,
    normalize_french_tts_punctuation,
)
from bot.services.narrated_video import _probe_audio_duration
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH, _load_font
from bot.services.subtitle_builder import _format_ass_cs, _to_ass_cs, escape_ass_filter_path
from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH, VideoBuildError, resolve_ffmpeg_bin

logger = logging.getLogger(__name__)

# Distinct voice ID separate from Actu 30s (`ELEVEN_LABS_VOICE_ID`)
DEFAULT_DILEMMA_VOICE_ID: Final[str] = DEFAULT_FREE_VOICE_ID  # Liam (verified 200 OK, male)
DILEMMA_MUSIC_CACHE_DIR: Final[Path] = Path("data/videos/dilemma_music")
_DILEMMA_HOOK_STATE_PATH: Final[Path] = Path("data/dilemma_hooks.json")
_DILEMMA_HISTORY_PATH: Final[Path] = Path("data/dilemma_history.json")
_ANIME_UNIVERSE_POOL: Final[tuple[str, ...]] = (
    "One Piece",
    "Naruto",
    "Dragon Ball",
    "Jujutsu Kaisen",
    "Demon Slayer",
    "Attack on Titan",
    "Bleach",
    "Hunter x Hunter",
    "Death Note",
    "Solo Leveling",
    "Chainsaw Man",
    "My Hero Academia",
    "One Punch Man",
    "Blue Lock",
    "JoJo's Bizarre Adventure",
    "Fullmetal Alchemist",
    "Fairy Tail",
    "Black Clover",
    "Tokyo Ghoul",
    "Mob Psycho 100",
    "Vinland Saga",
    "Berserk",
    "Dandadan",
    "Kaiju No. 8",
    "Frieren",
    "Spy x Family",
    "Haikyuu",
    "Dr. Stone",
    "Baki",
    "Seven Deadly Sins",
    "Tokyo Revengers",
    "Fire Force",
    "Gintama",
    "Sword Art Online",
    "Re:Zero",
    "Code Geass",
    "Yu-Gi-Oh!",
    "Mashle",
    "Soul Eater",
    "Assassination Classroom",
    "Akame ga Kill",
    "Parasyte",
    "Fate/Stay Night",
    "Overlord",
    "That Time I Got Reincarnated as a Slime",
    "The Eminence in Shadow",
    "Hell's Paradise",
    "Sakamoto Days",
    "Kagurabachi",
    "Bungo Stray Dogs",
    "Classroom of the Elite",
    "Noragami",
    "Kuroko no Basket",
    "Hajime no Ippo",
    "Hellsing",
    "Cowboy Bebop",
    "Gurren Lagann",
    "Evangelion",
    "Steins;Gate",
    "Black Butler",
    "Magi",
    "Inazuma Eleven",
)

# Ultra-popular `(character, anime)` pool for rotating mid-video viral engagement hooks
_HOOK_CHARACTER_POOL: Final[tuple[tuple[str, str], ...]] = (
    ("Naruto Uzumaki", "Naruto"),
    ("Itachi Uchiha", "Naruto"),
    ("Kakashi Hatake", "Naruto"),
    ("Madara Uchiha", "Naruto"),
    ("Monkey D. Luffy", "One Piece"),
    ("Roronoa Zoro", "One Piece"),
    ("Sanji", "One Piece"),
    ("Goku", "Dragon Ball"),
    ("Vegeta", "Dragon Ball"),
    ("Ichigo Kurosaki", "Bleach"),
    ("Sosuke Aizen", "Bleach"),
    ("Kenpachi Zaraki", "Bleach"),
    ("Tanjiro Kamado", "Demon Slayer"),
    ("Rengoku Kyojuro", "Demon Slayer"),
    ("Zenitsu Agatsuma", "Demon Slayer"),
    ("Levi Ackerman", "Attack on Titan"),
    ("Eren Yeager", "Attack on Titan"),
    ("Satoru Gojo", "Jujutsu Kaisen"),
    ("Ryomen Sukuna", "Jujutsu Kaisen"),
    ("Killua Zoldyck", "Hunter x Hunter"),
    ("Hisoka Morow", "Hunter x Hunter"),
    ("Saitama", "One Punch Man"),
    ("Tatsumaki", "One Punch Man"),
    ("Sung Jin-Woo", "Solo Leveling"),
    ("Denji", "Chainsaw Man"),
    ("Shoto Todoroki", "My Hero Academia"),
    ("Katsuki Bakugo", "My Hero Academia"),
    ("Edward Elric", "Fullmetal Alchemist"),
    ("Roy Mustang", "Fullmetal Alchemist"),
    ("Asta", "Black Clover"),
    ("Yami Sukehiro", "Black Clover"),
    ("Natsu Dragneel", "Fairy Tail"),
    ("Light Yagami", "Death Note"),
    ("Lelouch vi Britannia", "Code Geass"),
    ("Escanor", "Seven Deadly Sins"),
    ("Jotaro Kujo", "JoJo's Bizarre Adventure"),
    ("Ken Kaneki", "Tokyo Ghoul"),
    ("Frieren", "Frieren"),
    ("Yoichi Isagi", "Blue Lock"),
    ("Seishiro Nagi", "Blue Lock"),
    ("Rimuru Tempest", "That Time I Got Reincarnated as a Slime"),
    ("Osamu Dazai", "Bungo Stray Dogs"),
    ("Cid Kagenou", "The Eminence in Shadow"),
    ("Gabimaru", "Hell's Paradise"),
    ("Mash Burnedead", "Mashle"),
    ("Shigeo Kageyama", "Mob Psycho 100"),
    ("Manjiro Sano", "Tokyo Revengers"),
    ("Guts", "Berserk"),
    ("Yugi Muto", "Yu-Gi-Oh!"),
    ("Shinra Kusakabe", "Fire Force"),
    ("Yato", "Noragami"),
)

_TOP_BLUE: Final[tuple[int, int, int]] = (11, 124, 255)
_BOT_RED: Final[tuple[int, int, int]] = (229, 25, 35)
_YELLOW: Final[tuple[int, int, int]] = (255, 224, 27)
_NEON_GREEN: Final[tuple[int, int, int]] = (25, 255, 68)
_TEXT_RIGHT_SAFE: Final[int] = 960
_TEXT_LEFT_SAFE: Final[int] = 120
_BTN_CX: Final[int] = 540
_BTN_CY: Final[int] = 960
_BTN_RADIUS: Final[int] = 102
_TOP_BOX: Final[tuple[int, int, int, int]] = (48, 126, 1032, 676)   # 984×550
_BOT_BOX: Final[tuple[int, int, int, int]] = (48, 1236, 1032, 1786) # 984×550
_COUNTDOWN_S: Final[float] = 3.0
_REVEAL_S: Final[float] = 1.85
_MAX_GIF_BYTES: Final[int] = 22 * 1024 * 1024
_TELEGRAM_SAFE_VIDEO_BYTES: Final[int] = 46 * 1024 * 1024

_YT_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"^https://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?[^\s]*v=([A-Za-z0-9_-]{11})|shorts/([A-Za-z0-9_-]{11}))|youtu\.be/([A-Za-z0-9_-]{11}))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class AnimeDilemma:
    """One balanced 'Press The Button' anime dilemma with explicit named characters."""

    benefit_text: str
    benefit_highlight: str
    benefit_gif_query: str
    downside_text: str
    downside_highlight: str
    downside_gif_query: str
    percentage: int
    difficulty: str  # facile | equilibre | impossible | oui_non | partage | abonne | enregistre
    benefit_character: str = ""
    downside_character: str = ""


# Rotating mid-video viral engagement hooks — strictly alternates every 2 videos:
# even index = `abonne` (positive urgency), odd index = `enregistre` (like/save) or `partage` (share).
_ENGAGEMENT_HOOK_DILEMMAS: Final[tuple[AnimeDilemma, ...]] = (
    # 0 — ABONNÉ (Goku)
    AnimeDilemma(
        benefit_text="Tu as la puissance de Goku si tu t'abonnes",
        benefit_highlight="Goku",
        benefit_gif_query="Goku Super Saiyan aura Dragon Ball gif",
        downside_text="Mais plus tu tardes, moins tu es puissant",
        downside_highlight="tardes",
        downside_gif_query="Goku Ultra Instinct Dragon Ball anime gif",
        percentage=92,
        difficulty="abonne",
        benefit_character="Goku",
        downside_character="Goku",
    ),
    # 1 — LIKE + ENREGISTRER + PARTAGER (Ichigo)
    AnimeDilemma(
        benefit_text="Tu maîtrises le Bankai d'Ichigo",
        benefit_highlight="Ichigo",
        benefit_gif_query="Ichigo Kurosaki Bankai Bleach anime gif",
        downside_text="Mais tu dois liker, enregistrer et partager",
        downside_highlight="enregistrer",
        downside_gif_query="Ichigo Getsuga Tensho Bleach anime gif",
        percentage=87,
        difficulty="enregistre",
        benefit_character="Ichigo",
        downside_character="Ichigo",
    ),
    # 2 — ABONNÉ (Luffy)
    AnimeDilemma(
        benefit_text="Tu as le Gear 5 de Luffy si tu t'abonnes",
        benefit_highlight="Luffy",
        benefit_gif_query="Luffy Gear 5 One Piece anime gif",
        downside_text="Mais plus tu attends, moins ta prime monte",
        downside_highlight="attends",
        downside_gif_query="Luffy laughing Gear 5 One Piece gif",
        percentage=89,
        difficulty="abonne",
        benefit_character="Luffy",
        downside_character="Luffy",
    ),
    # 3 — PARTAGER (Naruto — ramens)
    AnimeDilemma(
        benefit_text="Tu obtiens le chakra infini de Naruto",
        benefit_highlight="Naruto",
        benefit_gif_query="Naruto Rasengan Sage Mode anime gif",
        downside_text="Mais la 1re personne quand tu cliques sur Partager te paie des ramens",
        downside_highlight="Partager",
        downside_gif_query="Naruto eating ramen happy anime gif",
        percentage=94,
        difficulty="partage",
        benefit_character="Naruto",
        downside_character="Naruto",
    ),
    # 4 — ABONNÉ (Tanjiro)
    AnimeDilemma(
        benefit_text="Tu as le sabre de Tanjiro si tu t'abonnes",
        benefit_highlight="Tanjiro",
        benefit_gif_query="Tanjiro Hinokami Kagura Demon Slayer gif",
        downside_text="Mais seuls les premiers ont le rang de Pilier",
        downside_highlight="Pilier",
        downside_gif_query="Tanjiro smiling Demon Slayer anime gif",
        percentage=86,
        difficulty="abonne",
        benefit_character="Tanjiro",
        downside_character="Tanjiro",
    ),
    # 5 — LIKE + ENREGISTRER (Saitama)
    AnimeDilemma(
        benefit_text="Tu obtiens la force de Saitama",
        benefit_highlight="Saitama",
        benefit_gif_query="Saitama One Punch Man serious punch gif",
        downside_text="Mais tu dois liker et enregistrer cette vidéo pour la garder",
        downside_highlight="enregistrer",
        downside_gif_query="Saitama OK funny One Punch Man gif",
        percentage=93,
        difficulty="enregistre",
        benefit_character="Saitama",
        downside_character="Saitama",
    ),
    # 6 — ABONNÉ (Zoro)
    AnimeDilemma(
        benefit_text="Tu as les sabres de Zoro si tu t'abonnes",
        benefit_highlight="Zoro",
        benefit_gif_query="Roronoa Zoro One Piece swords anime gif",
        downside_text="Mais plus tu tardes, moins ton Haki est fort",
        downside_highlight="Haki",
        downside_gif_query="Zoro King of Hell One Piece anime gif",
        percentage=88,
        difficulty="abonne",
        benefit_character="Zoro",
        downside_character="Zoro",
    ),
    # 7 — PARTAGER (Gojo — mariage)
    AnimeDilemma(
        benefit_text="Tu as l'Infini de Gojo",
        benefit_highlight="Gojo",
        benefit_gif_query="Satoru Gojo Hollow Purple Jujutsu Kaisen gif",
        downside_text="Mais tu épouses la 1re personne quand tu cliques sur Partager",
        downside_highlight="Partager",
        downside_gif_query="Satoru Gojo shocked Jujutsu Kaisen anime gif",
        percentage=74,
        difficulty="partage",
        benefit_character="Satoru Gojo",
        downside_character="Satoru Gojo",
    ),
    # 8 — ABONNÉ (Killua)
    AnimeDilemma(
        benefit_text="Tu as la vitesse de Killua si tu t'abonnes",
        benefit_highlight="Killua",
        benefit_gif_query="Killua Godspeed Hunter x Hunter anime gif",
        downside_text="Mais plus tu tardes, moins tu es rapide",
        downside_highlight="tardes",
        downside_gif_query="Killua lightning Hunter x Hunter anime gif",
        percentage=88,
        difficulty="abonne",
        benefit_character="Killua",
        downside_character="Killua",
    ),
    # 9 — ENREGISTRER + PARTAGER (Sukuna)
    AnimeDilemma(
        benefit_text="Tu deviens aussi fort que Sukuna",
        benefit_highlight="Sukuna",
        benefit_gif_query="Sukuna Malevolent Shrine Jujutsu Kaisen gif",
        downside_text="Mais tu dois enregistrer et partager cette vidéo",
        downside_highlight="partager",
        downside_gif_query="Sukuna laughing Jujutsu Kaisen anime gif",
        percentage=83,
        difficulty="enregistre",
        benefit_character="Sukuna",
        downside_character="Sukuna",
    ),
    # 10 — ABONNÉ (Itachi)
    AnimeDilemma(
        benefit_text="Tu as le Sharingan d'Itachi si tu t'abonnes",
        benefit_highlight="Itachi",
        benefit_gif_query="Itachi Uchiha Sharingan Naruto anime gif",
        downside_text="Mais plus tu tardes, moins il est puissant",
        downside_highlight="tardes",
        downside_gif_query="Itachi Uchiha crows Naruto anime gif",
        percentage=91,
        difficulty="abonne",
        benefit_character="Itachi",
        downside_character="Itachi",
    ),
    # 11 — PARTAGER (Levi — ménage)
    AnimeDilemma(
        benefit_text="Tu as le niveau de combat de Levi",
        benefit_highlight="Levi",
        benefit_gif_query="Levi Ackerman Attack on Titan action gif",
        downside_text="Mais tu fais le ménage de la 1re personne quand tu cliques sur Partager",
        downside_highlight="Partager",
        downside_gif_query="Levi Ackerman cleaning Attack on Titan gif",
        percentage=61,
        difficulty="partage",
        benefit_character="Levi Ackerman",
        downside_character="Levi Ackerman",
    ),
    # 12 — ABONNÉ (Sung Jin-Woo)
    AnimeDilemma(
        benefit_text="Tu as l'armée d'ombres de Jinwoo si tu t'abonnes",
        benefit_highlight="Jinwoo",
        benefit_gif_query="Sung Jinwoo shadow monarch Solo Leveling gif",
        downside_text="Mais plus tu tardes, moins ton rang de chasseur monte",
        downside_highlight="chasseur",
        downside_gif_query="Sung Jinwoo Solo Leveling aura anime gif",
        percentage=92,
        difficulty="abonne",
        benefit_character="Sung Jin-Woo",
        downside_character="Sung Jin-Woo",
    ),
    # 13 — PARTAGER (Denji — restau)
    AnimeDilemma(
        benefit_text="Tu as les pouvoirs de Denji",
        benefit_highlight="Denji",
        benefit_gif_query="Denji Chainsaw Man transformation anime gif",
        downside_text="Mais la 1re personne quand tu cliques sur Partager t'invite au restau",
        downside_highlight="Partager",
        downside_gif_query="Denji eating Chainsaw Man anime gif",
        percentage=90,
        difficulty="partage",
        benefit_character="Denji",
        downside_character="Denji",
    ),
    # 14 — ABONNÉ (Eren Yeager)
    AnimeDilemma(
        benefit_text="Tu as le Titan Assaillant d'Eren si tu t'abonnes",
        benefit_highlight="Eren",
        benefit_gif_query="Eren Yeager Titan Attack on Titan gif",
        downside_text="Mais plus tu attends, moins ton contrôle est total",
        downside_highlight="contrôle",
        downside_gif_query="Eren Yeager Season 4 Attack on Titan gif",
        percentage=84,
        difficulty="abonne",
        benefit_character="Eren Yeager",
        downside_character="Eren Yeager",
    ),
    # 15 — LIKE + ENREGISTRER (Vegeta)
    AnimeDilemma(
        benefit_text="Tu obtiens la puissance de Vegeta",
        benefit_highlight="Vegeta",
        benefit_gif_query="Vegeta Super Saiyan Blue Dragon Ball gif",
        downside_text="Mais tu dois liker et enregistrer pour prouver ta fierté",
        downside_highlight="enregistrer",
        downside_gif_query="Vegeta smirk Dragon Ball anime gif",
        percentage=91,
        difficulty="enregistre",
        benefit_character="Vegeta",
        downside_character="Vegeta",
    ),
    # 16 — ABONNÉ (Asta)
    AnimeDilemma(
        benefit_text="Tu as l'anti-magie d'Asta si tu t'abonnes",
        benefit_highlight="Asta",
        benefit_gif_query="Asta Black Clover Demon Slayer sword gif",
        downside_text="Mais plus tu tardes, moins tes ailes noires tiennent",
        downside_highlight="tardes",
        downside_gif_query="Asta shouting excited Black Clover gif",
        percentage=85,
        difficulty="abonne",
        benefit_character="Asta",
        downside_character="Asta",
    ),
    # 17 — PARTAGER (Natsu — guilde)
    AnimeDilemma(
        benefit_text="Tu as les flammes de Natsu",
        benefit_highlight="Natsu",
        benefit_gif_query="Natsu Dragneel fire dragon Fairy Tail gif",
        downside_text="Mais la 1re personne quand tu cliques sur Partager rejoint ta guilde",
        downside_highlight="Partager",
        downside_gif_query="Natsu grinning thumbs up Fairy Tail gif",
        percentage=93,
        difficulty="partage",
        benefit_character="Natsu Dragneel",
        downside_character="Natsu Dragneel",
    ),
    # 18 — ABONNÉ (Shoto Todoroki)
    AnimeDilemma(
        benefit_text="Tu as la glace et le feu de Shoto si tu t'abonnes",
        benefit_highlight="Shoto",
        benefit_gif_query="Shoto Todoroki ice fire My Hero Academia gif",
        downside_text="Mais seuls les premiers maîtrisent les deux côtés",
        downside_highlight="premiers",
        downside_gif_query="Shoto Todoroki My Hero Academia anime gif",
        percentage=87,
        difficulty="abonne",
        benefit_character="Shoto Todoroki",
        downside_character="Shoto Todoroki",
    ),
    # 19 — LIKE + ENREGISTRER (Edward Elric)
    AnimeDilemma(
        benefit_text="Tu obtiens l'alchimie d'Edward Elric",
        benefit_highlight="Edward",
        benefit_gif_query="Edward Elric alchemy Fullmetal Alchemist gif",
        downside_text="Mais tu dois liker et enregistrer pour éviter la loi d'échange",
        downside_highlight="enregistrer",
        downside_gif_query="Edward Elric Fullmetal Alchemist anime gif",
        percentage=89,
        difficulty="enregistre",
        benefit_character="Edward Elric",
        downside_character="Edward Elric",
    ),
    # 20 — ABONNÉ (Escanor)
    AnimeDilemma(
        benefit_text="Tu as la force d'Escanor si tu t'abonnes",
        benefit_highlight="Escanor",
        benefit_gif_query="Escanor Seven Deadly Sins sunlight anime gif",
        downside_text="Mais plus tu tardes, moins le soleil est haut",
        downside_highlight="soleil",
        downside_gif_query="Escanor smiling proud Seven Deadly Sins gif",
        percentage=90,
        difficulty="abonne",
        benefit_character="Escanor",
        downside_character="Escanor",
    ),
    # 21 — PARTAGER (Jotaro — duo)
    AnimeDilemma(
        benefit_text="Tu as Star Platinum de Jotaro",
        benefit_highlight="Jotaro",
        benefit_gif_query="Jotaro Kujo Star Platinum JoJo anime gif",
        downside_text="Mais la 1re personne quand tu cliques sur Partager t'accompagne en duel",
        downside_highlight="Partager",
        downside_gif_query="Jotaro Kujo JoJo menacing anime gif",
        percentage=88,
        difficulty="partage",
        benefit_character="Jotaro Kujo",
        downside_character="Jotaro Kujo",
    ),
    # 22 — ABONNÉ (Frieren)
    AnimeDilemma(
        benefit_text="Tu as le mana immense de Frieren si tu t'abonnes",
        benefit_highlight="Frieren",
        benefit_gif_query="Frieren magic spell anime gif",
        downside_text="Mais plus tu tardes, moins tu maîtrises ses sorts anciens",
        downside_highlight="sorts",
        downside_gif_query="Frieren smug happy anime gif",
        percentage=86,
        difficulty="abonne",
        benefit_character="Frieren",
        downside_character="Frieren",
    ),
    # 23 — LIKE + ENREGISTRER (Yoichi Isagi)
    AnimeDilemma(
        benefit_text="Tu obtiens la vision de jeu d'Isagi",
        benefit_highlight="Isagi",
        benefit_gif_query="Isagi Yoichi Blue Lock meta vision gif",
        downside_text="Mais tu dois liker et enregistrer pour rester dans le projet",
        downside_highlight="enregistrer",
        downside_gif_query="Isagi Yoichi Blue Lock goal anime gif",
        percentage=84,
        difficulty="enregistre",
        benefit_character="Yoichi Isagi",
        downside_character="Yoichi Isagi",
    ),
)


def _load_hook_state(path: Path | None = None) -> tuple[int, list[str], list[str], list[str]]:
    """Load `(last_idx, recent_chars, recent_animes, recent_texts)` for mid-video hooks."""
    p = path or _DILEMMA_HOOK_STATE_PATH
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                last_idx = raw.get("last_idx", -1)
                idx = last_idx if isinstance(last_idx, int) else -1
                chars = [str(c) for c in raw.get("recent_hook_characters", []) if str(c).strip()][-18:]
                animes = [str(a) for a in raw.get("recent_hook_animes", []) if str(a).strip()][-12:]
                texts = [str(t) for t in raw.get("recent_hook_texts", []) if str(t).strip()][-24:]
                return idx, chars, animes, texts
    except (OSError, ValueError):
        pass
    return -1, [], [], []


def _save_hook_state(
    path: Path,
    *,
    last_idx: int,
    recent_chars: list[str],
    recent_animes: list[str],
    recent_texts: list[str],
) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "last_idx": last_idx,
                    "recent_hook_characters": recent_chars[-18:],
                    "recent_hook_animes": recent_animes[-12:],
                    "recent_hook_texts": recent_texts[-24:],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("Could not persist dilemma hook state at %s", path)


def record_engagement_hook(hook: AnimeDilemma, *, state_path: Path | None = None) -> None:
    """Persist the chosen hook's character, anime franchise, and premise so it never repeats soon."""
    p = state_path or _DILEMMA_HOOK_STATE_PATH
    last_idx, chars, animes, texts = _load_hook_state(p)
    for c in (hook.benefit_character, hook.downside_character):
        c_clean = _clean_character_name(c)
        if c_clean:
            chars = [x for x in chars if x.lower() != c_clean.lower()]
            chars.append(c_clean)
    for franchise in _infer_animes_from_dilemma(hook):
        animes = [a for a in animes if a.lower() != franchise.lower()]
        animes.append(franchise)
    line = f"{hook.benefit_text} / {hook.downside_text}".strip()
    if line:
        texts = [t for t in texts if t != line]
        texts.append(line)
    _save_hook_state(p, last_idx=last_idx, recent_chars=chars, recent_animes=animes, recent_texts=texts)


def pick_engagement_hook(
    *,
    state_path: Path | None = None,
    avoid_characters: Sequence[str] = (),
    avoid_animes: Sequence[str] = (),
) -> AnimeDilemma:
    """Return the next rotating Share/Subscribe/Like-Save hook, skipping recently used characters."""
    path = state_path or _DILEMMA_HOOK_STATE_PATH
    last_idx, recent_chars, recent_animes, recent_texts = _load_hook_state(path)
    n = len(_ENGAGEMENT_HOOK_DILEMMAS)
    next_idx = (last_idx + 1) % n
    want_even = next_idx % 2 == 0
    banned_chars = {c.lower() for c in recent_chars[-14:]} | {c.lower() for c in avoid_characters if c.strip()}
    banned_animes = {a.lower() for a in recent_animes[-8:]} | {a.lower() for a in avoid_animes if a.strip()}

    chosen_idx = next_idx
    if banned_chars or banned_animes:
        # Prefer a hook of the same alternation parity (`abonne` vs `enregistre`/`partage`) with fresh char & anime
        for offset in range(0, n, 2):
            cand_idx = (next_idx + offset) % n
            if (cand_idx % 2 == 0) != want_even:
                continue
            cand = _ENGAGEMENT_HOOK_DILEMMAS[cand_idx]
            c_char = _clean_character_name(cand.benefit_character).lower()
            c_animes = {a.lower() for a in _infer_animes_from_dilemma(cand)}
            if c_char not in banned_chars and not (c_animes & banned_animes):
                chosen_idx = cand_idx
                break
        else:
            for offset in range(0, n, 2):
                cand_idx = (next_idx + offset) % n
                cand = _ENGAGEMENT_HOOK_DILEMMAS[cand_idx]
                if _clean_character_name(cand.benefit_character).lower() not in banned_chars:
                    chosen_idx = cand_idx
                    break

    _save_hook_state(
        path,
        last_idx=chosen_idx,
        recent_chars=recent_chars,
        recent_animes=recent_animes,
        recent_texts=recent_texts,
    )
    return _ENGAGEMENT_HOOK_DILEMMAS[chosen_idx]


@dataclass(frozen=True, slots=True)
class DilemmaVideoResult:
    """Generated dilemma MP4 plus metadata."""

    mp4_path: Path
    dilemmas: tuple[AnimeDilemma, ...]
    duration_s: float
    music_label: str
    voice_id_used: str


_FALLBACK_DILEMMAS: Final[tuple[AnimeDilemma, ...]] = (
    AnimeDilemma(
        benefit_text="Tu obtiens le Gear 5 de Luffy",
        benefit_highlight="Luffy",
        benefit_gif_query="Luffy Gear 5 One Piece anime gif",
        downside_text="Mais Sanji refuse de te cuisiner à vie",
        downside_highlight="Sanji",
        downside_gif_query="Sanji One Piece anime gif",
        percentage=86,
        difficulty="facile",
        benefit_character="Luffy",
        downside_character="Sanji",
    ),
    AnimeDilemma(
        benefit_text="Tu maîtrises l'Infini de Gojo",
        benefit_highlight="Gojo",
        benefit_gif_query="Satoru Gojo Jujutsu Kaisen anime gif",
        downside_text="Mais tu dois affronter Sukuna chaque année",
        downside_highlight="Sukuna",
        downside_gif_query="Sukuna Jujutsu Kaisen anime gif",
        percentage=49,
        difficulty="equilibre",
        benefit_character="Gojo",
        downside_character="Sukuna",
    ),
    AnimeDilemma(
        benefit_text="Tu deviens aussi rapide que Killua",
        benefit_highlight="Killua",
        benefit_gif_query="Killua Godspeed Hunter x Hunter anime gif",
        downside_text="Mais Hisoka te suit partout chaque jour",
        downside_highlight="Hisoka",
        downside_gif_query="Hisoka Hunter x Hunter anime gif",
        percentage=36,
        difficulty="oui_non",
        benefit_character="Killua",
        downside_character="Hisoka",
    ),
    AnimeDilemma(
        benefit_text="Tu obtiens le Death Note de Light",
        benefit_highlight="Light",
        benefit_gif_query="Light Yagami Death Note anime gif",
        downside_text="Mais L te traque dès la première minute",
        downside_highlight="L",
        downside_gif_query="L Lawliet Death Note anime gif",
        percentage=11,
        difficulty="impossible",
        benefit_character="Light Yagami",
        downside_character="L Lawliet",
    ),
    AnimeDilemma(
        benefit_text="Tu manies le sabre solaire de Tanjiro",
        benefit_highlight="Tanjiro",
        benefit_gif_query="Tanjiro Hinokami Kagura Demon Slayer anime gif",
        downside_text="Mais Muzan t'envoie une lune chaque mois",
        downside_highlight="Muzan",
        downside_gif_query="Muzan Kibutsuji Demon Slayer anime gif",
        percentage=62,
        difficulty="facile",
        benefit_character="Tanjiro",
        downside_character="Muzan",
    ),
    AnimeDilemma(
        benefit_text="Tu as le Sharingan d'Itachi",
        benefit_highlight="Itachi",
        benefit_gif_query="Itachi Uchiha Sharingan Naruto anime gif",
        downside_text="Mais Madara devient ton rival juré",
        downside_highlight="Madara",
        downside_gif_query="Madara Uchiha Naruto anime gif",
        percentage=54,
        difficulty="equilibre",
        benefit_character="Itachi",
        downside_character="Madara",
    ),
)


def extract_youtube_video_id(url: str) -> str | None:
    """Validate and return the 11-char YouTube video ID from a public YouTube URL."""
    m = _YT_URL_RE.match(url.strip())
    if not m:
        return None
    return m.group(1) or m.group(2) or m.group(3)


def get_dilemma_voice_id() -> str:
    """Return the dedicated ElevenLabs voice ID for dilemmas (separate from Actu 30s)."""
    custom = os.environ.get("ELEVEN_LABS_DILEMMA_VOICE_ID", "").strip()
    if custom:
        return custom
    actu_vid = os.environ.get("ELEVEN_LABS_VOICE_ID", "").strip()
    if actu_vid == DEFAULT_DILEMMA_VOICE_ID:
        return "pNInz6obpgDQGcFmaJgB"  # Adam fallback if Liam is already used for Actu 30s
    return DEFAULT_DILEMMA_VOICE_ID


_ANIME_ALIASES_MAP: Final[dict[str, tuple[str, ...]]] = {
    "One Piece": ("one piece", "luffy", "zoro", "sanji", "shanks", "trafalgar"),
    "Naruto": ("naruto", "shippuden", "itachi", "madara", "kakashi", "sasuke", "minato", "obito", "jiraiya"),
    "Dragon Ball": ("dragon ball", "dbz", "dbs", "goku", "vegeta", "broly", "gohan", "frieza", "freezer", "beerus"),
    "Jujutsu Kaisen": ("jujutsu kaisen", "jjk", "gojo", "sukuna", "itadori", "megumi", "toji", "yuji"),
    "Demon Slayer": ("demon slayer", "kimetsu", "tanjiro", "nezuko", "zenitsu", "inosuke", "rengoku", "muzan", "akaza", "tengen", "giyu"),
    "Attack on Titan": ("attack on titan", "shingeki", "aot", "snk", "eren", "levi", "mikasa", "armin", "erwin"),
    "Bleach": ("bleach", "ichigo", "aizen", "rukia", "byakuya", "ulquiorra", "kenpachi"),
    "Hunter x Hunter": ("hunter x hunter", "hxh", "killua", "hisoka", "kurapika", "meruem", "chrollo"),
    "Death Note": ("death note", "light yagami", "lawliet", "ryuk"),
    "Solo Leveling": ("solo leveling", "jinwoo", "jin-woo"),
    "Chainsaw Man": ("chainsaw man", "denji", "makima", "aki hayakawa"),
    "My Hero Academia": ("my hero academia", "mha", "boku no hero", "deku", "midoriya", "bakugo", "todoroki", "shigaraki", "all might", "dabi"),
    "One Punch Man": ("one punch man", "opm", "saitama", "genos", "garou", "tatsumaki"),
    "Blue Lock": ("blue lock", "isagi", "nagi", "rin itoshi", "bachira", "barou"),
    "JoJo's Bizarre Adventure": ("jojo", "jotaro", "dio brando", "giorno", "josuke", "joseph joestar"),
    "Fullmetal Alchemist": ("fullmetal alchemist", "fma", "fmab", "edward elric", "roy mustang", "alphonse"),
    "Fairy Tail": ("fairy tail", "natsu", "gray fullbuster", "erza", "zeref"),
    "Black Clover": ("black clover", "asta", "yami sukehiro", "yuno"),
    "Tokyo Ghoul": ("tokyo ghoul", "kaneki"),
    "Mob Psycho 100": ("mob psycho", "shigeo", "reigen"),
    "Vinland Saga": ("vinland saga", "thorfinn"),
    "Berserk": ("berserk", "guts", "griffith"),
    "Dandadan": ("dandadan", "okarun", "momo ayase"),
    "Kaiju No. 8": ("kaiju no", "kafka hibino"),
    "Frieren": ("frieren", "fern"),
    "Spy x Family": ("spy x family", "loid forger", "yor forger"),
    "Haikyuu": ("haikyuu", "hinata shoyo", "kageyama"),
    "Dr. Stone": ("dr. stone", "dr stone", "senku"),
    "Baki": ("baki", "yujiro"),
    "Seven Deadly Sins": ("seven deadly sins", "nanatsu", "escanor", "meliodas"),
    "Tokyo Revengers": ("tokyo revengers", "mikey", "manjiro sano", "draken"),
    "Fire Force": ("fire force", "shinra kusakabe", "benimaru"),
    "Gintama": ("gintama", "gintoki"),
    "Sword Art Online": ("sword art online", "sao", "kirito", "asuna"),
    "Re:Zero": ("re:zero", "re zero", "subaru natsuki"),
    "Code Geass": ("code geass", "lelouch"),
    "Yu-Gi-Oh!": ("yu-gi-oh", "yugioh", "yugi", "kaiba"),
    "Mashle": ("mashle", "mash burnedead"),
    "Soul Eater": ("soul eater",),
    "Assassination Classroom": ("assassination classroom", "koro sensei", "korosensei"),
    "Akame ga Kill": ("akame ga kill",),
    "Parasyte": ("parasyte", "kiseijuu", "migi"),
    "Fate/Stay Night": ("fate/", "fate stay", "gilgamesh"),
    "Overlord": ("overlord", "ainz"),
    "That Time I Got Reincarnated as a Slime": ("tensura", "rimuru"),
    "The Eminence in Shadow": ("eminence in shadow", "cid kagenou"),
    "Hell's Paradise": ("hell's paradise", "hells paradise", "jigokuraku", "gabimaru"),
    "Sakamoto Days": ("sakamoto days", "taro sakamoto"),
    "Kagurabachi": ("kagurabachi", "chihiro rokuhira"),
    "Bungo Stray Dogs": ("bungo stray dogs", "dazai", "chuuya"),
    "Classroom of the Elite": ("classroom of the elite", "ayanokoji"),
    "Noragami": ("noragami", "yato"),
    "Kuroko no Basket": ("kuroko", "aomine", "akashi"),
    "Hajime no Ippo": ("hajime no ippo", "ippo makunouchi", "takamura"),
    "Hellsing": ("hellsing", "alucard"),
    "Cowboy Bebop": ("cowboy bebop", "spike spiegel"),
    "Gurren Lagann": ("gurren lagann", "kamina"),
    "Evangelion": ("evangelion", "shinji ikari"),
    "Steins;Gate": ("steins;gate", "steins gate", "okabe"),
    "Black Butler": ("black butler", "kuroshitsuji", "sebastian michaelis"),
    "Magi": ("magi", "sinbad"),
    "Inazuma Eleven": ("inazuma eleven", "endou mamoru", "mark evans"),
}


def _clean_character_name(raw: str) -> str:
    """Strip parenthetical anime labels like `'Seto Kaiba (Yu-Gi-Oh)'` → `'Seto Kaiba'`."""
    cleaned = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", raw)
    return " ".join(cleaned.split()).strip()


def _infer_animes_from_dilemma(d: AnimeDilemma) -> list[str]:
    hay = f"{d.benefit_character} {d.downside_character} {d.benefit_gif_query} {d.downside_gif_query}".lower()
    found: list[str] = []
    for franchise, aliases in _ANIME_ALIASES_MAP.items():
        if any(re.search(rf"\b{re.escape(a)}\b", hay) for a in aliases):
            found.append(franchise)
    return found


def load_dilemma_history(path: Path | None = None) -> tuple[list[str], list[str]]:
    """Return `(recent_characters, recent_texts)` persisted across videos to prevent repeats."""
    p = path or _DILEMMA_HISTORY_PATH
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                chars = [str(c) for c in raw.get("recent_characters", []) if str(c).strip()]
                texts = [str(t) for t in raw.get("recent_texts", []) if str(t).strip()]
                return chars[-60:], texts[-90:]
    except (OSError, ValueError):
        pass
    return [], []


def load_recent_animes(path: Path | None = None) -> list[str]:
    """Return recently used anime franchises (last 24) so each video explores new series."""
    p = path or _DILEMMA_HISTORY_PATH
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return [str(a) for a in raw.get("recent_animes", []) if str(a).strip()][-24:]
    except (OSError, ValueError):
        pass
    return []


def record_dilemma_history(items: Sequence[AnimeDilemma], path: Path | None = None) -> None:
    """Persist freshly generated dilemma premises, characters & anime franchises."""
    p = path or _DILEMMA_HISTORY_PATH
    chars, texts = load_dilemma_history(p)
    animes = load_recent_animes(p)
    for d in items:
        if d.difficulty in {"partage", "abonne", "enregistre"}:
            continue
        for c in (d.benefit_character, d.downside_character):
            c_clean = _clean_character_name(c)
            if c_clean:
                chars = [x for x in chars if x.lower() != c_clean.lower()]
                chars.append(c_clean)
        for franchise in _infer_animes_from_dilemma(d):
            animes = [a for a in animes if a.lower() != franchise.lower()]
            animes.append(franchise)
        line = f"{d.benefit_text} / {d.downside_text}".strip()
        if line and line not in texts:
            texts.append(line)
    # Rolling windows keep content fresh across many consecutive videos while allowing later rotation
    chars = chars[-60:]
    texts = texts[-90:]
    animes = animes[-24:]
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {
                    "recent_characters": chars,
                    "recent_texts": texts,
                    "recent_animes": animes,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("Could not persist dilemma history at %s", p)


_INFINITIVE_OPENER_MAP: Final[tuple[tuple[str, str], ...]] = (
    ("obtenir", "Tu obtiens"),
    ("avoir", "Tu as"),
    ("posséder", "Tu possèdes"),
    ("posseder", "Tu possèdes"),
    ("maîtriser", "Tu maîtrises"),
    ("maitriser", "Tu maîtrises"),
    ("devenir", "Tu deviens"),
    ("gagner", "Tu gagnes"),
    ("invoquer", "Tu invoques"),
    ("pouvoir", "Tu peux"),
    ("copier", "Tu copies"),
    ("utiliser", "Tu utilises"),
    ("contrôler", "Tu contrôles"),
    ("controler", "Tu contrôles"),
    ("manier", "Tu manies"),
    ("recevoir", "Tu reçois"),
    ("débloquer", "Tu débloques"),
    ("debloquer", "Tu débloques"),
)


def normalize_benefit_opener(text: str) -> str:
    """Turn stiff infinitive openers (`Obtenir...`, `Avoir...`) into natural `Tu as...` / `Tu obtiens...`."""
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return cleaned
    # Already natural spoken French 2nd-person phrasing
    if re.match(r"^(?:tu\s+|et\s+si\s+tu\s+|si\s+tu\s+)", cleaned, flags=re.IGNORECASE):
        return cleaned
    parts = cleaned.split(maxsplit=1)
    first_low = parts[0].lower().rstrip(",:;")
    rest = parts[1] if len(parts) > 1 else ""
    for inf, conj in _INFINITIVE_OPENER_MAP:
        if first_low == inf:
            return f"{conj} {rest}".strip()
    return f"Tu as {cleaned[0].lower()}{cleaned[1:]}" if len(cleaned) > 1 else f"Tu as {cleaned}"


async def generate_engagement_hook(
    generator: GeminiCarouselGenerator | None,
    existing_dilemmas: Sequence[AnimeDilemma],
    *,
    fallback: AnimeDilemma,
    state_path: Path | None = None,
) -> AnimeDilemma:
    """Generate a fresh, context-aware Share/Subscribe/Like-Save hook rotating away from recent hooks."""
    if generator is None:
        record_engagement_hook(fallback, state_path=state_path)
        return fallback
    kind = fallback.difficulty
    _, recent_hook_chars, recent_hook_animes, recent_hook_texts = _load_hook_state(state_path)
    used_chars = sorted(
        {
            _clean_character_name(c)
            for d in existing_dilemmas
            for c in (d.benefit_character, d.downside_character)
            if c.strip()
        }
    )
    banned_chars_low = {c.lower() for c in used_chars} | {c.lower() for c in recent_hook_chars[-14:]}
    banned_animes_low = {a.lower() for a in recent_hook_animes[-8:]}
    recent_texts_low = {t.lower() for t in recent_hook_texts[-24:]}

    fresh_hook_pool = [
        (char, anime)
        for char, anime in _HOOK_CHARACTER_POOL
        if char.lower() not in banned_chars_low and anime.lower() not in banned_animes_low
    ]
    if len(fresh_hook_pool) < 6:
        fresh_hook_pool = [(c, a) for c, a in _HOOK_CHARACTER_POOL if c.lower() not in {x.lower() for x in used_chars}]
    suggestions = random.sample(fresh_hook_pool, k=min(8, len(fresh_hook_pool)))
    suggestions_str = ", ".join(f"{c} ({a})" for c, a in suggestions)
    banned_chars_str = ", ".join([*used_chars, *recent_hook_chars[-14:]]) or "aucun"
    banned_animes_str = ", ".join(recent_hook_animes[-8:]) or "aucun"
    banned_ideas_str = "\n".join(f"- {t}" for t in recent_hook_texts[-10:]) or "- aucune"

    req_words: tuple[str, ...]
    if kind == "abonne":
        rule = (
            "TYPE = ABONNÉ (urgence POSITIVE qui donne VRAIMENT envie de s'abonner maintenant).\n"
            "- `benefit_text` : « Tu as <pouvoir iconique> de <perso> si tu t'abonnes » (ou « Tu obtiens… » / « Tu pourrais avoir… »).\n"
            "- `downside_text` : urgence claire liée au pouvoir/rang PRÉCIS (ex : « Mais plus tu tardes, moins ton Haki est fort », "
            "« Mais seuls les premiers ont le rang de Pilier » — JAMAIS vague comme « le rang » tout seul, JAMAIS dire que plus il y a d'abonnés moins ça marche !).\n"
            "- `downside_highlight` : mot fort précis (ex : `tardes`, `Pilier`, `Haki`, `Bankai`)."
        )
        req_words = ("abonne", "abonnes", "t'abonnes", "abonnés")
    elif kind == "partage":
        rule = (
            "TYPE = PARTAGER (drôle, fun, donne envie d'envoyer à un ami).\n"
            "- `benefit_text` : « Tu as… » / « Tu obtiens… » / « Tu pourrais avoir… » + pouvoir iconique d'un perso célèbre.\n"
            "- `downside_text` : « Mais la 1re personne quand tu cliques sur Partager <action drôle ou sympa liée à l'anime> » "
            "(ex : te paie des ramens, devient ton duo de combat, fait la vaisselle, part en mission avec toi…). Doit contenir le mot `Partager` !\n"
            "- `downside_highlight` : `Partager`."
        )
        req_words = ("partager",)
    else:
        rule = (
            "TYPE = LIKE + ENREGISTRER (+ PARTAGER optionnel).\n"
            "- `benefit_text` : « Tu as… » / « Tu obtiens… » / « Tu pourrais avoir… » + pouvoir iconique d'un perso célèbre.\n"
            "- `downside_text` : « Mais tu dois liker et enregistrer cette vidéo pour le garder » ou « Mais tu dois liker, enregistrer et partager ».\n"
            "- `downside_highlight` : `enregistrer` ou `partager`."
        )
        req_words = ("liker", "enregistrer")

    base_prompt = (
        "Crée EXACTEMENT 1 dilemme hook viral TikTok (en français naturel, ultra accrocheur et TRÈS COURT) "
        "qui s'intègre au milieu (3e position) d'une vidéo de 5 dilemmes anime sans casser le rythme.\n"
        f"{rule}\n"
        "LONGUEUR STRICTE (direct, lisible en 1 seconde sur 1 SEULE LIGNE) : `benefit_text` <= 7 mots (max 40 car.), "
        "`downside_text` <= 10 mots (max 56 car.), sans point final ni adjectifs inutiles.\n"
        f"PERSONNAGES STRICTEMENT INTERDITS (déjà dans la vidéo ou dans les derniers hooks) : {banned_chars_str}.\n"
        f"ANIMES STRICTEMENT INTERDITS POUR CE HOOK (change de licence populaire !) : {banned_animes_str}.\n"
        f"HOOKS DÉJÀ UTILISÉS RÉCEMMENT (INTERDITS) :\n{banned_ideas_str}\n"
        f"CHOISIS OBLIGATOIREMENT UN PERSONNAGE PARMI CES SUGGESTIONS POPULAIRES : {suggestions_str}.\n"
        "`benefit_character` et `downside_character` : NOM PUR sans parenthèses (mets souvent le même perso ou un duo cohérent).\n"
        "Ne précise PAS le nom du manga/anime s'il porte le même nom que le personnage (ex : « de Naruto », jamais « de Naruto dans Naruto »).\n"
        "`benefit_gif_query` et `downside_gif_query` : requêtes anglaises différentes (ex : action épique en haut, réaction cool/drôle en bas).\n"
        "Réponds UNIQUEMENT en JSON valide (1 objet) :\n"
        '{"benefit_text": "...", "benefit_character": "...", "benefit_highlight": "...", '
        '"benefit_gif_query": "...", "downside_text": "...", "downside_character": "...", '
        '"downside_highlight": "...", "downside_gif_query": "...", "percentage": 88}'
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    for attempt in range(2):
        prompt = base_prompt if attempt == 0 else (
            f"{base_prompt}\n"
            f"ATTENTION : ta tentative précédente réutilisait un personnage ou anime interdit. "
            f"Choisis IMPÉRATIVEMENT {suggestions[0][0]} ({suggestions[0][1]}) !"
        )
        try:
            data = await generator._post_json(
                url,
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 1.0, "responseMimeType": "application/json"},
                },
                timeout=20.0,
            )
            raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
            entry = json.loads(raw)
            if not isinstance(entry, dict):
                continue
            b_char = _clean_character_name(str(entry.get("benefit_character") or ""))
            d_char = _clean_character_name(str(entry.get("downside_character") or b_char))
            b_txt = strip_redundant_anime_title(
                normalize_benefit_opener(str(entry.get("benefit_text") or "")).rstrip(". "),
                b_char,
            )
            d_txt = strip_redundant_anime_title(
                str(entry.get("downside_text") or "").strip().rstrip(". "),
                d_char,
            )
            if not b_txt or not d_txt or len(b_txt) > 46 or len(d_txt) > 72:
                continue
            if not d_txt.lower().startswith("mais"):
                d_txt = f"Mais {d_txt[0].lower()}{d_txt[1:]}" if len(d_txt) > 1 else f"Mais {d_txt}"
            joined_low = f"{b_txt} {d_txt}".lower()
            if not any(w in joined_low for w in req_words):
                continue
            if kind == "abonne" and "plus il y a d'abonnés" in joined_low:
                continue
            # Reject vague bare "le rang" without specifying which rank (e.g. "rang de Pilier")
            if re.search(r"\ble rang\s*$", d_txt.lower().strip(".!? ")):
                continue
            if not b_char or b_char.lower() in banned_chars_low:
                continue
            b_hl = str(entry.get("benefit_highlight") or b_char.split()[0]).strip()
            d_hl = str(entry.get("downside_highlight") or ("Partager" if kind == "partage" else "enregistrer")).strip()
            pct = max(60, min(96, int(entry.get("percentage", fallback.percentage))))
            b_gq = _clean_character_name(str(entry.get("benefit_gif_query") or f"{b_char} anime gif"))
            d_gq = _clean_character_name(str(entry.get("downside_gif_query") or f"{d_char} anime gif"))
            candidate = AnimeDilemma(
                benefit_text=b_txt,
                benefit_highlight=b_hl,
                benefit_gif_query=b_gq,
                downside_text=d_txt,
                downside_highlight=d_hl,
                downside_gif_query=d_gq,
                percentage=pct,
                difficulty=kind,
                benefit_character=b_char,
                downside_character=d_char,
            )
            cand_animes = {a.lower() for a in _infer_animes_from_dilemma(candidate)}
            if cand_animes & banned_animes_low:
                continue
            if f"{b_txt} / {d_txt}".lower() in recent_texts_low:
                continue
            record_engagement_hook(candidate, state_path=state_path)
            return candidate
        except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("Smart engagement hook attempt %d failed (%s): %s", attempt + 1, kind, exc)
            break
    record_engagement_hook(fallback, state_path=state_path)
    return fallback


def _build_dilemma_prompt(
    count: int,
    *,
    recent_characters: Sequence[str],
    recent_texts: Sequence[str],
    spotlight_animes: Sequence[str],
    recent_animes: Sequence[str] = (),
) -> str:
    ban_chars = ", ".join(recent_characters[-40:]) or "aucun"
    ban_animes = ", ".join(recent_animes[-24:]) or "aucun"
    ban_ideas = "\n".join(f"- {t}" for t in recent_texts[-36:]) or "- aucune"
    spotlights = ", ".join(spotlight_animes)
    return (
        f"Crée exactement {count} dilemmes anime 100% NOUVEAUX et viraux pour TikTok "
        "(format « Appuie sur le bouton rouge : avantage énorme, MAIS contrepartie »), "
        "en français naturel, drôle et ultra court.\n"
        "INTERDIT DE COPIER OU REFORMULER CES EXEMPLES :\n"
        "- One For All une fois par mois / Kaméhaméha sur Partager / Aura de Goku lampe\n"
        "- Beerus sans capacités humaines / All For One vs All Might / Bakugo sur meilleur pote\n"
        "- Deku vs Bakugo / Sasuke sans potes / Killua toucher ceux que tu aimes / Thorfinn plus se battre / Kageyama à moi\n\n"
        f"ANIMES DÉJÀ UTILISÉS RÉCEMMENT (INTERDITS — CHANGE DE LICENCES POPULAIRES !) :\n{ban_animes}\n\n"
        f"PERSONNAGES DÉJÀ UTILISÉS RÉCEMMENT (INTERDITS DANS CETTE VIDÉO) :\n{ban_chars}\n\n"
        f"IDÉES DÉJÀ UTILISÉES RÉCEMMENT (INTERDITES) :\n{ban_ideas}\n\n"
        f"PIOCHE EN PRIORITÉ DANS CES UNIVERS VARIÉS POUR CETTE VIDÉO :\n{spotlights}\n\n"
        f"ÉQUILIBRE OBLIGATOIRE sur les {count} dilemmes (classés du PLUS DUR au plus facile) :\n"
        "- #1 (tout premier) : 1 « impossible » (entre 4 et 18%) — DOIT être un VRAI SACRIFICE brutal, "
        "lourd ou déchirant directement lié au pouvoir/lore du perso (ex : ne plus jamais pouvoir toucher "
        "ceux que tu aimes à cause de l'électricité, perdre tous tes souvenirs, raccourcir ta vie…). "
        "STRICTEMENT INTERDIT de mettre un gag léger (masque, coiffure, vêtement, aliment…) en « impossible » !\n"
        "- #2 (deuxième) : 1 « equilibre » corsé (entre 35 et 55%) — vrai dilemme moral ou physique FIDÈLE à "
        "l'histoire du personnage (ex : perdre le droit de te battre même si on te frappe pour un guerrier "
        "marqué par la paix — JAMAIS un gage aléatoire hors-sujet comme ramper devant ton boss !).\n"
        "- #3 : 1 « oui_non » UN PEU ABUSÉ ET HYPER MARRANT (entre 25 et 78%) — blague TRÈS CLAIRE, concrète "
        "et immédiatement compréhensible dans la vraie vie, liée au perso (ex : crier « à moi ! » dès qu'on "
        "te lance un objet ; JAMAIS une expression vague comme « parler en langage volley-ball » ou « langage carte » !).\n"
        "- #4 : 1 « facile » (entre 76 et 93%) — pouvoir tentant + petite contrepartie fidèle à l'anime.\n"
        "Chaque `benefit_text` ET chaque `downside_text` doit être ULTRA COURT ET DIRECT :\n"
        "- `benefit_text` : 4 à 8 mots MAXIMUM (max 42 car., ex : « Tu as la foudre de Killua »).\n"
        "- `downside_text` : 5 à 10 mots MAXIMUM (max 52 car., ex : « Mais tu ne peux plus toucher tes proches »).\n"
        "- Va DROIT AU BUT : zéro adjectif inutile (« dévastatrice », « légendaire », « surpuissante », "
        "« ultra rapide », « absolue », « incroyable »), sans point final. Le texte doit se lire en 1 seconde en GROS sur 1 ligne !\n"
        "- COMMENCER `benefit_text` par une tournure parlée naturelle à la 2e personne : "
        "« Tu as… », « Tu obtiens… », « Tu pourrais avoir… », « Tu maîtrises… », « Tu deviens… » ou « Tu possèdes… » "
        "— JAMAIS à l'infinitif sec (« Avoir… », « Obtenir… », « Posséder… », « Maîtriser… ») !\n"
        "- NOMMER EXPLICITEMENT le personnage anime dans `benefit_text` et dans `benefit_character` "
        "(et dans `downside_character` pour le GIF ; si le défaut est absurde/vie réelle, mets quand même "
        "un personnage anime connu qui illustre la blague dans `downside_character`).\n"
        "- `benefit_character` et `downside_character` : NOM PUR DU PERSONNAGE SANS PARENTHÈSES NI ANIME "
        "(ex : `Killua Zoldyck`, JAMAIS `Killua (Hunter x Hunter)`).\n"
        "- NE PRÉCISE PAS le nom du manga/anime dans `benefit_text` ni `downside_text` s'il a le même nom "
        "que le personnage (ex : « de Naruto », « de Frieren », « de Baki », « de Taro Sakamoto » — "
        "JAMAIS « de Naruto dans Naruto », « de Frieren dans Frieren » ni « de Baki Hanma de Baki ») !\n"
        "- VRAI DILEMME COHÉRENT AVEC LE LORE (CRITIQUE) : la contrepartie doit être directement liée au "
        "pouvoir ou à l'histoire du personnage ET réellement peser dans la vie du spectateur (INTERDIT les "
        "gages aléatoires hors-sujet, les fausses contreparties du type « tu perds tes souvenirs de Sasuke » "
        "ou les masques/coiffures ridicules sur un dilemme « impossible »).\n"
        "- Avoir une requête GIF anglaise précise commençant par le nom complet du personnage + anime + `gif`.\n"
        f"Réponds UNIQUEMENT en JSON valide (tableau de {count} objets) avec ces clés exactes :\n"
        '[{"benefit_text": "<avantage court avec nom>", "benefit_character": "<personnage 1>", '
        '"benefit_highlight": "<mot clé>", "benefit_gif_query": "<personnage 1 anime gif>", '
        '"downside_text": "Mais <contrepartie courte>", "downside_character": "<personnage 2>", '
        '"downside_highlight": "<mot clé>", "downside_gif_query": "<personnage 2 anime gif>", '
        '"percentage": 52, "difficulty": "equilibre"}]'
    )


_KNOWN_ANIME_SUFFIX_TITLES: Final[tuple[str, ...]] = tuple(
    sorted(
        {
            *_ANIME_UNIVERSE_POOL,
            "Naruto Shippuden",
            "Boruto",
            "Boruto: Naruto Next Generations",
            "Inuyasha",
            "Dororo",
            "Akira",
            "Hellsing Ultimate",
        },
        key=len,
        reverse=True,
    )
)
_KNOWN_TITLE_ALT: Final[str] = "|".join(re.escape(t) for t in _KNOWN_ANIME_SUFFIX_TITLES)
_REDUNDANT_MANGA_RE: Final[re.Pattern[str]] = re.compile(
    rf"\s+(?:dans|de|d'|d’|du)\s+(?:l['’]anime\s+|le\s+manga\s+)?(?P<title>{_KNOWN_TITLE_ALT})(?=\s*(?:[,.;!?]|$))",
    re.IGNORECASE,
)
_REDUNDANT_ANY_DANS_RE: Final[re.Pattern[str]] = re.compile(
    r"\s+dans\s+(?:l['’]anime\s+|le\s+manga\s+)?(?P<title>[A-ZÀ-Ÿ][\w:'’.-]*(?:\s+[A-ZÀ-Ÿ][\w:'’.-]*){0,2})(?=\s*(?:[,.;!?]|$))",
)
_REDUNDANT_PAREN_RE: Final[re.Pattern[str]] = re.compile(r"\s*\((?P<title>[^()]{2,40})\)")
_NAME_TOKEN_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"the", "one", "les", "des", "une", "ton", "son", "ses", "pas", "que", "qui", "par", "sur", "est", "for", "and", "man", "all", "dans", "pour", "mais", "plus", "sans", "avec", "tout", "même", "days"}
)


def _shares_name_token(title: str, reference: str) -> bool:
    """True when `title` shares a distinctive name token (or prefix like Mash/Mashle) with `reference`."""
    ref_tokens = {
        tok
        for tok in re.findall(r"[a-zà-ÿ0-9]{3,}", reference.lower())
        if tok not in _NAME_TOKEN_STOPWORDS
    }
    title_tokens = [
        tok
        for tok in re.findall(r"[a-zà-ÿ0-9]{3,}", title.lower())
        if tok not in _NAME_TOKEN_STOPWORDS
    ]
    if not ref_tokens or not title_tokens:
        return False
    for tt in title_tokens:
        for rt in ref_tokens:
            if tt == rt:
                return True
            if (
                len(rt) >= 4
                and len(tt) >= 4
                and (tt.startswith(rt) or rt.startswith(tt))
                and abs(len(tt) - len(rt)) <= 3
            ):
                return True
    return False


def strip_redundant_anime_title(text: str, character: str = "") -> str:
    """Remove trailing `dans <manga>` / `de <manga>` / `(<manga>)` when the title repeats the character's name."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return cleaned

    def _drop_if_redundant(match: re.Match[str]) -> str:
        prefix = cleaned[: match.start()]
        title = match.group("title").strip()
        if _shares_name_token(title, prefix):
            return ""
        if character and _shares_name_token(character, prefix) and _shares_name_token(title, character):
            return ""
        return match.group(0)

    cleaned = _REDUNDANT_PAREN_RE.sub(_drop_if_redundant, cleaned)
    cleaned = _REDUNDANT_MANGA_RE.sub(_drop_if_redundant, cleaned)
    cleaned = _REDUNDANT_ANY_DANS_RE.sub(_drop_if_redundant, cleaned)
    return " ".join(cleaned.split()).strip()


_DIFFICULTY_ORDER_RANK: Final[dict[str, int]] = {
    "impossible": 0,
    "equilibre": 1,
    "oui_non": 2,
    "facile": 3,
}


def order_dilemmas_hardest_first(items: Sequence[AnimeDilemma]) -> list[AnimeDilemma]:
    """Place the hardest dilemmas first (slot 1: `impossible` / lowest %, slot 2: next hardest)."""
    return sorted(items, key=lambda d: (d.percentage, _DIFFICULTY_ORDER_RANK.get(d.difficulty, 2)))


_MAX_BENEFIT_CHARS: Final[int] = 48
_MAX_DOWNSIDE_CHARS: Final[int] = 60


def _dilemma_batch_too_long(items: Sequence[AnimeDilemma]) -> bool:
    return any(len(d.benefit_text) > _MAX_BENEFIT_CHARS or len(d.downside_text) > _MAX_DOWNSIDE_CHARS for d in items)


def _dilemma_batch_total_chars(items: Sequence[AnimeDilemma]) -> int:
    return sum(len(d.benefit_text) + len(d.downside_text) for d in items)


async def generate_dilemmas(
    generator: GeminiCarouselGenerator | None,
    *,
    count: int = 4,
    include_engagement_hook: bool = True,
) -> list[AnimeDilemma]:
    """Generate `count` fresh non-repeating dilemmas (hardest first) + 1 mid-video viral hook (default: 4 + 1 = 5, hook at #3)."""
    async def _with_hook(items: list[AnimeDilemma]) -> list[AnimeDilemma]:
        ordered = order_dilemmas_hardest_first(items)
        if not include_engagement_hook or not ordered:
            return ordered
        item_chars = [c for d in ordered for c in (d.benefit_character, d.downside_character) if c.strip()]
        item_animes = [a for d in ordered for a in _infer_animes_from_dilemma(d)]
        fallback_hook = pick_engagement_hook(avoid_characters=item_chars, avoid_animes=item_animes)
        hook = await generate_engagement_hook(generator, ordered, fallback=fallback_hook)
        mid = len(ordered) // 2
        return [*ordered[:mid], hook, *ordered[mid:]]

    if generator is None:
        return await _with_hook(list(_FALLBACK_DILEMMAS[:count]))

    recent_chars, recent_texts = load_dilemma_history()
    recent_animes = load_recent_animes()
    banned_low = {a.lower() for a in recent_animes}
    fresh_pool = [u for u in _ANIME_UNIVERSE_POOL if u.lower() not in banned_low]
    pick_source = fresh_pool if len(fresh_pool) >= 10 else list(_ANIME_UNIVERSE_POOL)
    spotlights = random.sample(pick_source, k=min(10, len(pick_source)))
    prompt = _build_dilemma_prompt(
        count,
        recent_characters=recent_chars,
        recent_texts=recent_texts,
        spotlight_animes=spotlights,
        recent_animes=recent_animes,
    )

    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    best_batch: list[AnimeDilemma] = []
    for attempt in range(2):
        req_prompt = prompt if attempt == 0 else (
            f"{prompt}\n\n"
            "URGENT : ta tentative précédente était TROP LONGUE. Raccourcis chaque phrase au strict minimum "
            "(benefit_text <= 42 car., downside_text <= 52 car., zéro mot inutile, direct et percutant) !"
        )
        try:
            data = await generator._post_json(
                url,
                {
                    "contents": [{"parts": [{"text": req_prompt}]}],
                    "generationConfig": {"temperature": 1.0, "responseMimeType": "application/json"},
                },
                timeout=25.0,
            )
            raw = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError("Expected JSON list")
            out: list[AnimeDilemma] = []
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                b_txt = normalize_benefit_opener(str(entry.get("benefit_text") or "")).rstrip(". ")
                d_txt = str(entry.get("downside_text") or "").strip().rstrip(". ")
                if not b_txt or not d_txt:
                    continue
                if not d_txt.lower().startswith("mais"):
                    d_txt = f"Mais {d_txt[0].lower()}{d_txt[1:]}" if len(d_txt) > 1 else f"Mais {d_txt}"
                pct_raw = entry.get("percentage", 50)
                pct = max(1, min(99, int(pct_raw)))
                b_hl = str(entry.get("benefit_highlight") or "").strip()
                d_hl = str(entry.get("downside_highlight") or "").strip()
                b_char = _clean_character_name(str(entry.get("benefit_character") or b_hl))
                d_char = _clean_character_name(str(entry.get("downside_character") or d_hl))
                b_txt = strip_redundant_anime_title(b_txt, b_char)
                d_txt = strip_redundant_anime_title(d_txt, d_char)
                if not b_hl:
                    b_hl = b_char
                if not d_hl:
                    d_hl = d_char
                b_gq = _clean_character_name(str(entry.get("benefit_gif_query") or f"{b_char} anime gif"))
                d_gq = _clean_character_name(str(entry.get("downside_gif_query") or f"{d_char} anime gif"))
                diff = str(entry.get("difficulty") or "equilibre").strip().lower()
                if diff not in {"facile", "equilibre", "impossible", "oui_non"}:
                    diff = "equilibre"
                out.append(
                    AnimeDilemma(
                        benefit_text=b_txt,
                        benefit_highlight=b_hl,
                        benefit_gif_query=b_gq,
                        downside_text=d_txt,
                        downside_highlight=d_hl,
                        downside_gif_query=d_gq,
                        percentage=pct,
                        difficulty=diff,
                        benefit_character=b_char,
                        downside_character=d_char,
                    )
                )
            if len(out) >= min(4, count):
                chosen = out[:count]
                if not best_batch or _dilemma_batch_total_chars(chosen) < _dilemma_batch_total_chars(best_batch):
                    best_batch = chosen
                if not _dilemma_batch_too_long(chosen):
                    break
        except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("Dilemma generation attempt %d fallback: %s", attempt + 1, exc)
            break
    if best_batch:
        record_dilemma_history(best_batch)
        return await _with_hook(best_batch)
    return await _with_hook(list(_FALLBACK_DILEMMAS[:count]))


def synthesize_sfx_wavs(out_dir: Path) -> tuple[Path, Path]:
    """Generate copyright-free 3s countdown tick WAV and crisp metallic GLING chime WAV."""
    sr = 44_100
    tick_path = out_dir / "tick_3s.wav"
    n_tick = int(sr * _COUNTDOWN_S)
    tick_samples: list[int] = [0] * n_tick

    def _add_click(start_s: float, freq: float, amp: float, decay: float, dur_s: float = 0.085) -> None:
        i0 = int(start_s * sr)
        n = int(dur_s * sr)
        for k in range(n):
            idx = i0 + k
            if idx >= n_tick:
                break
            t = k / sr
            env = math.exp(-decay * t)
            # Short crisp woodblock/clock click with subtle harmonic ping
            sig = (math.sin(2.0 * math.pi * freq * t) + 0.35 * math.sin(2.0 * math.pi * freq * 2.1 * t)) * env * amp
            tick_samples[idx] = max(-32767, min(32767, tick_samples[idx] + int(sig * 32767)))

    # 3 strong countdown ticks (3, 2, 1) + softer halfway ticks for rhythmic tension
    _add_click(0.02, 880.0, 0.55, 42.0)
    _add_click(0.52, 660.0, 0.22, 55.0, 0.05)
    _add_click(1.02, 980.0, 0.60, 42.0)
    _add_click(1.52, 740.0, 0.24, 55.0, 0.05)
    _add_click(2.02, 1140.0, 0.68, 38.0)
    _add_click(2.52, 860.0, 0.26, 55.0, 0.05)

    with wave.open(str(tick_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for val in tick_samples:
            packed = struct.pack("<hh", val, val)
            frames.extend(packed)
        wf.writeframes(bytes(frames))

    # Crisp metallic bell "GLING!" reveal chime (1.0s)
    gling_path = out_dir / "gling.wav"
    gling_dur = 1.05
    n_gl = int(sr * gling_dur)
    with wave.open(str(gling_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames_g = bytearray()
        for k in range(n_gl):
            t = k / sr
            attack = min(1.0, t / 0.004)
            s1 = math.sin(2.0 * math.pi * 1568.0 * t) * math.exp(-4.2 * t)
            s2 = 0.55 * math.sin(2.0 * math.pi * 2349.0 * t) * math.exp(-5.4 * t)
            s3 = 0.35 * math.sin(2.0 * math.pi * 3136.0 * t) * math.exp(-7.0 * t)
            s4 = 0.18 * math.sin(2.0 * math.pi * 4699.0 * t) * math.exp(-9.5 * t)
            val = int(max(-32767, min(32767, (s1 + s2 + s3 + s4) * attack * 0.42 * 32767)))
            frames_g.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames_g))

    return tick_path, gling_path


def _download_yt_audio_sync(video_id: str, cache_dir: Path) -> Path | None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / f"{video_id}.mp3"
    if dest.is_file() and dest.stat().st_size > 16_384:
        return dest
    url = f"https://www.youtube.com/watch?v={video_id}"
    ffmpeg_bin = resolve_ffmpeg_bin()
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "15",
        "--ffmpeg-location",
        ffmpeg_bin,
        "-x",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "128K",
        "-o",
        str(cache_dir / f"{video_id}.%(ext)s"),
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("YouTube audio download failed for %s: %s", video_id, exc)
        return None
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 16_384:
        return dest
    logger.warning("YouTube audio skipped for %s: %s", video_id, (proc.stderr or "")[-180:])
    return None


async def download_youtube_audio(
    url: str,
    *,
    cache_dir: str | Path = DILEMMA_MUSIC_CACHE_DIR,
) -> Path | None:
    """Download public YouTube music audio safely via yt-dlp and cache as MP3."""
    vid = extract_youtube_video_id(url)
    if not vid:
        return None
    return await asyncio.to_thread(_download_yt_audio_sync, vid, Path(cache_dir))


def _search_gif_candidates_sync(query: str, *, max_results: int = 12) -> list[tuple[str, str]]:
    """Return `(url, title)` pairs for genuine animated GIF search results (1 transient retry)."""
    clean_q = query.strip()
    if "gif" not in clean_q.lower():
        clean_q = f"{clean_q} gif"
    for attempt in range(2):
        try:
            with DDGS() as ddgs:
                results = ddgs.images(
                    clean_q,
                    type_image="gif",
                    max_results=max_results,
                    safesearch="moderate",
                )
                return [
                    (str(r.get("image") or "").strip(), str(r.get("title") or "").strip())
                    for r in results
                    if str(r.get("image") or "").startswith("https://")
                ]
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.55)
                continue
            logger.warning("DDGS GIF search failed for %r: %s", clean_q, exc)
    return []


_NON_ANIME_TERMS: Final[tuple[str, ...]] = (
    "spiderman",
    "spider-man",
    "batman",
    "marvel",
    "dc-comics",
    "iron-man",
    "avengers",
    "fortnite",
    "minecraft",
    "roblox",
    "valorant",
    "overwatch",
    "warframe",
    "halo",
    "cyberpunk",
    "disney",
    "pixar",
    "spongebob",
    "simpsons",
    "family-guy",
    "south-park",
    "sunglass",
    "beach",
    "vacation",
    "google-chrome",
    "browser",
    "software",
)

# Common English/dictionary words or surnames that must require anime/manga context
# (never fetch bare `gifdb.com/chrome` or match bare `sung` inside `sunglasses`!).
_AMBIGUOUS_CHARACTER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "chrome", "ban", "mob", "light", "power", "law", "ace", "king", "pain", "cell",
        "zero", "spike", "robin", "brook", "ash", "gray", "grey", "rock", "lee", "happy",
        "hawk", "hawks", "stark", "fern", "blade", "scar", "greed", "lust", "envy", "pride",
        "sloth", "wrath", "gluttony", "stain", "smoke", "sugar", "ice", "fire", "leaf",
        "moon", "sun", "star", "sky", "wolf", "fox", "bear", "lion", "cat", "dog", "bird",
        "sung", "jin", "sin", "ray", "kai", "rem", "ram", "rim", "red", "black", "white",
        "gold", "silver", "all", "might", "happy", "luck",
    }
)


def _has_whole_token(hay: str, token: str) -> bool:
    return bool(re.search(rf"(?:^|[^a-z0-9]){re.escape(token)}(?:[^a-z0-9]|$)", hay))


def _has_anime_context(hay: str) -> bool:
    if _has_whole_token(hay, "anime") or _has_whole_token(hay, "manga"):
        return True
    for aliases in _ANIME_ALIASES_MAP.values():
        if any(a in hay for a in aliases):
            return True
    return False


def _character_matches_candidate(character_name: str, url: str, title: str) -> bool:
    """Strictly ensure a GIF matches the named anime/manga character (whole words, no false hits)."""
    cleaned_name = _clean_character_name(character_name)
    raw_tokens = re.findall(r"[a-z0-9]+", cleaned_name.lower())
    if not raw_tokens:
        return True
    hay = f"{url} {title}".lower()

    # Reject non-anime brands, games, western cartoons, beach/sunglasses stock GIFs, etc.
    if any(bad in hay for bad in _NON_ANIME_TERMS):
        return False

    # Special handling for Death Note's "L" / "L Lawliet"
    if raw_tokens == ["l"] or ("l" in raw_tokens and "lawliet" in raw_tokens):
        if _has_whole_token(hay, "lawliet"):
            return True
        return bool(re.search(r"death[-_\s]?note", hay) and _has_whole_token(hay, "l"))

    # Handle hyphenated Korean name "Sung Jin-Woo" <-> "jinwoo" / "sungjinwoo"
    tokens = [t for t in raw_tokens if len(t) >= 2]
    if "jin" in tokens and "woo" in tokens and "jinwoo" not in tokens:
        tokens.append("jinwoo")
    if "sung" in tokens and ("jinwoo" in tokens or ("jin" in tokens and "woo" in tokens)):
        if "sungjinwoo" not in tokens:
            tokens.append("sungjinwoo")
    if not tokens:
        return False

    # Whole-word matching ONLY (prevents `sung` matching `sunglasses`, `ban` matching `bankai`, etc.)
    matched = [tok for tok in tokens if _has_whole_token(hay, tok)]
    if not matched:
        return False

    # Single-word character name
    if len(raw_tokens) == 1:
        tok = raw_tokens[0]
        if tok in _AMBIGUOUS_CHARACTER_NAMES:
            return _has_anime_context(hay)
        return True

    # Multi-word character name: require 2+ matched tokens, OR a distinctive non-ambiguous surname/token
    if len(matched) >= 2:
        return True
    # Single matched token must NOT be an ambiguous word like `sung`, `all`, `rock`, `red`...
    if "sungjinwoo" in matched or "jinwoo" in matched:
        return True
    m_tok = matched[0]
    if m_tok in _AMBIGUOUS_CHARACTER_NAMES:
        return False
    return len(m_tok) >= 4


_FUNNY_GIF_TOKENS: Final[tuple[str, ...]] = (
    "dance",
    "dancing",
    "funny",
    "meme",
    "vibe",
    "vibing",
    "groove",
    "silly",
    "goofy",
    "chibi",
    "laugh",
    "derp",
    "troll",
)


_MIN_GIF_RATIO_16_9: Final[float] = 1.48   # excludes square (1.0), portrait, and 4:3 (1.33)
_MAX_GIF_RATIO_16_9: Final[float] = 2.15   # clean widescreen close to 984×550 (1.79:1)
_FALLBACK_MIN_RATIO: Final[float] = 1.28


def is_landscape_16_9(width: int, height: int, *, strict: bool = True) -> bool:
    """Return True when dimensions fit our 16:9-like GIF boxes without heavy cropping."""
    if width <= 0 or height <= 0:
        return False
    ratio = width / height
    low = _MIN_GIF_RATIO_16_9 if strict else _FALLBACK_MIN_RATIO
    high = _MAX_GIF_RATIO_16_9 if strict else 2.30
    return low <= ratio <= high


def choose_funny_gif_slots(
    dilemma_count: int,
    *,
    rng: random.Random | None = None,
) -> set[tuple[int, str]]:
    """Pick 1 or 2 distinct `(dilemma_idx, 'top'|'bot')` slots (NEVER index 0 / opening hook)."""
    if dilemma_count <= 1:
        return set()
    r = rng if rng is not None else random.Random()
    eligible = list(range(1, dilemma_count))
    n_funny = 1 if len(eligible) == 1 else r.choice((1, 2))
    chosen_indices = r.sample(eligible, k=n_funny)
    return {(idx, r.choice(("top", "bot"))) for idx in chosen_indices}


def _build_gif_queries(character_name: str, query: str, *, funny_mode: bool) -> list[str]:
    char = _clean_character_name(character_name)
    clean_q = _clean_character_name(query)
    queries: list[str] = []
    if funny_mode and char:
        queries.extend(
            [
                f"{char} dancing funny anime gif",
                f"{char} dance meme gif",
                f"{char} funny meme anime gif",
            ]
        )
    if clean_q:
        queries.append(clean_q)
    if char:
        queries.append(f"{char} anime gif")
        queries.append(f"{char} gif")
        parts = [p for p in char.split() if len(p) >= 3]
        if len(parts) >= 2:
            queries.append(f"{parts[-1]} anime gif")
            queries.append(f"{parts[0]} anime gif")
    return list(dict.fromkeys(queries))


def _rank_gif_candidate(
    pair: tuple[str, str],
    *,
    funny_mode: bool,
    serious_only: bool = False,
) -> tuple[int, int, int]:
    url_low = pair[0].lower()
    hay = f"{url_low} {pair[1].lower()}"
    is_funny = any(tok in hay for tok in _FUNNY_GIF_TOKENS)
    if funny_mode:
        mood_score = 1 if is_funny else 0
    elif serious_only:
        mood_score = -1 if is_funny else 0
    else:
        mood_score = 0
    if "gifdb.com/images/high/" in url_low:
        hd_score = 3  # unbranded ~889×500 true HD 16:9!
    elif (
        "aaaad/" in url_low
        or "aaaac/" in url_low
        or "alphacoders" in url_low
        or url_low.endswith("/giphy.gif")
    ):
        hd_score = 2
    elif "gifdb.com/images/branded/high/" in url_low or "icegif.com/" in url_low:
        hd_score = 1
    else:
        hd_score = 0
    not_tiny = 0 if "aaaam/" in url_low else 1
    return (mood_score, hd_score, not_tiny)


def _slugify_gif_query(text: str) -> str:
    tokens = [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in {"gif", "gifs"}]
    return "-".join(tokens)


async def _fetch_gifdb_candidates(client: httpx.AsyncClient, slug: str) -> list[tuple[str, str]]:
    if not slug:
        return []
    try:
        r = await client.get(f"https://gifdb.com/{slug}", timeout=10.0)
        if r.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    raw_urls = list(
        dict.fromkeys(re.findall(r"https://gifdb\.com/images/(?:branded/)?high/[A-Za-z0-9_-]+\.gif", r.text))
    )
    out: list[tuple[str, str]] = []
    for u in raw_urls[:24]:
        # Prefer watermark-free `/images/high/` version first (same file ID on GIFDB)
        if "/branded/high/" in u:
            clean = u.replace("/branded/high/", "/high/")
            out.append((clean, slug.replace("-", " ")))
        out.append((u, slug.replace("-", " ")))
    return out


async def _fetch_tenor_candidates(client: httpx.AsyncClient, slug: str) -> list[tuple[str, str]]:
    if not slug:
        return []
    try:
        r = await client.get(f"https://tenor.com/search/{slug}-gifs", timeout=10.0)
        if r.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    urls = list(dict.fromkeys(re.findall(r"https://media1?\.tenor\.com/[A-Za-z0-9/_-]+\.gif", r.text)))
    return [(u, slug.replace("-", " ")) for u in urls[:30]]


async def _fetch_giphy_candidates(
    client: httpx.AsyncClient,
    slug: str,
    character_label: str,
) -> list[tuple[str, str]]:
    """Extract real `(media_url, giphy_slug)` pairs from GIPHY search HTML (zero fake labels)."""
    del character_label  # intentionally never stamp unverified results with the query label!
    if not slug:
        return []
    try:
        r = await client.get(f"https://giphy.com/search/{slug}", timeout=10.0)
        if r.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    pairs = re.findall(r"giphy\.com/gifs/([a-z0-9-]+)-([A-Za-z0-9]{10,22})", r.text)
    out: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for gif_slug, gid in pairs:
        if gid in seen_ids:
            continue
        seen_ids.add(gid)
        out.append((f"https://media.giphy.com/media/{gid}/giphy.gif", gif_slug.replace("-", " ")))
        if len(out) >= 25:
            break
    return out


async def _fetch_icegif_candidates(client: httpx.AsyncClient, slug: str) -> list[tuple[str, str]]:
    if not slug:
        return []
    try:
        r = await client.get(f"https://www.icegif.com/{slug}/", timeout=10.0)
        if r.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    urls = list(
        dict.fromkeys(re.findall(r"https://www\.icegif\.com/wp-content/uploads/[A-Za-z0-9/_-]+\.gif", r.text))
    )
    return [(u, slug.replace("-", " ")) for u in urls[:16]]


async def _gather_direct_gif_candidates(
    client: httpx.AsyncClient,
    character_name: str,
    query: str,
    *,
    funny_mode: bool,
) -> list[tuple[str, str]]:
    """Query GIFDB + Tenor + GIPHY + IceGIF concurrently using strictly anime-scoped slugs."""
    char = _clean_character_name(character_name)
    raw_parts = re.findall(r"[a-z0-9]+", char.lower())
    char_slug = _slugify_gif_query(char)
    q_slug = _slugify_gif_query(query)
    is_single_ambiguous = len(raw_parts) == 1 and raw_parts[0] in _AMBIGUOUS_CHARACTER_NAMES
    # For multi-word names, normalize hyphenated `Sung Jin-Woo` -> `sung-jin-woo` / `jinwoo`,
    # and NEVER search bare `first_slug` (which caused `sung` -> beach sunglasses!).
    distinct_last = ""
    if len(raw_parts) >= 2:
        if "jin" in raw_parts and "woo" in raw_parts:
            distinct_last = "jinwoo"
        elif raw_parts[-1] not in _AMBIGUOUS_CHARACTER_NAMES and len(raw_parts[-1]) >= 4:
            distinct_last = raw_parts[-1]

    tasks: list[Any] = []
    if len(raw_parts) >= 2 and "sung" in raw_parts and "jinwoo" in raw_parts:
        tasks.append(_fetch_gifdb_candidates(client, "sung-jin-woo"))
        tasks.append(_fetch_tenor_candidates(client, "sung-jin-woo"))
    if len(raw_parts) >= 2 and "jin" in raw_parts and "woo" in raw_parts:
        tasks.append(_fetch_gifdb_candidates(client, "sung-jin-woo"))
        tasks.append(_fetch_tenor_candidates(client, "sung-jin-woo"))
    if funny_mode and char_slug and not is_single_ambiguous:
        tasks.extend(
            [
                _fetch_tenor_candidates(client, f"{char_slug}-dancing"),
                _fetch_tenor_candidates(client, f"{char_slug}-funny"),
                _fetch_giphy_candidates(client, f"{char_slug}-funny-anime", char),
            ]
        )
    if char_slug:
        if is_single_ambiguous:
            # Ambiguous word like `chrome` or `ban`: ALWAYS require `-anime` or full franchise query!
            anime_ctx_slug = q_slug if (q_slug and q_slug != char_slug) else f"{char_slug}-anime"
            tasks.extend(
                [
                    _fetch_tenor_candidates(client, anime_ctx_slug),
                    _fetch_tenor_candidates(client, f"{char_slug}-anime"),
                    _fetch_giphy_candidates(client, anime_ctx_slug, f"{char} {anime_ctx_slug}"),
                    _fetch_giphy_candidates(client, f"{char_slug}-anime", f"{char} anime"),
                ]
            )
        else:
            tasks.extend(
                [
                    _fetch_gifdb_candidates(client, char_slug),
                    _fetch_tenor_candidates(client, char_slug),
                    _fetch_giphy_candidates(client, f"{char_slug}-anime", f"{char} anime"),
                    _fetch_icegif_candidates(client, char_slug),
                ]
            )
    if q_slug and q_slug != char_slug:
        tasks.append(_fetch_tenor_candidates(client, q_slug))
        tasks.append(_fetch_gifdb_candidates(client, q_slug))
    if distinct_last and distinct_last != char_slug:
        tasks.append(_fetch_gifdb_candidates(client, distinct_last))
        tasks.append(_fetch_tenor_candidates(client, distinct_last))
        tasks.append(_fetch_giphy_candidates(client, f"{distinct_last}-anime", f"{char} anime"))

    if not tasks:
        return []
    batches = await asyncio.gather(*tasks, return_exceptions=True)
    merged: list[tuple[str, str]] = []
    seen: set[str] = set()
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for u, title in batch:
            if u not in seen:
                seen.add(u)
                merged.append((u, title))
    return merged


_BAD_GIF_HINTS: Final[tuple[str, ...]] = (
    "mashed",
    "ifunny",
    "imgflip",
    "kapwing",
    "makeagif",
    "freegifmaker",
    "mematic",
    "caption",
    "subtitle",
    "lyric",
    "twixtor",
    "amv",
    "tiktok",
    "capcut",
    "watermark",
    "quote",
    "pov-",
    "when-you",
    "me-when",
    "says-",
    "nerd",
    "-edit",
    "edit-",
)

_CHANNEL_HANDLE: Final[str] = "@actumangaanime"
_AVATAR_CACHE: list[Image.Image | None] = []


def _load_channel_avatar(size: int = 34) -> Image.Image | None:
    """Load and cache circular channel avatar from `data/profile_photo/` for the bottom flag."""
    if _AVATAR_CACHE:
        cached = _AVATAR_CACHE[0]
        return cached.copy() if cached is not None else None
    found: Image.Image | None = None
    for folder in (Path("data/profile_photo"), Path("data/photo_profile")):
        if not folder.is_dir():
            continue
        imgs = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"})
        if imgs:
            try:
                with Image.open(imgs[0]) as raw:
                    sq = raw.convert("RGBA")
                    side = min(sq.width, sq.height)
                    left = (sq.width - side) // 2
                    top = (sq.height - side) // 2
                    sq = sq.crop((left, top, left + side, top + side)).resize((size, size), Image.Resampling.LANCZOS)
                    mask = Image.new("L", (size, size), 0)
                    ImageDraw.Draw(mask).ellipse([0, 0, size - 1, size - 1], fill=175)
                    sq.putalpha(mask)
                    found = sq
                    break
            except Exception:
                continue
    _AVATAR_CACHE.append(found)
    return found.copy() if found is not None else None


def _draw_channel_flag(bg: Image.Image, fonts_dir: Path | None) -> None:
    """Draw a sleek semi-transparent `@actumangaanime` flag centered in the bottom red band."""
    overlay = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    font = _load_font(28, "sub", fonts_dir)
    bbox = od.textbbox((0, 0), _CHANNEL_HANDLE, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    avatar = _load_channel_avatar(34)
    av_w = (avatar.width + 12) if avatar is not None else 0
    pad_x = 22
    pill_w = av_w + tw + pad_x * 2
    pill_h = max(48, th + 20)
    cx, cy = SLIDE_WIDTH // 2, 1852
    box = [cx - pill_w // 2, cy - pill_h // 2, cx + pill_w // 2, cy + pill_h // 2]

    od.rounded_rectangle(box, radius=pill_h // 2, fill=(10, 12, 18, 78), outline=(255, 255, 255, 68), width=2)
    tx = box[0] + pad_x
    if avatar is not None:
        overlay.alpha_composite(avatar, (int(tx), int(cy - avatar.height // 2)))
        tx += avatar.width + 12
    od.text((tx, cy - 1), _CHANNEL_HANDLE, font=font, fill=(255, 255, 255, 178), anchor="lm")

    base_rgba = bg.convert("RGBA")
    base_rgba.alpha_composite(overlay)
    bg.paste(base_rgba.convert("RGB"))


def _gif_has_bad_url_hint(url: str, title: str) -> bool:
    hay = f"{url} {title}".lower()
    return any(bad in hay for bad in _BAD_GIF_HINTS)


def score_gif_text_watermark(im: Image.Image) -> int:
    """Fast pure-PIL score estimating embedded text, subtitles, or static `@handle` watermarks.

    Scans at near-native width (up to 640px, never tiny 320px) so small corner tags like
    `freegifmaker.me`, `@handle`, `MASHED`, or `YUGIEH` stay razor-sharp and are caught cleanly.
    Returns `0` for clean anime footage; higher values indicate likely captions or watermarks.
    """
    n_frames = max(1, getattr(im, "n_frames", 1))
    sample_idxs = sorted({0, n_frames // 2, n_frames - 1})
    scale = min(1.0, 640.0 / max(1, im.width))
    tw = max(160, int(round(im.width * scale)))
    th = max(90, int(round(im.height * scale)))
    frames: list[list[int]] = []
    for idx in sample_idxs:
        try:
            im.seek(idx)
            gray = im.convert("L").resize((tw, th), Image.Resampling.BILINEAR)
            data_fn = getattr(gray, "get_flattened_data", None)
            frames.append(list(data_fn() if callable(data_fn) else gray.getdata()))
        except Exception:
            continue
    if not frames:
        return 0

    def _px(buf: list[int], x: int, y: int) -> int:
        return buf[y * tw + x]

    # 1) Caption/subtitle stroke rows in lower third (bright white/yellow text next to dark outline)
    caption_rows = 0
    mid = frames[len(frames) // 2]
    y_cap0, y_cap1 = int(th * 0.72), th - 2
    x_cap0, x_cap1 = int(tw * 0.06), int(tw * 0.94)
    for y in range(y_cap0, y_cap1, 2):
        flips = 0
        for x in range(x_cap0, x_cap1 - 1):
            a = _px(mid, x, y)
            b = _px(mid, x + 1, y)
            if abs(a - b) >= 65 and (a >= 180 or b >= 180) and (a <= 105 or b <= 105):
                flips += 1
        if flips >= 12:
            caption_rows += 1

    # 2) Static watermark/handle edges across ALL 4 corners + bottom-center band
    static_score = 0
    if len(frames) >= 2:
        f0, f1 = frames[0], frames[-1]
        global_diff = sum(abs(f0[i] - f1[i]) for i in range(0, tw * th, 53))
        if global_diff > 600:
            regions = (
                (int(tw * 0.65), tw - 2, 2, int(th * 0.16)),          # top-right (MASHED / TV logo)
                (2, int(tw * 0.35), 2, int(th * 0.16)),               # top-left
                (2, int(tw * 0.36), int(th * 0.84), th - 2),          # bottom-left (YUGIEH / logo)
                (int(tw * 0.60), tw - 2, int(th * 0.84), th - 2),     # bottom-right (freegifmaker.me)
                (int(tw * 0.28), int(tw * 0.72), int(th * 0.86), th - 2),  # bottom-center (@handle)
            )
            for x0, x1, y0, y1 in regions:
                hits = 0
                for y in range(y0, y1, 2):
                    for x in range(x0, x1 - 1):
                        a0 = _px(f0, x, y)
                        b0 = _px(f0, x + 1, y)
                        # Crisp letter strokes (bright white/light text with dark edge/background)
                        if abs(a0 - b0) >= 50 and (a0 >= 165 or b0 >= 165) and (a0 <= 125 or b0 <= 125):
                            if abs(a0 - _px(f1, x, y)) <= 10 and abs(b0 - _px(f1, x + 1, y)) <= 10:
                                hits += 1
                if hits >= 12:
                    static_score += 2
                elif hits >= 7:
                    static_score += 1

    score = 0
    if caption_rows >= 3:
        score += 3
    elif caption_rows >= 1:
        score += 1
    score += static_score
    return score


def _gif_beauty_score(im: Image.Image) -> float:
    """Estimate visual beauty/quality of an animated GIF (HD size, smoothness, color richness)."""
    n_frames = max(1, getattr(im, "n_frames", 1))
    # Prefer crisp HD resolutions and smooth multi-frame loops
    res_score = min(3.0, (im.width * im.height) / (480.0 * 270.0))
    smooth_score = 1.5 if 12 <= n_frames <= 80 else (0.9 if n_frames >= 6 else 0.0)
    try:
        im.seek(min(n_frames // 2, n_frames - 1))
        rgb = im.convert("RGB").resize((160, 90), Image.Resampling.BILINEAR)
        stat = ImageStat.Stat(rgb)
        mean_luma = sum(stat.mean) / 3.0
        contrast = sum(stat.stddev) / 3.0
        # Reward vivid, well-lit anime art; penalize pitch-black or blown-out washed frames
        if mean_luma < 28 or mean_luma > 235:
            luma_score = -1.5
        elif 55 <= mean_luma <= 195:
            luma_score = 1.0
        else:
            luma_score = 0.2
        color_score = min(2.0, contrast / 32.0)
    except Exception:
        luma_score, color_score = 0.0, 0.0
    return res_score + smooth_score + luma_score + color_score


async def _pick_best_gif_with_gemini(
    generator: GeminiCarouselGenerator | None,
    candidates: Sequence[tuple[int, float, float, bytes, str]],
    character_name: str,
    *,
    funny_mode: bool,
    serious_only: bool,
) -> int:
    """Ask Gemini Vision to pick the cleanest, prettiest, most coherent GIF from up to 4 candidates.

    Returns 0-based index into `candidates` (defaults to 0 on error or if Gemini is absent).
    """
    if generator is None or len(candidates) <= 1:
        return 0
    picks = candidates[:4]
    tw, th = 420, 236
    cols = 2
    rows = (len(picks) + 1) // 2
    sheet = Image.new("RGB", (tw * cols, th * rows), (12, 14, 20))
    for idx, (_, _, _, raw_bytes, _) in enumerate(picks):
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                nf = max(1, getattr(im, "n_frames", 1))
                im.seek(min(nf // 2, nf - 1))
                fr = im.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        except Exception:
            fr = Image.new("RGB", (tw, th), (24, 24, 28))
        draw = ImageDraw.Draw(fr)
        draw.rectangle([6, 6, 48, 44], fill=(0, 0, 0))
        num_font = _load_font(28, "impact", Path("assets/fonts"))
        draw.text((27, 25), str(idx + 1), font=num_font, fill=(255, 224, 27), anchor="mm")
        sheet.paste(fr, ((idx % cols) * tw, (idx // cols) * th))

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=82)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    if funny_mode:
        mood_hint = "Privilégie le GIF le plus DRÔLE / mème / expressif tout en restant 100% cohérent avec le personnage."
    elif serious_only:
        mood_hint = "Ouverture de vidéo : privilégie le plan le plus ÉPIQUE, classe et sérieux (pas de mème ridicule)."
    else:
        mood_hint = "Privilégie le plan anime/manga le plus BEAU, dynamique, net et bien cadré."

    prompt = (
        f"Voici {len(picks)} extraits numérotés (1 à {len(picks)}) pour le personnage anime/manga « {character_name} ».\n"
        f"{mood_hint}\n"
        "Critères STRICTS (éliminatoires) :\n"
        "1. Doit représenter VRAIMENT ce personnage anime/manga (pas un autre perso, pas de jeu 3D, pas de photo réelle).\n"
        "2. ZÉRO pseudo (`@xxx`), ZÉRO filigrane (`GIFDB.com`, `imgflip`, `freegifmaker`, `MASHED`, `YUGIEH`), ZÉRO texte/sous-titre.\n"
        "3. Image belle, nette, lumineuse et bien cadrée.\n"
        f"Réponds UNIQUEMENT par un seul chiffre entre 1 et {len(picks)}."
    )
    url = f"{GEMINI_API_BASE}/{generator._text_model}:generateContent"
    try:
        data = await generator._post_json(
            url,
            {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt},
                            {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8},
            },
            timeout=22.0,
        )
        ans = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        m = re.search(r"[1-4]", ans)
        if m:
            chosen = int(m.group(0)) - 1
            if 0 <= chosen < len(picks):
                return chosen
    except (AIGenerationError, httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.debug("Gemini Vision GIF judge fallback used for %s: %s", character_name, exc)
    return 0


def _canonical_gif_id(url: str) -> str:
    """Normalize CDN variants (GIFDB branded vs clean, Tenor size codes, GIPHY hosts) to one ID."""
    u = url.split("?", 1)[0].strip().lower()
    m_db = re.search(r"gifdb\.com/images/(?:branded/)?high/([a-z0-9_-]+)\.gif", u)
    if m_db:
        return f"gifdb:{m_db.group(1)}"
    m_tn = re.search(r"tenor\.com/(?:m/)?([a-z0-9_-]+?)aaa[a-z]{2}/", u)
    if m_tn:
        return f"tenor:{m_tn.group(1)}"
    m_gp = re.search(r"giphy\.com/media/(?:v1\.[^/]+/)?([a-z0-9]+)/", u)
    if m_gp:
        return f"giphy:{m_gp.group(1)}"
    return u


def _gif_dhash(im: Image.Image) -> int:
    """Compute a 64-bit perceptual difference hash on the mid frame (catches re-encoded dupes)."""
    nf = max(1, getattr(im, "n_frames", 1))
    im.seek(min(nf // 2, nf - 1))
    gray = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    data_fn = getattr(gray, "get_flattened_data", None)
    px = list(data_fn() if callable(data_fn) else gray.getdata())
    bits = 0
    for y in range(8):
        row = y * 9
        for x in range(8):
            bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
    return bits


def _is_dhash_duplicate(dhash: int, existing: Sequence[int] | None, *, max_hamming: int = 8) -> bool:
    if not existing:
        return False
    return any((dhash ^ prev).bit_count() <= max_hamming for prev in existing)


async def fetch_character_gif(
    character_name: str,
    query: str,
    out_dir: Path,
    stem: str,
    *,
    exclude_sha256: set[str] | None = None,
    exclude_canonical_ids: set[str] | None = None,
    exclude_dhashes: list[int] | None = None,
    funny_mode: bool = False,
    serious_only: bool = False,
    generator: GeminiCarouselGenerator | None = None,
) -> Path:
    """Pick a STRICTLY UNIQUE, prettiest, cleanest 16:9 HD anime/manga GIF (never reuses a clip)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        )
    }
    clean_char = _clean_character_name(character_name)
    # Pool entries: (txt_score, -beauty_score, ratio_dist, raw_bytes, digest, canon_id, dhash)
    strict_pool: list[tuple[int, float, float, bytes, str, str, int]] = []
    best_relaxed: tuple[int, float, float, bytes, str, str, int] | None = None
    seen_urls: set[str] = set()
    target_pool_size = 5 if generator is not None else 4
    max_checked_hd = 16

    def _consider_bytes(raw_bytes: bytes, canon_id: str) -> None:
        nonlocal best_relaxed
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if exclude_sha256 is not None and digest in exclude_sha256:
            return
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if im.format != "GIF" or getattr(im, "n_frames", 1) < 2:
                return
            if not is_landscape_16_9(im.width, im.height, strict=False):
                return
            dhash = _gif_dhash(im)
            if _is_dhash_duplicate(dhash, exclude_dhashes):
                return
            # Also avoid adding two identical clips into the same candidate pool!
            if any((dhash ^ c[6]).bit_count() <= 8 for c in strict_pool):
                return
            is_strict_16_9 = is_landscape_16_9(im.width, im.height, strict=True)
            ratio_dist = abs((im.width / im.height) - (16.0 / 9.0))
            txt_score = score_gif_text_watermark(im)
            beauty = _gif_beauty_score(im)
            if is_strict_16_9 and im.width >= 380 and im.height >= 200:
                strict_pool.append((txt_score, -beauty, ratio_dist, raw_bytes, digest, canon_id, dhash))
                return
            if im.width >= 260:
                cand_r = (txt_score, -beauty, ratio_dist, raw_bytes, digest, canon_id, dhash)
                if best_relaxed is None or cand_r[:3] < best_relaxed[:3]:
                    best_relaxed = cand_r

    async with httpx.AsyncClient(follow_redirects=True, headers=headers) as client:
        # Phase 1: concurrent lookup across GIFDB (unbranded HD), Tenor, GIPHY & IceGIF
        direct_candidates = await _gather_direct_gif_candidates(
            client, clean_char, query, funny_mode=funny_mode
        )
        direct_candidates.sort(
            key=lambda pair: (
                0 if _gif_has_bad_url_hint(pair[0], pair[1]) else 1,
                *_rank_gif_candidate(pair, funny_mode=funny_mode, serious_only=serious_only),
            ),
            reverse=True,
        )
        for u, title in direct_candidates:
            if u in seen_urls or not _character_matches_candidate(clean_char, u, title):
                continue
            canon_id = _canonical_gif_id(u)
            if exclude_canonical_ids is not None and canon_id in exclude_canonical_ids:
                continue
            seen_urls.add(u)
            if _gif_has_bad_url_hint(u, title) and strict_pool:
                continue
            try:
                r = await client.get(u, timeout=14.0)
                if r.status_code != 200 or not (8_000 < len(r.content) <= _MAX_GIF_BYTES):
                    continue
                _consider_bytes(r.content, canon_id)
                clean_count = sum(1 for c in strict_pool if c[0] == 0)
                if clean_count >= target_pool_size or len(strict_pool) >= max_checked_hd:
                    break
            except Exception:
                continue

        # Phase 2: widen via DDGS while STILL strictly rejecting duplicates!
        if not strict_pool and best_relaxed is None:
            extra_queries = _build_gif_queries(clean_char, query, funny_mode=funny_mode)
            if clean_char:
                extra_queries.extend([f"{clean_char} reaction anime gif", f"{clean_char} fight anime gif"])
            for q in dict.fromkeys(extra_queries):
                ddgs_batch = await asyncio.to_thread(_search_gif_candidates_sync, q, max_results=14)
                ddgs_batch.sort(
                    key=lambda pair: (
                        0 if _gif_has_bad_url_hint(pair[0], pair[1]) else 1,
                        *_rank_gif_candidate(pair, funny_mode=funny_mode, serious_only=serious_only),
                    ),
                    reverse=True,
                )
                for u, title in ddgs_batch:
                    if u in seen_urls or not _character_matches_candidate(clean_char, u, title):
                        continue
                    canon_id = _canonical_gif_id(u)
                    if exclude_canonical_ids is not None and canon_id in exclude_canonical_ids:
                        continue
                    seen_urls.add(u)
                    try:
                        r = await client.get(u, timeout=12.0)
                        if r.status_code != 200 or not (8_000 < len(r.content) <= _MAX_GIF_BYTES):
                            continue
                        _consider_bytes(r.content, canon_id)
                        if len(strict_pool) >= 4:
                            break
                    except Exception:
                        continue
                if strict_pool:
                    break

    def _record_and_save(item: tuple[int, float, float, bytes, str, str, int]) -> Path:
        if exclude_sha256 is not None:
            exclude_sha256.add(item[4])
        if exclude_canonical_ids is not None:
            exclude_canonical_ids.add(item[5])
        if exclude_dhashes is not None:
            exclude_dhashes.append(item[6])
        dest = out_dir / f"{stem}.gif"
        dest.write_bytes(item[3])
        return dest

    if strict_pool:
        strict_pool.sort(key=lambda c: (c[0], c[1], c[2]))
        pick_idx = await _pick_best_gif_with_gemini(
            generator,
            [(c[0], c[1], c[2], c[3], c[4]) for c in strict_pool],
            clean_char or query,
            funny_mode=funny_mode,
            serious_only=serious_only,
        )
        return _record_and_save(strict_pool[pick_idx])
    if best_relaxed is not None:
        return _record_and_save(best_relaxed)

    raise VideoBuildError(
        f"Aucun GIF animé unique trouvé pour le personnage « {clean_char or query} »."
    )


def _draw_highlighted_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    highlight: str,
    *,
    center_y: int,
    max_width: int,
    fonts_dir: Path | None,
) -> None:
    """Draw bold white Impact lines with thick black outline and yellow highlighted phrase."""
    hl_clean = highlight.strip().lower()
    # Build word list with highlight flags
    raw_words = text.split()
    if not raw_words:
        return
    hl_tokens = hl_clean.split() if hl_clean else []

    def _is_hl(idx: int) -> bool:
        if not hl_tokens:
            return False
        w_low = re.sub(r"[^a-z0-9à-ÿ]", "", raw_words[idx].lower())
        return any(
            re.sub(r"[^a-z0-9à-ÿ]", "", ht) == w_low or (len(w_low) >= 4 and w_low in ht)
            for ht in hl_tokens
        )

    for font_size in (54, 48, 42, 38):
        font = _load_font(font_size, "impact", fonts_dir)
        lines: list[list[tuple[str, bool]]] = []
        cur: list[tuple[str, bool]] = []
        for idx, word in enumerate(raw_words):
            cand_str = " ".join(w for w, _ in cur + [(word, False)])
            bbox = draw.textbbox((0, 0), cand_str, font=font, stroke_width=5)
            if cur and (bbox[2] - bbox[0]) > max_width:
                lines.append(cur)
                cur = [(word, _is_hl(idx))]
            else:
                cur.append((word, _is_hl(idx)))
        if cur:
            lines.append(cur)
        if len(lines) <= 2 or font_size == 38:
            break

    cx = (_TEXT_LEFT_SAFE + _TEXT_RIGHT_SAFE) // 2
    line_h = font_size + 12
    total_h = len(lines) * line_h
    y = center_y - total_h // 2
    for line in lines[:3]:
        full_line = " ".join(w for w, _ in line)
        fbox = draw.textbbox((0, 0), full_line, font=font, stroke_width=5)
        lw = int(fbox[2] - fbox[0])
        x = cx - lw // 2
        space_w = int(draw.textlength(" ", font=font))
        for w, is_hl in line:
            fill_col = (*_YELLOW, 255) if is_hl else (255, 255, 255, 255)
            draw.text(
                (x, y),
                w,
                font=font,
                fill=fill_col,
                stroke_width=5,
                stroke_fill=(0, 0, 0, 255),
            )
            x += int(draw.textlength(w, font=font)) + space_w
        y += line_h


def _draw_3d_red_button(canvas: Image.Image, cx: int, cy: int, radius: int, *, dimmed: bool = False) -> None:
    """Draw a glossy 3D red buzzer button with brushed metallic chrome bezel ring."""
    # Soft drop shadow
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse(
        [cx - radius - 14, cy - radius - 4, cx + radius + 14, cy + radius + 24],
        fill=(0, 0, 0, 155),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    canvas.alpha_composite(shadow)

    d = ImageDraw.Draw(canvas)
    # Outer metallic chrome bezel rings
    for dr, col in (
        (18, (72, 75, 82, 255)),
        (14, (226, 230, 238, 255)),
        (9, (118, 122, 130, 255)),
        (5, (242, 245, 250, 255)),
        (0, (48, 22, 24, 255)),
    ):
        rr = radius + dr
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=col)

    # Inner red dome (or darkened crimson backing when showing green %)
    dome_r = radius - 6
    base_rgb = (68, 18, 22) if dimmed else (218, 24, 30)
    hi_rgb = (118, 30, 36) if dimmed else (255, 82, 78)
    for step in range(12, 0, -1):
        frac = step / 12.0
        rr = int(dome_r * frac)
        oy = int((1.0 - frac) * -14)
        col_r = int(base_rgb[0] + (hi_rgb[0] - base_rgb[0]) * (1.0 - frac) * 0.85)
        col_g = int(base_rgb[1] + (hi_rgb[1] - base_rgb[1]) * (1.0 - frac) * 0.85)
        col_b = int(base_rgb[2] + (hi_rgb[2] - base_rgb[2]) * (1.0 - frac) * 0.85)
        d.ellipse([cx - rr, cy - rr + oy, cx + rr, cy + rr + oy], fill=(col_r, col_g, col_b, 255))

    if not dimmed:
        # Glossy top specular arc
        spec = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        sp = ImageDraw.Draw(spec)
        sp.ellipse([cx - dome_r + 22, cy - dome_r + 12, cx + dome_r - 22, cy - 8], fill=(255, 255, 255, 115))
        spec = spec.filter(ImageFilter.GaussianBlur(8))
        canvas.alpha_composite(spec)


def _save_rgba(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _wrap_ass_lines(text: str, *, max_line_chars: int = 26) -> list[list[str]]:
    """Split a short sentence cleanly into 1–2 balanced word rows for ASS karaoke rendering."""
    words = text.split()
    if not words:
        return []
    lines: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for w in words:
        if cur and cur_len + 1 + len(w) > max_line_chars:
            lines.append(cur)
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len += len(w) if cur_len == 0 else (1 + len(w))
    if cur:
        lines.append(cur)
    return lines


def _is_highlight_word(word: str, highlight: str) -> bool:
    hl_tokens = [re.sub(r"[^a-z0-9à-ÿ]", "", ht.lower()) for ht in highlight.split()]
    hl_tokens = [t for t in hl_tokens if t]
    w_clean = re.sub(r"[^a-z0-9à-ÿ]", "", word.lower())
    if not w_clean or not hl_tokens:
        return False
    return any(w_clean == ht or (len(w_clean) >= 4 and w_clean in ht) for ht in hl_tokens)


def _format_ass_block(
    lines: Sequence[Sequence[str]],
    *,
    active_word_idx: int | None,
    highlight_fallback: str,
) -> str:
    """Format 1–2 ASS lines highlighting either the currently spoken word OR the key character."""
    ass_yellow = "&H001BE0FF&"  # #FFE01B in ASS BGR
    ass_white = "&H00FFFFFF&"
    cursor = 0
    out_lines: list[str] = []
    for row in lines:
        parts: list[str] = []
        for word in row:
            esc = word.replace("\\", "\\\\").replace("{", "(").replace("}", ")")
            if active_word_idx is not None:
                if cursor == active_word_idx:
                    parts.append(f"{{\\c{ass_yellow}\\fscx107\\fscy107}}{esc}{{\\c{ass_white}\\fscx100\\fscy100}}")
                else:
                    parts.append(esc)
            else:
                if _is_highlight_word(word, highlight_fallback):
                    parts.append(f"{{\\c{ass_yellow}}}{esc}{{\\c{ass_white}}}")
                else:
                    parts.append(esc)
            cursor += 1
        out_lines.append(" ".join(parts))
    return r"\N".join(out_lines)


def _single_line_font_size(
    text: str,
    *,
    fonts_dir: Path | None,
    max_width: int = 900,
    max_fs: int = 54,
    min_fs: int = 24,
) -> int:
    """Choose the largest Impact font size fitting `text` on ONE single line with pop margin."""
    probe = ImageDraw.Draw(Image.new("RGB", (SLIDE_WIDTH, 160)))
    for fs in range(max_fs, min_fs - 1, -2):
        font = _load_font(fs, "impact", fonts_dir)
        bbox = probe.textbbox((0, 0), text, font=font, stroke_width=6)
        if (bbox[2] - bbox[0]) <= max_width:
            return fs
    return min_fs


def build_dilemma_ass(
    dilemma: AnimeDilemma,
    words: Sequence[WordTimestamp],
    *,
    speech_dur_s: float,
    total_dur_s: float,
    fonts_dir: str | Path | None = "assets/fonts",
) -> str:
    """Build strictly single-line voice-synced ASS karaoke overlays for Top & Bottom text."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {SLIDE_WIDTH}\n"
        f"PlayResY: {SLIDE_HEIGHT}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: TopText,Impact,54,&H00FFFFFF&,&H001BE0FF&,&H00000000&,&H80000000&,1,0,0,0,100,100,0,0,1,6,2,5,40,40,0,1\n"
        "Style: BotText,Impact,54,&H00FFFFFF&,&H001BE0FF&,&H00000000&,&H80000000&,1,0,0,0,100,100,0,0,1,6,2,5,40,40,0,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    fdir = Path(fonts_dir) if fonts_dir is not None else None
    top_words = dilemma.benefit_text.split()
    bot_words = dilemma.downside_text.split()
    top_lines: list[list[str]] = [top_words] if top_words else []
    bot_lines: list[list[str]] = [bot_words] if bot_words else []

    top_fs = _single_line_font_size(dilemma.benefit_text, fonts_dir=fdir)
    bot_fs = _single_line_font_size(dilemma.downside_text, fonts_dir=fdir)
    top_prefix = f"{{\\q2\\pos(540,758)\\fs{top_fs}}}"
    bot_prefix = f"{{\\q2\\pos(540,1158)\\fs{bot_fs}}}"

    n_top = sum(len(r) for r in top_lines)
    n_bot = sum(len(r) for r in bot_lines)
    # Match ElevenLabs spoken word timings onto benefit/downside words proportionally if token counts differ
    spoken_clean = [w for w in words if re.search(r"[A-Za-zÀ-ÿ0-9]", w.word)]
    total_tokens = max(1, n_top + n_bot)

    def _span_for_word(word_idx: int) -> tuple[int, int]:
        if spoken_clean:
            s_idx = min(len(spoken_clean) - 1, int(word_idx * len(spoken_clean) / total_tokens))
            next_idx = int((word_idx + 1) * len(spoken_clean) / total_tokens)
            st_cs = _to_ass_cs(spoken_clean[s_idx].start_s)
            en_s = (
                spoken_clean[min(len(spoken_clean) - 1, next_idx)].start_s
                if next_idx < len(spoken_clean) and next_idx > s_idx
                else spoken_clean[s_idx].end_s
            )
            return st_cs, max(st_cs + 8, _to_ass_cs(en_s))
        step = speech_dur_s / total_tokens
        return _to_ass_cs(word_idx * step), _to_ass_cs((word_idx + 1) * step)

    top_events: list[tuple[int, int, str]] = []
    bot_events: list[tuple[int, int, str]] = []

    top_spans = [_span_for_word(i) for i in range(n_top)]
    bot_spans = [_span_for_word(n_top + j) for j in range(n_bot)]
    end_total_cs = _to_ass_cs(total_dur_s)
    downside_start_cs = bot_spans[0][0] if bot_spans else _to_ass_cs(speech_dur_s * 0.5)
    speech_end_cs = _to_ass_cs(speech_dur_s)

    # Top layer: voice-synced word-by-word yellow pop, then static character highlight
    for i, (st, en) in enumerate(top_spans):
        top_events.append((st, en, top_prefix + _format_ass_block(top_lines, active_word_idx=i, highlight_fallback=dilemma.benefit_highlight)))
    if top_spans and top_spans[0][0] > 0:
        top_events.insert(0, (0, top_spans[0][0], top_prefix + _format_ass_block(top_lines, active_word_idx=None, highlight_fallback="")))
    top_static_start = max(downside_start_cs, top_spans[-1][1] if top_spans else 0)
    top_events.append((top_static_start, end_total_cs, top_prefix + _format_ass_block(top_lines, active_word_idx=None, highlight_fallback=dilemma.benefit_highlight)))

    # Bottom layer: clean white while top speaks -> voice-synced yellow pop -> static character highlight
    if downside_start_cs > 0:
        bot_events.append((0, downside_start_cs, bot_prefix + _format_ass_block(bot_lines, active_word_idx=None, highlight_fallback="")))
    for j, (st, en) in enumerate(bot_spans):
        bot_events.append((st, en, bot_prefix + _format_ass_block(bot_lines, active_word_idx=j, highlight_fallback=dilemma.downside_highlight)))
    bot_static_start = max(speech_end_cs, bot_spans[-1][1] if bot_spans else downside_start_cs)
    bot_events.append((bot_static_start, end_total_cs, bot_prefix + _format_ass_block(bot_lines, active_word_idx=None, highlight_fallback=dilemma.downside_highlight)))

    def _emit_non_overlapping(raw_evs: list[tuple[int, int, str]], layer: int, style: str) -> list[str]:
        raw_evs.sort(key=lambda e: e[0])
        out: list[str] = []
        last_end = 0
        for idx, (st, en, txt) in enumerate(raw_evs):
            s_cs = max(st, last_end)
            nxt = raw_evs[idx + 1][0] if idx + 1 < len(raw_evs) else end_total_cs
            e_cs = min(en, nxt) if idx + 1 < len(raw_evs) else en
            if e_cs <= s_cs:
                continue
            last_end = e_cs
            out.append(f"Dialogue: {layer},{_format_ass_cs(s_cs)},{_format_ass_cs(e_cs)},{style},,0,0,0,,{txt}")
        return out

    all_dialogues = _emit_non_overlapping(top_events, 1, "TopText") + _emit_non_overlapping(bot_events, 2, "BotText")
    return header + "\n".join(all_dialogues) + "\n"


def render_dilemma_layers(
    dilemma: AnimeDilemma,
    *,
    fonts_dir: str | Path | None = "assets/fonts",
    include_static_text: bool = True,
) -> dict[str, bytes]:
    """Render background + 5 RGBA overlays (`btn`, `c3`, `c2`, `c1`, `pct`) for one dilemma."""
    fdir = Path(fonts_dir) if fonts_dir is not None else None
    max_tw = _TEXT_RIGHT_SAFE - _TEXT_LEFT_SAFE

    # Split-screen base background (royal blue top, crimson red bottom, hairline borders)
    bg = Image.new("RGB", (SLIDE_WIDTH, SLIDE_HEIGHT), _TOP_BLUE)
    bd = ImageDraw.Draw(bg)
    bd.rectangle([0, SLIDE_HEIGHT // 2, SLIDE_WIDTH, SLIDE_HEIGHT], fill=_BOT_RED)
    bd.rectangle([0, SLIDE_HEIGHT // 2 - 4, SLIDE_WIDTH, SLIDE_HEIGHT // 2 + 4], fill=(18, 18, 22))
    # Subtle crisp white frames behind GIF slots
    for box in (_TOP_BOX, _BOT_BOX):
        bd.rounded_rectangle([box[0] - 5, box[1] - 5, box[2] + 5, box[3] + 5], radius=16, fill=(255, 255, 255))
        bd.rounded_rectangle(list(box), radius=12, fill=(14, 16, 24))
    _draw_channel_flag(bg, fdir)
    bg_buf = io.BytesIO()
    bg.save(bg_buf, format="PNG")

    def _base_text_layer() -> Image.Image:
        ov = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        if include_static_text:
            od = ImageDraw.Draw(ov)
            _draw_highlighted_lines(
                od,
                dilemma.benefit_text,
                dilemma.benefit_highlight,
                center_y=758,
                max_width=max_tw,
                fonts_dir=fdir,
            )
            _draw_highlighted_lines(
                od,
                dilemma.downside_text,
                dilemma.downside_highlight,
                center_y=1158,
                max_width=max_tw,
                fonts_dir=fdir,
            )
        return ov

    # 1) Plain red buzzer button (during narration)
    ov_btn = _base_text_layer()
    _draw_3d_red_button(ov_btn, _BTN_CX, _BTN_CY, _BTN_RADIUS, dimmed=False)

    # 2) Countdown layers (3, 2, 1)
    countdown_layers: dict[str, bytes] = {}
    num_font = _load_font(112, "impact", fdir)
    for num in ("3", "2", "1"):
        ov_c = _base_text_layer()
        _draw_3d_red_button(ov_c, _BTN_CX, _BTN_CY, _BTN_RADIUS, dimmed=False)
        cd = ImageDraw.Draw(ov_c)
        cd.text(
            (_BTN_CX, _BTN_CY - 3),
            num,
            font=num_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
            stroke_width=7,
            stroke_fill=(0, 0, 0, 255),
        )
        countdown_layers[f"c{num}"] = _save_rgba(ov_c)

    # 3) Reveal layer with HUGE neon green percentage over metallic ring
    ov_pct = _base_text_layer()
    _draw_3d_red_button(ov_pct, _BTN_CX, _BTN_CY, _BTN_RADIUS, dimmed=True)
    pd = ImageDraw.Draw(ov_pct)
    pct_str = f"{dilemma.percentage}%"
    pct_font = _load_font(96 if len(pct_str) <= 3 else 84, "impact", fdir)
    pd.text(
        (_BTN_CX, _BTN_CY - 4),
        pct_str,
        font=pct_font,
        fill=(*_NEON_GREEN, 255),
        anchor="mm",
        stroke_width=9,
        stroke_fill=(0, 0, 0, 255),
    )

    return {
        "bg": bg_buf.getvalue(),
        "btn": _save_rgba(ov_btn),
        **countdown_layers,
        "pct": _save_rgba(ov_pct),
    }


_ACTION_ICON_KEYWORDS: Final[tuple[tuple[str, frozenset[str]], ...]] = (
    ("partage", frozenset({"partage", "partager", "partages", "partagez"})),
    ("abonne", frozenset({"abonne", "abonnes", "abonnez", "abonnés", "abonné", "tabonnes", "tabonner", "sabonner"})),
    ("like", frozenset({"like", "likes", "liker", "likez", "laïk", "laïke"})),
    ("enregistre", frozenset({"enregistre", "enregistres", "enregistrer", "enregistrez"})),
)


def detect_action_icon_windows(
    dilemma: AnimeDilemma,
    words: Sequence[WordTimestamp],
    *,
    speech_dur_s: float,
) -> list[tuple[str, float, float]]:
    """Return `[(icon_name, start_s, end_s), ...]` synced to spoken Share/Subscribe/Like/Save words."""
    display_tokens = dilemma.benefit_text.split() + dilemma.downside_text.split()
    total_tokens = max(1, len(display_tokens))
    spoken_clean = [w for w in words if re.search(r"[A-Za-zÀ-ÿ0-9]", w.word)]

    triggers: list[tuple[str, float]] = []
    for idx, tok in enumerate(display_tokens):
        w_clean = re.sub(r"[^a-z0-9à-ÿ]", "", tok.lower())
        icon_hit: str | None = None
        for icon_name, kws in _ACTION_ICON_KEYWORDS:
            if w_clean in kws:
                icon_hit = icon_name
                break
        if icon_hit is None:
            continue
        if spoken_clean:
            s_idx = min(len(spoken_clean) - 1, int(idx * len(spoken_clean) / total_tokens))
            start_s = max(0.0, min(speech_dur_s - 0.15, spoken_clean[s_idx].start_s))
        else:
            start_s = max(0.0, min(speech_dur_s - 0.15, idx * (speech_dur_s / total_tokens)))
        if triggers and triggers[-1][0] == icon_hit:
            continue
        triggers.append((icon_hit, start_s))

    if not triggers:
        return []
    windows: list[tuple[str, float, float]] = []
    for i, (icon_name, st_s) in enumerate(triggers):
        en_s = triggers[i + 1][1] if i + 1 < len(triggers) else speech_dur_s
        if en_s - st_s >= 0.12:
            windows.append((icon_name, st_s, en_s))
    return windows


def _draw_chrome_badge_base(
    canvas: Image.Image,
    cx: int,
    cy: int,
    radius: int,
    *,
    base_rgb: tuple[int, int, int],
    hi_rgb: tuple[int, int, int],
) -> None:
    """Draw a glossy colored badge with the exact same brushed-chrome ring as the center buzzer."""
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse([cx - radius - 14, cy - radius - 4, cx + radius + 14, cy + radius + 24], fill=(0, 0, 0, 155))
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    canvas.alpha_composite(shadow)

    d = ImageDraw.Draw(canvas)
    for dr, col in (
        (18, (72, 75, 82, 255)),
        (14, (226, 230, 238, 255)),
        (9, (118, 122, 130, 255)),
        (5, (242, 245, 250, 255)),
        (0, (32, 34, 42, 255)),
    ):
        rr = radius + dr
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=col)

    dome_r = radius - 6
    for step in range(12, 0, -1):
        frac = step / 12.0
        rr = int(dome_r * frac)
        oy = int((1.0 - frac) * -12)
        cr = int(base_rgb[0] + (hi_rgb[0] - base_rgb[0]) * (1.0 - frac) * 0.8)
        cg = int(base_rgb[1] + (hi_rgb[1] - base_rgb[1]) * (1.0 - frac) * 0.8)
        cb = int(base_rgb[2] + (hi_rgb[2] - base_rgb[2]) * (1.0 - frac) * 0.8)
        d.ellipse([cx - rr, cy - rr + oy, cx + rr, cy + rr + oy], fill=(cr, cg, cb, 255))


def render_action_icon_layers() -> dict[str, bytes]:
    """Render 4 crisp 2×-supersampled center badge overlays: `partage`, `abonne`, `like`, `enregistre`."""
    out: dict[str, bytes] = {}
    white = (255, 255, 255, 255)
    dark = (22, 26, 36, 255)

    def _make_icon_canvas(base_rgb: tuple[int, int, int], hi_rgb: tuple[int, int, int]) -> tuple[Image.Image, Image.Image]:
        ov = Image.new("RGBA", (SLIDE_WIDTH, SLIDE_HEIGHT), (0, 0, 0, 0))
        _draw_chrome_badge_base(ov, _BTN_CX, _BTN_CY, _BTN_RADIUS, base_rgb=base_rgb, hi_rgb=hi_rgb)
        glyph = Image.new("RGBA", (240, 240), (0, 0, 0, 0))
        return ov, glyph

    def _finish(ov: Image.Image, glyph: Image.Image) -> bytes:
        small = glyph.resize((120, 120), Image.Resampling.LANCZOS)
        ov.alpha_composite(small, (_BTN_CX - 60, _BTN_CY - 60))
        return _save_rgba(ov)

    # 1) PARTAGE — white envelope + share arrow badge (royal cyan-blue dome)
    ov_p, gp = _make_icon_canvas((14, 118, 224), (72, 198, 255))
    dp = ImageDraw.Draw(gp)
    dp.rounded_rectangle([32, 68, 200, 178], radius=16, fill=white, outline=dark, width=6)
    dp.polygon([(38, 74), (116, 134), (194, 74)], fill=(215, 238, 255, 255), outline=dark)
    dp.line([(38, 74), (116, 134), (194, 74)], fill=dark, width=7, joint="curve")
    # Small green/gold circular forward-arrow share badge at top-right
    dp.ellipse([154, 34, 222, 102], fill=(25, 224, 96, 255), outline=dark, width=5)
    dp.polygon([(176, 56), (206, 68), (176, 84), (181, 72)], fill=white)
    out["partage"] = _finish(ov_p, gp)

    # 2) ABONNÉ — white notification bell + `+` badge (vibrant crimson dome)
    ov_a, ga = _make_icon_canvas((212, 22, 40), (255, 92, 92))
    da = ImageDraw.Draw(ga)
    da.pieslice([62, 52, 170, 160], start=180, end=360, fill=white, outline=dark, width=6)
    da.rectangle([62, 104, 170, 152], fill=white)
    da.line([(62, 104), (62, 152), (170, 152), (170, 104)], fill=dark, width=6)
    da.rounded_rectangle([42, 148, 190, 170], radius=10, fill=white, outline=dark, width=5)
    da.ellipse([98, 168, 134, 198], fill=white, outline=dark, width=5)
    da.ellipse([106, 36, 126, 56], fill=white, outline=dark, width=5)
    # Bright yellow `+` circle badge
    da.ellipse([148, 36, 212, 100], fill=(*_YELLOW, 255), outline=dark, width=5)
    da.rectangle([174, 50, 186, 86], fill=dark)
    da.rectangle([162, 62, 198, 74], fill=dark)
    out["abonne"] = _finish(ov_a, ga)

    # 3) LIKE — bold white heart (hot TikTok rose-pink dome)
    ov_l, gl = _make_icon_canvas((228, 28, 78), (255, 112, 148))
    dl = ImageDraw.Draw(gl)
    dl.ellipse([42, 48, 128, 134], fill=white)
    dl.ellipse([112, 48, 198, 134], fill=white)
    dl.polygon([(46, 106), (194, 106), (120, 198)], fill=white)
    out["like"] = _finish(ov_l, gl)

    # 4) ENREGISTRÉ — bold white bookmark ribbon (warm gold-amber dome)
    ov_e, ge = _make_icon_canvas((212, 146, 0), (255, 224, 62))
    de = ImageDraw.Draw(ge)
    de.polygon(
        [(62, 36), (178, 36), (178, 200), (120, 156), (62, 200)],
        fill=white,
        outline=dark,
        width=7,
    )
    out["enregistre"] = _finish(ov_e, ge)

    return out


_WIN_TRANSIENT_FFMPEG_CODES: Final[frozenset[int]] = frozenset(
    {
        3221225501,   # 0xC000001D STATUS_ILLEGAL_INSTRUCTION (unsigned)
        -1073741795,  # 0xC000001D (signed)
        3221225477,   # 0xC0000005 STATUS_ACCESS_VIOLATION (unsigned)
        -1073741819,  # 0xC0000005 (signed)
    }
)


def _run_ffmpeg(cmd: list[str], *, timeout_s: float, label: str) -> subprocess.CompletedProcess[str]:
    """Run FFmpeg with safe threading, hard timeout, and automatic retries on Windows crashes."""
    safe_base = [
        cmd[0],
        "-threads", "2",
        "-filter_threads", "1",
        "-filter_complex_threads", "1",
        *cmd[1:],
    ]
    single_thread = [
        cmd[0],
        "-threads", "1",
        "-filter_threads", "1",
        "-filter_complex_threads", "1",
        *cmd[1:],
    ]
    attempts: list[tuple[str, list[str]]] = [
        ("safe-threads", safe_base),
        ("single-thread", single_thread),
    ]
    if "libx264" in single_thread:
        enc_idx = single_thread.index("libx264")
        no_asm = [*single_thread[: enc_idx + 1], "-x264-params", "asm=0", *single_thread[enc_idx + 1 :]]
        attempts.append(("single-thread+no-asm", no_asm))

    last_proc: subprocess.CompletedProcess[str] | None = None
    for idx_a, (mode, attempt_cmd) in enumerate(attempts):
        try:
            proc = subprocess.run(
                attempt_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise VideoBuildError(f"FFmpeg timeout ({label}, {mode}, >{int(timeout_s)}s).") from exc
        last_proc = proc
        if proc.returncode == 0 or proc.returncode not in _WIN_TRANSIENT_FFMPEG_CODES:
            return proc
        logger.warning(
            "FFmpeg Windows crash (%s) on %s [%s]; retrying (%d/%d).",
            proc.returncode,
            label,
            mode,
            idx_a + 1,
            len(attempts),
        )
        time.sleep(0.35 * (idx_a + 1))

    assert last_proc is not None
    return last_proc


def _preconvert_media_to_mp4(
    ffmpeg_bin: str,
    media_path: Path,
    *,
    width: int,
    height: int,
    duration_s: float,
    output_mp4: Path,
    fps: int = 30,
) -> Path:
    """Pre-convert a looping GIF/image into a bounded MP4 (avoids FFmpeg `-ignore_loop 0` deadlocks)."""
    in_args = (
        ["-ignore_loop", "0", "-t", f"{duration_s:.3f}", "-i", str(media_path)]
        if media_path.suffix.lower() == ".gif"
        else ["-loop", "1", "-t", f"{duration_s:.3f}", "-i", str(media_path)]
    )
    cmd = [
        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
        *in_args,
        "-vf",
        f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,format=yuv420p",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-an",
        "-t", f"{duration_s:.3f}",
        str(output_mp4),
    ]
    proc = _run_ffmpeg(cmd, timeout_s=30.0, label=f"preconvert {media_path.name}")
    if proc.returncode != 0 or not output_mp4.is_file():
        raise VideoBuildError(f"GIF preconvert failed ({proc.returncode}): {proc.stderr[-240:]}")
    return output_mp4


def _render_single_dilemma_segment(
    ffmpeg_bin: str,
    *,
    bg_path: Path,
    top_media: Path,
    bot_media: Path,
    layers: dict[str, Path],
    voice_path: Path,
    tick_path: Path,
    gling_path: Path,
    speech_dur_s: float,
    output_mp4: Path,
    ass_path: Path | None = None,
    action_icon_overlays: Sequence[tuple[Path, float, float]] = (),
    fps: int = 30,
) -> float:
    """Render one complete dilemma clip (`speech` + action icons -> `3-2-1 tick` -> `GLING + %`)."""
    total_d = speech_dur_s + _COUNTDOWN_S + _REVEAL_S
    tick_ms = max(0, int(round(speech_dur_s * 1000)))
    gling_ms = max(0, int(round((speech_dur_s + _COUNTDOWN_S) * 1000)))

    tw, th = _TOP_BOX[2] - _TOP_BOX[0], _TOP_BOX[3] - _TOP_BOX[1]
    bw, bh = _BOT_BOX[2] - _BOT_BOX[0], _BOT_BOX[3] - _BOT_BOX[1]

    top_mp4 = output_mp4.with_name(f"{output_mp4.stem}_top.mp4")
    bot_mp4 = output_mp4.with_name(f"{output_mp4.stem}_bot.mp4")
    try:
        _preconvert_media_to_mp4(
            ffmpeg_bin, top_media, width=tw, height=th, duration_s=total_d, output_mp4=top_mp4, fps=fps
        )
        _preconvert_media_to_mp4(
            ffmpeg_bin, bot_media, width=bw, height=bh, duration_s=total_d, output_mp4=bot_mp4, fps=fps
        )

        cmd: list[str] = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(bg_path),           # 0: bg
            "-i", str(top_mp4),                                                  # 1: top mp4
            "-i", str(bot_mp4),                                                  # 2: bot mp4
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(layers["btn"]),      # 3: btn
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(layers["c3"]),       # 4: c3
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(layers["c2"]),       # 5: c2
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(layers["c1"]),       # 6: c1
            "-loop", "1", "-t", f"{total_d:.3f}", "-i", str(layers["pct"]),      # 7: pct
            "-i", str(voice_path),                                               # 8: voice
            "-i", str(tick_path),                                                # 9: tick 3s
            "-i", str(gling_path),                                               # 10: gling
        ]
        for icon_path, _, _ in action_icon_overlays:
            cmd.extend(["-loop", "1", "-t", f"{total_d:.3f}", "-i", str(icon_path)])

        t0 = speech_dur_s
        t1 = speech_dur_s + 1.0
        t2 = speech_dur_s + 2.0
        t3 = speech_dur_s + 3.0
        btn_end = action_icon_overlays[0][1] if action_icon_overlays else t0

        icon_chain = ""
        cur_label = "s3"
        for k, (_, st_s, en_s) in enumerate(action_icon_overlays):
            in_idx = 11 + k
            nxt_label = f"si{k}"
            icon_chain += f"[{cur_label}][{in_idx}:v]overlay=0:0:enable='gte(t,{st_s:.3f})*lt(t,{en_s:.3f})'[{nxt_label}];"
            cur_label = nxt_label

        ass_tail = f",ass='{escape_ass_filter_path(ass_path)}'" if ass_path is not None else ""
        v_filter = (
            f"[0:v]fps={fps},format=rgba[bg];"
            f"[1:v]fps={fps},format=rgba[tm];"
            f"[2:v]fps={fps},format=rgba[bm];"
            f"[bg][tm]overlay={_TOP_BOX[0]}:{_TOP_BOX[1]}:eof_action=repeat:shortest=1[s1];"
            f"[s1][bm]overlay={_BOT_BOX[0]}:{_BOT_BOX[1]}:eof_action=repeat:shortest=1[s2];"
            f"[s2][3:v]overlay=0:0:enable='lt(t,{btn_end:.3f})'[s3];"
            f"{icon_chain}"
            f"[{cur_label}][4:v]overlay=0:0:enable='gte(t,{t0:.3f})*lt(t,{t1:.3f})'[s4];"
            f"[s4][5:v]overlay=0:0:enable='gte(t,{t1:.3f})*lt(t,{t2:.3f})'[s5];"
            f"[s5][6:v]overlay=0:0:enable='gte(t,{t2:.3f})*lt(t,{t3:.3f})'[s6];"
            f"[s6][7:v]overlay=0:0:enable='gte(t,{t3:.3f})'{ass_tail},format=yuv420p[vout]"
        )
        a_filter = (
            f"[8:a]aresample=44100,aformat=channel_layouts=stereo,volume=1.05[va];"
            f"[9:a]aresample=44100,aformat=channel_layouts=stereo,adelay={tick_ms}|{tick_ms},volume=0.85[ta];"
            f"[10:a]aresample=44100,aformat=channel_layouts=stereo,adelay={gling_ms}|{gling_ms},volume=0.95[ga];"
            f"[va][ta][ga]amix=inputs=3:duration=longest:dropout_transition=0:normalize=0,"
            f"apad=whole_dur={total_d:.3f},atrim=0:{total_d:.3f}[aout]"
        )
        cmd.extend(
            [
                "-filter_complex", f"{v_filter};{a_filter}",
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-maxrate", "4200k", "-bufsize", "8400k", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k", "-t", f"{total_d:.3f}",
                str(output_mp4),
            ]
        )
        proc = _run_ffmpeg(cmd, timeout_s=90.0, label=f"segment {output_mp4.stem}")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-300:]
            raise VideoBuildError(f"Dilemma segment render failed ({proc.returncode}): {detail}")
        return total_d
    finally:
        top_mp4.unlink(missing_ok=True)
        bot_mp4.unlink(missing_ok=True)


# Single-word French phonetic respellings for ElevenLabs TTS (`eleven_multilingual_v2`).
# Applied ONLY to the spoken TTS prompt (on-screen ASS text keeps official spelling, and
# every replacement stays strictly 1 token so word-by-word karaoke sync remains exact).
_FRENCH_ANIME_TTS_PHONETICS_CI: Final[dict[str, str]] = {
    # Demon Slayer
    "muzan": "Mouzane",
    "kibutsuji": "Kiboutsoudji",
    "tanjiro": "Tandjiro",
    "nezuko": "Nézouko",
    "zenitsu": "Zénitsou",
    "inosuke": "Inossouké",
    "rengoku": "Rèngokou",
    "tengen": "Tènguène",
    "uzui": "Ouzoui",
    "giyu": "Guiyou",
    "giyuu": "Guiyou",
    "muichiro": "Mouitchiro",
    "shinobu": "Chinobou",
    "mitsuri": "Mitsouri",
    "kokushibo": "Kokouchibo",
    "yoriichi": "Yoritchi",
    "sanemi": "Sanémi",
    "obanai": "Obanaï",
    "hinokami": "Hinokami",
    "kagura": "Kagoura",
    "nichirin": "Nitchirine",
    # One Piece
    "luffy": "Louffi",
    "sanji": "Sandji",
    "mihawk": "Mihok",
    "kaido": "Kaïdo",
    "shanks": "Chankse",
    "katakuri": "Katakouri",
    "kuzan": "Kouzane",
    "akainu": "Akaïnou",
    "kizaru": "Kizarou",
    "doflamingo": "Doflaminngo",
    "jinbe": "Djimbé",
    "usopp": "Oussopp",
    "chopper": "Tchopeur",
    "brook": "Brouk",
    "franky": "Franki",
    "kuma": "Kouma",
    "imu": "Imou",
    "gomu": "Gomou",
    "ace": "Eïce",
    # Jujutsu Kaisen
    "gojo": "Godjo",
    "satoru": "Satorou",
    "sukuna": "Soukouna",
    "ryomen": "Ryomène",
    "yuji": "Youdji",
    "megumi": "Mégoumi",
    "fushiguro": "Fouchigouro",
    "kugisaki": "Kouguissaki",
    "toji": "Todji",
    "geto": "Guéto",
    "suguru": "Sougourou",
    "yuta": "Youta",
    "jogo": "Djogo",
    "choso": "Tchosso",
    # Naruto
    "naruto": "Narouto",
    "sasuke": "Sassouké",
    "uchiha": "Outchiha",
    "itachi": "Itatchi",
    "kakashi": "Kakachi",
    "jiraiya": "Djiraïya",
    "tsunade": "Tsounadé",
    "orochimaru": "Orotchimarou",
    "gaara": "Gara",
    "shikamaru": "Chikamarou",
    "sakura": "Sakoura",
    "neji": "Nédji",
    "kurama": "Kourama",
    "hashirama": "Hachirama",
    "kisame": "Kissamé",
    "deidara": "Déïdara",
    "sasori": "Sassori",
    "konan": "Konane",
    "shisui": "Chissoui",
    "boruto": "Borouto",
    "kaguya": "Kagouya",
    "sharingan": "Charingane",
    "rinnegan": "Rinégane",
    "byakugan": "Byakougane",
    "rasengan": "Rassèngane",
    "chidori": "Tchidori",
    "susanoo": "Soussanô",
    "amaterasu": "Amatérassou",
    "tsukuyomi": "Tsoukouyomi",
    "jutsu": "Djoutsou",
    "genjutsu": "Guèndjoutsou",
    "ninjutsu": "Ninedjoutsou",
    "kage": "Kagué",
    "hokage": "Hokagué",
    # Dragon Ball
    "goku": "Gokou",
    "vegeta": "Végéta",
    "gohan": "Gohane",
    "trunks": "Treunkse",
    "broly": "Broli",
    "beerus": "Birouss",
    "whis": "Ouiss",
    "piccolo": "Pikolo",
    "frieza": "Friza",
    "jiren": "Djirène",
    "zamasu": "Zamassou",
    "majin": "Madjine",
    "buu": "Bou",
    "krillin": "Kriline",
    "goten": "Gotène",
    "kamehameha": "Kaméhaméha",
    "genkidama": "Guènkidama",
    "saiyan": "Saïyane",
    "kaioken": "Kaïokène",
    # Attack on Titan
    "eren": "Érène",
    "jaeger": "Yéguer",
    "yeager": "Yéguer",
    "jäger": "Yéguer",
    "levi": "Livaï",
    "ackerman": "Akermane",
    "mikasa": "Mikassa",
    "armin": "Armine",
    "erwin": "Erwine",
    "zeke": "Zik",
    "reiner": "Raïneur",
    "bertholdt": "Bertolt",
    "hange": "Handjé",
    # Hunter x Hunter
    "killua": "Kiloua",
    "kirua": "Kiroua",
    "gon": "Gone",
    "kurapika": "Kourapika",
    "leorio": "Léorio",
    "hisoka": "Hissoka",
    "chrollo": "Krolo",
    "kuroro": "Kouroro",
    "meruem": "Mérouème",
    "netero": "Nétéro",
    "feitan": "Féïtane",
    "illumi": "Iloumi",
    # Bleach
    "ichigo": "Itchigo",
    "aizen": "Aïzène",
    "rukia": "Roukia",
    "byakuya": "Byakouya",
    "kenpachi": "Kènepatchi",
    "toshiro": "Tochiro",
    "hitsugaya": "Hitsougaya",
    "yhwach": "Youabakh",
    "ulquiorra": "Oulkiora",
    "grimmjow": "Grimdjo",
    "kisuke": "Kissouké",
    "urahara": "Ourahara",
    "bankai": "Bankaï",
    "shikai": "Chikaï",
    "shinigami": "Chinigami",
    "zanpakuto": "Zanpakouto",
    "espada": "Esspada",
    # My Hero Academia
    "deku": "Dékou",
    "izuku": "Izoukou",
    "bakugo": "Bakougo",
    "katsuki": "Katsouki",
    "shoto": "Choto",
    "shigaraki": "Chigaraki",
    "endeavor": "Èndévore",
    "hawks": "Hokse",
    "aizawa": "Aïzawa",
    "uraraka": "Ouraraka",
    # Death Note / Solo Leveling / Chainsaw Man / OPM / Others
    "lawliet": "Lôliète",
    "ryuk": "Ryouk",
    "sung": "Soung",
    "jinwoo": "Djinwou",
    "jin": "Djine",
    "woo": "Wou",
    "ryujin": "Ryoudjine",
    "ryūjin": "Ryoudjine",
    "jakka": "Djaka",
    "kaiba": "Kaïba",
    "beru": "Bérou",
    "igris": "Igrisse",
    "denji": "Dèndji",
    "pochita": "Potchita",
    "reze": "Rézé",
    "saitama": "Saïtama",
    "genos": "Guénosse",
    "tatsumaki": "Tatsoumaki",
    "fubuki": "Foubouki",
    "edward": "Édouard",
    "mustang": "Moustang",
    "jotaro": "Djotaro",
    "giorno": "Djiorno",
    "josuke": "Djosouké",
    "kaneki": "Kanéki",
    "juuzou": "Djouzou",
    "yuno": "Youno",
    "natsu": "Natsou",
    "zeref": "Zéréf",
    "frieren": "Frirène",
    "reigen": "Réïguène",
    "thorfinn": "Torfine",
    "askeladd": "Askelad",
    "guts": "Geuts",
    "griffith": "Grifiss",
    "shinji": "Chindji",
    "asuka": "Assouka",
    "spike": "Spaïke",
    "alucard": "Aloukard",
    "vergil": "Vèrdjil",
    "isagi": "Issagui",
    "bachira": "Batchira",
    "nagi": "Nagui",
    "shidou": "Chidou",
    "chigiri": "Tchiguiri",
    "kaiser": "Kaïzeur",
    "mikey": "Maïki",
    "chifuyu": "Tchifouyou",
    "shinra": "Chinra",
    "benimaru": "Bénimarou",
    "yujiro": "Youdjiro",
    "hanma": "Hanema",
    "escanor": "Esskanor",
    "meliodas": "Méliodasse",
    "senku": "Sènkou",
    "yusuke": "Youssuké",
    "hiei": "Hiéï",
    "inuyasha": "Inouyacha",
    "sesshomaru": "Sèchomarou",
    "asuna": "Assouna",
    "subaru": "Soubarou",
    "rudeus": "Roudéouss",
    "okarun": "Okaroune",
    "kuroko": "Kouroko",
    "oikawa": "Oïkawa",
    "kageyama": "Kaguéyama",
    "gintoki": "Guintoki",
    "kenshin": "Kènchine",
    "mash": "Mache",
    "mashle": "Macheule",
    "burnedead": "Beurnedèd",
    "like": "laïk",
    "likes": "laïke",
    "liker": "laïké",
    "bulma": "Boulma",
    "vegito": "Védjito",
    "gogeta": "Godjéta",
    "yamcha": "Yamtcha",
    "roshi": "Rochi",
    "kabuto": "Kabouto",
    "hidan": "Hidane",
    "polnareff": "Polnarèf",
    "dattebayo": "Datébayo",
    "draken": "Drakène",
    "takemichi": "Takémitchi",
    "baji": "Badji",
    "jiji": "Djidji",
}

# Case-sensitive entries that could collide with lowercase French words (`pain`, `light`, etc.)
_FRENCH_ANIME_TTS_PHONETICS_CS: Final[dict[str, str]] = {
    "Pain": "Peïne",
    "Light": "Laïte",
    "Law": "Lô",
    "Power": "Paoueur",
    "Cell": "Sèl",
    "Gear": "Guir",
    "Rin": "Rine",
    "Guy": "Gaï",
    "Sae": "Saé",
    "Might": "Maïte",
}

_TTS_PHONETIC_CI_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(_FRENCH_ANIME_TTS_PHONETICS_CI, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_TTS_PHONETIC_CS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(_FRENCH_ANIME_TTS_PHONETICS_CS, key=len, reverse=True)) + r")\b"
)


def apply_french_anime_tts_phonetics(text: str) -> str:
    """Respell anime character names & signature moves phonetically for French ElevenLabs TTS."""
    out = _TTS_PHONETIC_CS_RE.sub(lambda m: _FRENCH_ANIME_TTS_PHONETICS_CS[m.group(0)], text)
    return _TTS_PHONETIC_CI_RE.sub(lambda m: _FRENCH_ANIME_TTS_PHONETICS_CI[m.group(0).lower()], out)


async def build_dilemma_video(
    dilemmas: Sequence[AnimeDilemma],
    *,
    elevenlabs: ElevenLabsClient,
    music_path: Path | None = None,
    music_label: str = "sans musique",
    output_dir: str | Path = "data/videos",
    voice_id: str | None = None,
    generator: GeminiCarouselGenerator | None = None,
) -> DilemmaVideoResult:
    """Render a full multi-dilemma 1080×1920 MP4 with GIFs, distinct voice, timer/gling SFX & BGM."""
    if not dilemmas:
        raise VideoBuildError("Aucun dilemme fourni.")
    ffmpeg_bin = resolve_ffmpeg_bin()
    chosen_voice = (voice_id or get_dilemma_voice_id()).strip()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / f"dilemma_{uuid.uuid4().hex[:10]}.mp4"

    with tempfile.TemporaryDirectory(prefix="dlm_") as td:
        tmp = Path(td)
        tick_wav, gling_wav = await asyncio.to_thread(synthesize_sfx_wavs, tmp)
        raw_action_icons = await asyncio.to_thread(render_action_icon_layers)
        action_icon_paths: dict[str, Path] = {}
        for ikey, ibytes in raw_action_icons.items():
            ip = tmp / f"icon_{ikey}.png"
            ip.write_bytes(ibytes)
            action_icon_paths[ikey] = ip

        seg_paths: list[Path] = []
        used_gif_digests: set[str] = set()
        used_gif_ids: set[str] = set()
        used_gif_dhashes: list[int] = []
        funny_slots = choose_funny_gif_slots(len(dilemmas))
        logger.info("Dilemma funny/meme GIF slots selected: %s", sorted(funny_slots))
        total_dur = 0.0
        for idx, dil in enumerate(dilemmas):
            spoken = apply_french_anime_tts_phonetics(
                normalize_french_tts_punctuation(f"{dil.benefit_text}, {dil.downside_text}")
            )
            speech = await elevenlabs.synthesize_with_timestamps(spoken, voice_id=chosen_voice)
            v_path = tmp / f"v_{idx}.mp3"
            v_path.write_bytes(speech.audio_bytes)
            speech_dur = _probe_audio_duration(v_path, max(1.8, speech.duration_s + 0.25))

            b_char = dil.benefit_character or dil.benefit_highlight
            d_char = dil.downside_character or dil.downside_highlight
            top_media = await fetch_character_gif(
                b_char,
                dil.benefit_gif_query,
                tmp,
                f"top_{idx}",
                exclude_sha256=used_gif_digests,
                exclude_canonical_ids=used_gif_ids,
                exclude_dhashes=used_gif_dhashes,
                funny_mode=(idx, "top") in funny_slots,
                serious_only=(idx == 0),
                generator=generator,
            )
            bot_media = await fetch_character_gif(
                d_char,
                dil.downside_gif_query,
                tmp,
                f"bot_{idx}",
                exclude_sha256=used_gif_digests,
                exclude_canonical_ids=used_gif_ids,
                exclude_dhashes=used_gif_dhashes,
                funny_mode=(idx, "bot") in funny_slots,
                serious_only=(idx == 0),
                generator=generator,
            )

            raw_layers = await asyncio.to_thread(render_dilemma_layers, dil, include_static_text=False)
            layer_paths: dict[str, Path] = {}
            for lname, lbytes in raw_layers.items():
                lp = tmp / f"l_{idx}_{lname}.png"
                lp.write_bytes(lbytes)
                layer_paths[lname] = lp

            ass_p = tmp / f"dlm_{idx}.ass"
            ass_p.write_text(
                build_dilemma_ass(
                    dil,
                    speech.words,
                    speech_dur_s=speech_dur,
                    total_dur_s=speech_dur + _COUNTDOWN_S + _REVEAL_S,
                ),
                encoding="utf-8",
            )

            icon_wins = detect_action_icon_windows(dil, speech.words, speech_dur_s=speech_dur)
            icon_overlays = [(action_icon_paths[name], st, en) for name, st, en in icon_wins if name in action_icon_paths]

            seg_mp4 = tmp / f"seg_{idx}.mp4"
            seg_d = await asyncio.to_thread(
                _render_single_dilemma_segment,
                ffmpeg_bin,
                bg_path=layer_paths["bg"],
                top_media=top_media,
                bot_media=bot_media,
                layers=layer_paths,
                voice_path=v_path,
                tick_path=tick_wav,
                gling_path=gling_wav,
                speech_dur_s=speech_dur,
                output_mp4=seg_mp4,
                ass_path=ass_p,
                action_icon_overlays=icon_overlays,
            )
            seg_paths.append(seg_mp4)
            total_dur += seg_d

        # Concatenate all dilemma segments seamlessly & overlay optional YouTube/local BGM
        concat_list = tmp / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{p.as_posix()}'" for p in seg_paths),
            encoding="utf-8",
        )
        if music_path is not None and music_path.is_file():
            fade_st = max(0.0, total_dur - 1.5)
            cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-stream_loop", "-1", "-i", str(music_path),
                "-filter_complex",
                f"[1:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.14,"
                f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_st:.2f}:d=1.5[bgm];"
                f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                "-t", f"{total_dur:.3f}",
                str(final_path),
            ]
        else:
            cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c", "copy", "-movflags", "+faststart",
                str(final_path),
            ]
        proc = await asyncio.to_thread(_run_ffmpeg, cmd, timeout_s=120.0, label="concat")
        if proc.returncode != 0:
            raise VideoBuildError(f"Dilemma concat failed ({proc.returncode}): {proc.stderr[-300:]}")

    # Guarantee Telegram Bot API compatibility (< 50 MB upload cap)
    if final_path.is_file() and final_path.stat().st_size > _TELEGRAM_SAFE_VIDEO_BYTES:
        target_v_kbps = max(
            900,
            min(3800, int((40 * 1024 * 1024 * 8) / max(1.0, total_dur) / 1000) - 160),
        )
        shrunk_path = final_path.with_name(f"{final_path.stem}_tg.mp4")
        shrink_cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(final_path),
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{target_v_kbps}k", "-maxrate", f"{target_v_kbps}k",
            "-bufsize", f"{target_v_kbps * 2}k", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-movflags", "+faststart",
            str(shrunk_path),
        ]
        s_proc = await asyncio.to_thread(_run_ffmpeg, shrink_cmd, timeout_s=120.0, label="compress <50MB")
        if s_proc.returncode == 0 and shrunk_path.is_file():
            shrunk_path.replace(final_path)
        else:
            shrunk_path.unlink(missing_ok=True)
            raise VideoBuildError(f"Compression <50 Mo échouée ({s_proc.returncode}): {s_proc.stderr[-220:]}")

    cleanup_old_videos(out_dir)
    return DilemmaVideoResult(
        mp4_path=final_path,
        dilemmas=tuple(dilemmas),
        duration_s=total_dur,
        music_label=music_label,
        voice_id_used=chosen_voice,
    )
