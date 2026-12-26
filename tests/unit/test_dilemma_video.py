"""Unit tests for the 'Dilemmes Anime (Choix %)' vertical MP4 generator."""

from __future__ import annotations

import io
import os
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from bot.handlers.dilemma_handler import build_dilemma_music_keyboard
from bot.services.dilemma_video import (
    DEFAULT_DILEMMA_VOICE_ID,
    AnimeDilemma,
    extract_youtube_video_id,
    generate_dilemmas,
    get_dilemma_voice_id,
    render_dilemma_layers,
    synthesize_sfx_wavs,
)
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def test_extract_youtube_video_id_accepts_valid_and_rejects_bad() -> None:
    assert extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12s") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://music.youtube.com/watch?v=9rProUQlD-I") == "9rProUQlD-I"
    assert extract_youtube_video_id("https://www.youtube.com/shorts/oKWrL9A-F4E") == "oKWrL9A-F4E"
    assert extract_youtube_video_id("http://evil.example/watch?v=dQw4w9WgXcQ") is None
    assert extract_youtube_video_id("not a url") is None


def test_dilemma_voice_id_is_distinct_from_actu30() -> None:
    with patch.dict(os.environ, {"ELEVEN_LABS_VOICE_ID": "t8BrjWUT5Z23DLLBzbuY"}, clear=False):
        os.environ.pop("ELEVEN_LABS_DILEMMA_VOICE_ID", None)
        assert get_dilemma_voice_id() == DEFAULT_DILEMMA_VOICE_ID
        assert get_dilemma_voice_id() != "t8BrjWUT5Z23DLLBzbuY"
    with patch.dict(os.environ, {"ELEVEN_LABS_VOICE_ID": DEFAULT_DILEMMA_VOICE_ID}, clear=False):
        os.environ.pop("ELEVEN_LABS_DILEMMA_VOICE_ID", None)
        assert get_dilemma_voice_id() != DEFAULT_DILEMMA_VOICE_ID


def test_synthesize_sfx_wavs_produces_valid_stereo_audio(tmp_path: Path) -> None:
    tick_wav, gling_wav = synthesize_sfx_wavs(tmp_path)
    assert tick_wav.is_file() and gling_wav.is_file()
    with wave.open(str(tick_wav), "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getframerate() == 44_100
        assert abs(wf.getnframes() / 44_100 - 3.0) < 0.05
    with wave.open(str(gling_wav), "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getframerate() == 44_100
        assert wf.getnframes() / 44_100 >= 0.9


async def test_fallback_dilemmas_are_balanced_and_original() -> None:
    items = await generate_dilemmas(None, count=6)
    assert len(items) == 6
    diffs = {d.difficulty for d in items}
    assert {"facile", "equilibre", "impossible", "oui_non"}.issubset(diffs)
    joined = " ".join(f"{d.benefit_text} {d.downside_text}" for d in items).lower()
    # Must NOT recycle the user's reference examples
    assert "one for all" not in joined
    assert "lampe goku" not in joined
    assert "all might" not in joined


def test_render_dilemma_layers_and_callbacks(tmp_path: Path) -> None:
    d = AnimeDilemma(
        benefit_text="Tu maîtrises l'Infini de Gojo",
        benefit_highlight="Gojo",
        benefit_gif_query="Satoru Gojo anime gif",
        downside_text="Mais tu dois affronter Sukuna chaque année",
        downside_highlight="Sukuna",
        downside_gif_query="Sukuna anime gif",
        percentage=54,
        difficulty="equilibre",
    )
    layers = render_dilemma_layers(d)
    assert set(layers.keys()) == {"bg", "btn", "c3", "c2", "c1", "pct"}
    for raw in layers.values():
        with Image.open(io.BytesIO(raw)) as im:
            assert im.size == (1080, 1920)

    markup = build_dilemma_music_keyboard([tmp_path / "musique_1.mp3", tmp_path / "musique_2.mp3"])
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert all(len(cb.encode("utf-8")) <= CALLBACK_MAX_BYTES for cb in cbs)
