"""Unit tests for ElevenLabs TTS client, ASS karaoke subtitle builder, and narrated MP4 pipeline."""

from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from bot.handlers.studio import build_studio_actions_keyboard, build_studio_category_keyboard
from bot.models.slide import Category
from bot.services.elevenlabs_client import (
    DEFAULT_FREE_VOICE_ID,
    ElevenLabsClient,
    WordTimestamp,
    group_chars_to_words,
    normalize_french_tts_punctuation,
)
from bot.services.narrated_video import (
    _build_narrated_ffmpeg_cmd,
    find_local_clips,
    pick_background_music,
)
from bot.services.subtitle_builder import build_tiktok_ass, chunk_words, escape_ass_filter_path
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def test_group_chars_to_words_merges_non_space_chars() -> None:
    chars = ["B", "o", "n", "j", "o", "u", "r", " ", "!", " ", "T", "o", "p"]
    starts = [0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6]
    ends = [0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.7]
    words = group_chars_to_words(chars, starts, ends)
    assert [w.word for w in words] == ["Bonjour", "!", "Top"]
    assert words[0].start_s == 0.0 and words[0].end_s == 0.35


async def test_elevenlabs_client_falls_back_on_402_library_voice() -> None:
    fake_mp3 = b"ID3-fake-mp3"
    req = httpx.Request("POST", "https://api.elevenlabs.io/v1/text-to-speech/lib/with-timestamps")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [
        httpx.Response(402, json={"detail": {"code": "paid_plan_required"}}, request=req),
        httpx.Response(
            200,
            json={
                "audio_base64": base64.b64encode(fake_mp3).decode("ascii"),
                "alignment": {
                    "characters": ["S", "a", "l", "u", "t"],
                    "character_start_times_seconds": [0.0, 0.1, 0.2, 0.3, 0.4],
                    "character_end_times_seconds": [0.1, 0.2, 0.3, 0.4, 0.5],
                },
            },
            request=req,
        ),
    ]
    client = ElevenLabsClient(api_key="test-key", voice_id="library_voice_123", http_client=mock_http)
    res = await client.synthesize_with_timestamps("Salut")
    assert res.audio_bytes == fake_mp3
    assert res.fallback_used is True
    assert res.voice_id_used == DEFAULT_FREE_VOICE_ID
    assert [w.word for w in res.words] == ["Salut"]


def test_build_tiktok_ass_highlights_each_active_word_and_escapes_windows_path() -> None:
    words = [
        WordTimestamp("Incroyable", 0.0, 0.4),
        WordTimestamp("ce", 0.4, 0.6),
        WordTimestamp("combat!", 0.6, 1.0),
        WordTimestamp("Vraiment", 1.1, 1.5),
    ]
    chunks = chunk_words(words, max_words=3, max_chars=18)
    assert len(chunks) >= 2
    ass = build_tiktok_ass(words)
    assert "[Events]" in ass
    assert "&H002A2AFF&" in ass
    assert "INCROYABLE" in ass
    escaped = escape_ass_filter_path(Path(r"C:\tmp\sub'1.ass"))
    assert r"\:" in escaped and r"\'" in escaped


def test_find_local_clips_matches_anime_subfolder(tmp_path: Path) -> None:
    sub = tmp_path / "jujutsu_kaisen"
    sub.mkdir()
    clip = sub / "gojo.mp4"
    clip.write_bytes(b"mp4")
    found = find_local_clips("Jujutsu Kaisen", clips_dir=tmp_path)
    assert found == [clip]


def test_narrated_ffmpeg_command_includes_ass_progress_bgm_and_audio(tmp_path: Path) -> None:
    songs = tmp_path / "songs"
    songs.mkdir()
    track = songs / "musique_1.mp3"
    track.write_bytes(b"mp3")
    picked = pick_background_music(songs_dir=songs, fallback_dir=tmp_path / "missing")
    assert picked == track

    cmd = _build_narrated_ffmpeg_cmd(
        "ffmpeg",
        [Path("a.png"), Path("b.png")],
        Path("voice.mp3"),
        Path("captions.ass"),
        Path("out.mp4"),
        duration_s=10.0,
        music_path=picked,
    )
    joined = " ".join(cmd)
    assert "ass=" in joined
    assert "zoompan=" in joined
    assert "overlay=" in joined
    assert "amix=" in joined and "normalize=0" in joined
    assert "afade=" in joined
    assert "aac" in cmd and "libx264" in cmd


def test_voice_callbacks_under_64_bytes() -> None:
    for markup in (build_studio_category_keyboard(), build_studio_actions_keyboard(Category.ACTUS)):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= CALLBACK_MAX_BYTES


