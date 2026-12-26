"""Async ElevenLabs TTS client with word-level timestamps & free-tier voice fallback."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Final

import httpx

logger = logging.getLogger(__name__)

ELEVENLABS_API_BASE: Final[str] = "https://api.elevenlabs.io/v1"
DEFAULT_FREE_VOICE_ID: Final[str] = "TX3LPaxmHKxFdv7VOQHJ"  # Liam (premade multilingual, Free API OK)
DEFAULT_MODEL_ID: Final[str] = "eleven_v3"
_AUDIO_TAG_RE: Final[re.Pattern[str]] = re.compile(r"\[[a-zA-Z][a-zA-Z0-9\s_-]{0,32}\]")

_CURLY_APOS_RE: Final[re.Pattern[str]] = re.compile(r"[’‘ʼ`´]")
_SPACE_AROUND_APOS_RE: Final[re.Pattern[str]] = re.compile(r"\b([cdjlmnst]|qu|jusqu|lorsqu|puisqu)\s*'\s*", re.IGNORECASE)
# Safe French-only elision restoration (avoids touching English words inside anime titles)
_FR_ELISION_PAIRS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"\b([Cc]) (est|était|étaient)\b"), r"\1'\2"),
    (re.compile(r"\b([Dd]) (un|une|autres|abord|accord|ailleurs|après|entre|eux|ici|elle|elles|il|ils|anime|animes|animation|action|aventure|épisode|épisodes)\b"), r"\1'\2"),
    (re.compile(r"\b([Ll]) (anime|animes|animation|annonce|adaptation|action|histoire|un|une|année|été|automne|hiver|œuvre|épisode|épisodes|écran|attente|équipe|industrie|auteur|univers|arc|issue)\b"), r"\1'\2"),
    (re.compile(r"\b([Nn]) (est|était|ont|a|ai|as|avait|y|en|importe|existe)\b"), r"\1'\2"),
    (re.compile(r"\b([Jj]) (ai|avais|aurais|adore|aime|attends|espère|hésite)\b"), r"\1'\2"),
    (re.compile(r"\b([Ss]) (agit|est|il|ils|en|annonce|installe|envole|appelle|arrête|inspire)\b"), r"\1'\2"),
    (re.compile(r"\b([Qq]u) (il|ils|elle|elles|on|un|une|est|en|y|à|au|aux|avec|après|avant|aucun|aucune|encore)\b"), r"\1'\2"),
    (re.compile(r"\b([Jj]usqu) (à|au|aux|en|ici)\b"), r"\1'\2"),
    (re.compile(r"\b([Ll]orsqu|[Pp]uisqu) (il|ils|elle|elles|on|un|une)\b"), r"\1'\2"),
)
# Only expand abbreviated months preceded by a day number AND followed by a period or word boundary
# so "2 avril 2027" NEVER becomes "2 avrilil 2027", and "vingt sept." NEVER becomes "septembre"!
_MONTH_ABBR_FR: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"\b0?(\d{1,2})\s+JANV(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 janvier"),
    (re.compile(r"\b0?(\d{1,2})\s+FÉVR(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 février"),
    (re.compile(r"\b0?(\d{1,2})\s+AVR(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 avril"),
    (re.compile(r"\b0?(\d{1,2})\s+JUIL(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 juillet"),
    (re.compile(r"\b0?(\d{1,2})\s+SEPT\.(?!\w)", re.IGNORECASE), r"\1 septembre"),
    (re.compile(r"\b0?(\d{1,2})\s+OCT(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 octobre"),
    (re.compile(r"\b0?(\d{1,2})\s+NOV(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 novembre"),
    (re.compile(r"\b0?(\d{1,2})\s+DÉC(?:\.(?!\w)|\b)", re.IGNORECASE), r"\1 décembre"),
)
# Only 100% unambiguous French words missing accents (safe alongside English anime titles)
_FR_ACCENT_FIXES: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"\bdeja\b"), "déjà"),
    (re.compile(r"\bDeja\b"), "Déjà"),
    (re.compile(r"\btres\b"), "très"),
    (re.compile(r"\bTres\b"), "Très"),
    (re.compile(r"\bapres\b"), "après"),
    (re.compile(r"\bApres\b"), "Après"),
    (re.compile(r"\bmeme\b"), "même"),
    (re.compile(r"\bMeme\b"), "Même"),
    (re.compile(r"\betre\b"), "être"),
    (re.compile(r"\bEtre\b"), "Être"),
    (re.compile(r"\bepisode\b"), "épisode"),
    (re.compile(r"\bepisodes\b"), "épisodes"),
    (re.compile(r"\bEpisode\b"), "Épisode"),
    (re.compile(r"\bEpisodes\b"), "Épisodes"),
    (re.compile(r"\bca\b"), "ça"),
    (re.compile(r"\bCa\b"), "Ça"),
    (re.compile(r"\ba venir\b"), "à venir"),
    (re.compile(r"\bA venir\b"), "À venir"),
    (re.compile(r"\bcree\b"), "créé"),
    (re.compile(r"\bcreee\b"), "créée"),
    (re.compile(r"\bevenement\b"), "événement"),
    (re.compile(r"\bevenements\b"), "événements"),
)


def strip_audio_tags(text: str) -> str:
    """Remove inline ElevenLabs v3 `[audio tag]` directives (leaving pure spoken text)."""
    return " ".join(_AUDIO_TAG_RE.sub(" ", text).split())


def normalize_french_tts_punctuation(text: str) -> str:
    """Preserve & restore French apostrophes, accents, spacing, month names, and ending punctuation.

    Inline ElevenLabs v3 `[audio tag]` markers are preserved untouched.
    """
    tags: list[str] = []

    def _stash_tag(match: re.Match[str]) -> str:
        idx = len(tags)
        tags.append(match.group(0).lower())
        return f"\x00TAG{idx}\x00"

    protected = _AUDIO_TAG_RE.sub(_stash_tag, text)
    out = " ".join(_CURLY_APOS_RE.sub("'", protected).strip().split())
    if not out:
        return ""
    out = _SPACE_AROUND_APOS_RE.sub(r"\1'", out)
    for pattern, repl in _FR_ELISION_PAIRS:
        out = pattern.sub(repl, out)
    for pattern, repl in _FR_ACCENT_FIXES:
        out = pattern.sub(repl, out)
    for pattern, full_month in _MONTH_ABBR_FR:
        out = pattern.sub(full_month, out)
    # Clean leading zero on numeric dates with full month names (e.g. "02 avril 2027" -> "2 avril 2027")
    out = re.sub(
        r"\b0([1-9])\s+(janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre)\b",
        r"\1 \2",
        out,
        flags=re.IGNORECASE,
    )
    # Clean spacing around commas/periods and ensure space after punctuation before next word
    out = re.sub(r"\s+([,.])", r"\1", out)
    out = re.sub(r"([,.!?])(?=[A-Za-zÀ-ÿ])", r"\1 ", out)
    out = " ".join(out.split())
    for idx, tag in enumerate(tags):
        out = out.replace(f"\x00TAG{idx}\x00", tag)
    out = " ".join(out.split())
    spoken_tail = strip_audio_tags(out)
    if spoken_tail and spoken_tail[-1] not in ".!?…":
        out += "."
    return out


class ElevenLabsError(RuntimeError):
    """Raised when ElevenLabs synthesis fails."""


@dataclass(frozen=True, slots=True)
class WordTimestamp:
    """Exact start/end timestamp (in seconds) of a spoken word."""

    word: str
    start_s: float
    end_s: float


@dataclass(frozen=True, slots=True)
class SpeechResult:
    """Synthesized MP3 audio bytes alongside synchronized word timestamps."""

    audio_bytes: bytes
    words: tuple[WordTimestamp, ...]
    voice_id_used: str
    fallback_used: bool = False

    @property
    def duration_s(self) -> float:
        return self.words[-1].end_s if self.words else 0.0


def group_chars_to_words(
    characters: list[str],
    starts: list[float],
    ends: list[float],
) -> tuple[WordTimestamp, ...]:
    """Group ElevenLabs character-level alignment arrays into clean word timestamps."""
    count = min(len(characters), len(starts), len(ends))
    words: list[WordTimestamp] = []
    cur_chars: list[str] = []
    cur_start: float | None = None
    cur_end: float = 0.0
    in_tag = False

    def _flush() -> None:
        nonlocal cur_chars, cur_start, cur_end
        if cur_chars and cur_start is not None:
            text = "".join(cur_chars).strip()
            if text:
                words.append(WordTimestamp(word=text, start_s=cur_start, end_s=max(cur_start + 0.05, cur_end)))
        cur_chars = []
        cur_start = None
        cur_end = 0.0

    for idx in range(count):
        ch = str(characters[idx])
        # Never leak ElevenLabs v3 `[audio tag]` directives into subtitle timestamps
        if ch == "[":
            _flush()
            in_tag = True
            continue
        if in_tag:
            if ch == "]":
                in_tag = False
            continue
        if ch.isspace():
            _flush()
            continue
        if cur_start is None:
            cur_start = float(starts[idx])
        cur_chars.append(ch)
        cur_end = float(ends[idx])

    _flush()
    return tuple(words)


class ElevenLabsClient:
    """Calls ElevenLabs `/text-to-speech/{voice_id}/with-timestamps` asynchronously."""

    def __init__(
        self,
        *,
        api_key: str,
        voice_id: str = DEFAULT_FREE_VOICE_ID,
        model_id: str = DEFAULT_MODEL_ID,
        fallback_voice_id: str = DEFAULT_FREE_VOICE_ID,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("ELEVEN_LABS_API_KEY must not be empty.")
        self._api_key = api_key.strip()
        self._voice_id = voice_id.strip() or DEFAULT_FREE_VOICE_ID
        self._model_id = model_id.strip() or DEFAULT_MODEL_ID
        self._fallback_voice_id = fallback_voice_id.strip() or DEFAULT_FREE_VOICE_ID
        self._external_client = http_client

    async def _post_tts(self, voice_id: str, text: str, *, model_id: str | None = None) -> httpx.Response:
        active_model = model_id or self._model_id
        url = f"{ELEVENLABS_API_BASE}/text-to-speech/{voice_id}/with-timestamps"
        headers = {
            "xi-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        voice_settings: dict[str, float | bool]
        if active_model == "eleven_v3":
            voice_settings = {
                "stability": 0.5,
                "similarity_boost": 0.78,
                "speed": 0.90,
            }
        else:
            voice_settings = {
                "stability": 0.56,
                "similarity_boost": 0.78,
                "style": 0.22,
                "speed": 0.89,
                "use_speaker_boost": True,
            }
        payload = {
            "text": text,
            "model_id": active_model,
            "voice_settings": voice_settings,
        }
        try:
            if self._external_client is not None:
                return await self._external_client.post(url, headers=headers, json=payload, timeout=60.0)
            async with httpx.AsyncClient() as client:
                return await client.post(url, headers=headers, json=payload, timeout=60.0)
        except httpx.HTTPError as exc:
            raise ElevenLabsError(f"ElevenLabs network error: {exc}") from exc

    async def synthesize_with_timestamps(
        self,
        text: str,
        *,
        voice_id: str | None = None,
    ) -> SpeechResult:
        """Synthesize French narration MP3 + exact word timestamps.

        Automatically falls back to `DEFAULT_FREE_VOICE_ID` (*Liam*) if the configured
        voice is a community Library voice blocked on the Free API plan (`402`).
        """
        cleaned = normalize_french_tts_punctuation(text)
        if not cleaned:
            raise ElevenLabsError("Narration text must not be empty.")

        target_voice = (voice_id or self._voice_id).strip()
        fallback_used = False
        resp = await self._post_tts(target_voice, cleaned)

        if resp.status_code in {400, 404} and self._model_id == "eleven_v3":
            logger.warning(
                "ElevenLabs eleven_v3 unavailable (%s); falling back to eleven_multilingual_v2 without tags.",
                resp.status_code,
            )
            resp = await self._post_tts(target_voice, strip_audio_tags(cleaned), model_id="eleven_multilingual_v2")

        if resp.status_code == 402 and target_voice != self._fallback_voice_id:
            logger.warning(
                "ElevenLabs voice %s requires paid plan (402); falling back to premade voice %s.",
                target_voice,
                self._fallback_voice_id,
            )
            target_voice = self._fallback_voice_id
            fallback_used = True
            resp = await self._post_tts(target_voice, cleaned)

        if resp.status_code != 200:
            raise ElevenLabsError(f"ElevenLabs API error ({resp.status_code}): {resp.text[:260]}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise ElevenLabsError(f"Invalid JSON from ElevenLabs: {exc}") from exc

        audio_b64 = str(data.get("audio_base64") or "").strip()
        if not audio_b64:
            raise ElevenLabsError("ElevenLabs response missing audio_base64.")
        try:
            audio_bytes = base64.b64decode(audio_b64)
        except ValueError as exc:
            raise ElevenLabsError(f"Corrupt base64 audio from ElevenLabs: {exc}") from exc

        alignment = data.get("alignment") or data.get("normalized_alignment") or {}
        chars = alignment.get("characters") or []
        starts = alignment.get("character_start_times_seconds") or []
        ends = alignment.get("character_end_times_seconds") or []
        words = group_chars_to_words(
            [str(c) for c in chars],
            [float(s) for s in starts],
            [float(e) for e in ends],
        )
        return SpeechResult(
            audio_bytes=audio_bytes,
            words=words,
            voice_id_used=target_voice,
            fallback_used=fallback_used,
        )
