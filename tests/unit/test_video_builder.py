"""Unit tests for FFmpeg CarouselVideoBuilder."""

from __future__ import annotations

from pathlib import Path

import pytest

from bot.handlers.studio import build_studio_actions_keyboard
from bot.models.slide import Category
from bot.services.video_builder import (
    CarouselVideoBuilder,
    VideoBuildError,
    build_ffmpeg_command,
    list_music_tracks,
    match_anime_music,
)
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def test_build_ffmpeg_command_without_music(tmp_path: Path) -> None:
    s1 = tmp_path / "s1.png"
    s2 = tmp_path / "s2.png"
    out = tmp_path / "out.mp4"

    cmd = build_ffmpeg_command("ffmpeg", [s1, s2], out, seconds_per_slide=3.0)
    assert cmd[0] == "ffmpeg"
    assert "-an" in cmd
    assert "concat=n=2:v=1:a=0[vout]" in ";".join(cmd)
    assert "libx264" in cmd
    assert "yuv420p" in cmd
    assert cmd[-1] == str(out)


def test_build_ffmpeg_command_with_music_fade(tmp_path: Path) -> None:
    s1 = tmp_path / "s1.png"
    music = tmp_path / "track.mp3"
    out = tmp_path / "out.mp4"

    cmd = build_ffmpeg_command("ffmpeg", [s1], out, music_path=music, seconds_per_slide=4.0)
    assert "-stream_loop" in cmd
    assert "aac" in cmd
    assert any("afade=t=out:st=2.50:d=1.5" in arg for arg in cmd)
    assert "-shortest" in cmd


def test_list_music_tracks_filters_audio_extensions(tmp_path: Path) -> None:
    (tmp_path / "epic.mp3").write_bytes(b"a")
    (tmp_path / "chill.wav").write_bytes(b"b")
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")

    tracks = list_music_tracks(tmp_path)
    assert [t.name for t in tracks] == ["chill.wav", "epic.mp3"]


async def test_build_mp4_validates_missing_slides(tmp_path: Path) -> None:
    builder = CarouselVideoBuilder(output_dir=tmp_path, ffmpeg_bin="ffmpeg")
    with pytest.raises(VideoBuildError, match="Missing slide"):
        await builder.build_mp4([tmp_path / "nope.png"])


def test_studio_actions_callback_data_under_64_bytes() -> None:
    markup = build_studio_actions_keyboard(Category.TOP_MOIS)
    for row in markup.inline_keyboard:
        for btn in row:
            assert btn.callback_data is not None
            assert len(btn.callback_data.encode("utf-8")) <= CALLBACK_MAX_BYTES


def test_match_anime_music_selects_matching_piano_cover(tmp_path: Path) -> None:
    for name in (
        "frieren_piano.mp3",
        "naruto_sadness_piano.mp3",
        "one_piece_piano.mp3",
        "snk_piano_cover.mp3",
        "unravel_piano.mp3",
    ):
        (tmp_path / name).write_bytes(b"mp3")

    assert match_anime_music("ONE PIECE — Arc Elbaph", tmp_path) == tmp_path / "one_piece_piano.mp3"
    assert match_anime_music("Attack on Titan finale", tmp_path) == tmp_path / "snk_piano_cover.mp3"
    assert match_anime_music("Tokyo Ghoul remake", tmp_path) == tmp_path / "unravel_piano.mp3"
    assert match_anime_music("Frieren S2", tmp_path) == tmp_path / "frieren_piano.mp3"
    # Fallback to first track when unknown anime
    assert match_anime_music("Unknown Anime", tmp_path) == tmp_path / "frieren_piano.mp3"