def test_normalize_french_tts_punctuation_restores_apostrophes_and_months() -> None:
    raw = "C est l anime d un studio culte,sorti le 02 AVR. 2027 et qu il faut voir  , ca va etre tres lourd deja"
    out = normalize_french_tts_punctuation(raw)
    assert "C'est l'anime d'un" in out
    assert "2 avril 2027" in out
    assert "qu'il" in out
    assert "ça va être très lourd déjà." in out
    assert ", sorti" in out
    # Regression guard: "vingt sept." (27 / 2027) MUST NEVER become "septembre"
    assert normalize_french_tts_punctuation("En deux mille vingt sept.") == "En deux mille vingt sept."
    assert normalize_french_tts_punctuation("Le 15 SEPT. 2027.") == "Le 15 septembre 2027."
    # Regression guard: full month names MUST NEVER be double-expanded ("avrilil", "juilletet", etc.)
    assert normalize_french_tts_punctuation("Le 2 avril 2027.") == "Le 2 avril 2027."
    assert normalize_french_tts_punctuation("Le 14 juillet 2027.") == "Le 14 juillet 2027."
    assert normalize_french_tts_punctuation("Le 15 octobre 2027.") == "Le 15 octobre 2027."
    assert normalize_french_tts_punctuation("Le 20 décembre 2027.") == "Le 20 décembre 2027."
    # Curly quotes & spaced apostrophes normalized cleanly
    assert normalize_french_tts_punctuation("L’ anime c ' est top !") == "L'anime c'est top !"


def test_build_tiktok_ass_enforces_single_line_cues_with_q2() -> None:
    words = [
        WordTimestamp("Officiellement", 0.0, 0.6),
        WordTimestamp("daté", 0.6, 0.9),
        WordTimestamp("pour", 0.9, 1.1),
        WordTimestamp("avril", 1.1, 1.4),
        WordTimestamp("2027!", 1.4, 1.9),
    ]
    chunks = chunk_words(words)
    assert all(len(c) <= 2 for c in chunks)
    assert chunks[0] == [words[0]]  # long word isolated on its own single line
    ass = build_tiktok_ass(words)
    for line in ass.splitlines():
        if line.startswith("Dialogue:"):
            assert r"\q2" in line
            assert r"\N" not in line


def test_build_tiktok_ass_never_overlaps_across_fast_chunks() -> None:
    """Regression guard: fast 'pour ce' before 'deuxième cour' MUST NOT stack 2 lines in libass."""

    def _to_cs(ts: str) -> int:
        h, m, rest = ts.split(":")
        s, cs = rest.split(".")
        return ((int(h) * 3600) + (int(m) * 60) + int(s)) * 100 + int(cs)

    words = [
        WordTimestamp("pour", 9.72, 9.86),
        WordTimestamp("ce", 9.86, 9.93),  # short 70ms word that previously extended +180ms into chunk 2!
        WordTimestamp("deuxième", 9.93, 10.30),
        WordTimestamp("cour", 10.30, 10.55),
        WordTimestamp("tant", 10.55, 10.70),
        WordTimestamp("attendu.", 10.70, 11.10),
    ]
    ass = build_tiktok_ass(words)
    dialogues = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")]
    assert len(dialogues) >= 5
    prev_end = -1
    for ln in dialogues:
        fields = ln.split(",", 9)
        start_cs = _to_cs(fields[1])
        end_cs = _to_cs(fields[2])
        assert end_cs > start_cs
        assert start_cs >= prev_end, f"Overlap detected in ASS: {ln} (start={start_cs} < prev_end={prev_end})"
        assert r"\q2" in ln and r"\N" not in ln
        prev_end = end_cs


def test_bracket_audio_tags_stripped_from_tts_and_subtitles() -> None:
    raw = "[excited] Incroyable ! [short pause] C est l anime d une annee meme deja"
    norm = normalize_french_tts_punctuation(raw)
    assert "[" not in norm and "]" not in norm
    assert norm.startswith("Incroyable !")
    assert "C'est l'anime" in norm and "déjà" in norm

    chars = list("[excited] Incroyable ! [short pause] Sekiro")
    starts = [i * 0.05 for i in range(len(chars))]
    ends = [(i + 1) * 0.05 for i in range(len(chars))]
    words = group_chars_to_words(chars, starts, ends)
    assert [w.word for w in words] == ["Incroyable", "!", "Sekiro"]
    assert all("[" not in w.word and "]" not in w.word for w in words)
