"""Async ElevenLabs TTS client with word-level timestamps & free-tier voice fallback."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import Final

import httpx

logger = logging.getLogger(__name__)

ELEVENLABS_API_BASE: Final[str] = "https://api.elevenlabs.io/v1"
DEFAULT_FREE_VOICE_ID: Final[str] = "TX3LPaxmHKxFdv7VOQHJ"  # Liam (premade multilingual, Free API OK)
DEFAULT_MODEL_ID: Final[str] = "eleven_multilingual_v2"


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

    async def _post_tts(self, voice_id: str, text: str) -> httpx.Response:
        url = f"{ELEVENLABS_API_BASE}/text-to-speech/{voice_id}/with-timestamps"
        headers = {
            "xi-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "text": text,
            "model_id": self._model_id,
            "voice_settings": {
                "stability": 0.42,
                "similarity_boost": 0.78,
                "style": 0.35,
                "use_speaker_boost": True,
            },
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
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ElevenLabsError("Narration text must not be empty.")

        target_voice = (voice_id or self._voice_id).strip()
        fallback_used = False
        resp = await self._post_tts(target_voice, cleaned)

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
