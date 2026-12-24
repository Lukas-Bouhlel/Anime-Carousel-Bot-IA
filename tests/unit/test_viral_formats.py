"""Unit tests for viral studio formats (History, Story, Quiz, VS Debate, Reco, Dynamic Reel)."""

from __future__ import annotations

import io
import random
from pathlib import Path

from PIL import Image

from bot.handlers.studio import build_studio_actions_keyboard, build_studio_category_keyboard
from bot.handlers.studio_formats import build_reco_mood_keyboard
from bot.models.slide import Category, Slide
from bot.services.ai_generator import build_fallback_tiktok_caption
from bot.services.debate_generator import DebateContender, DebateMatchup, DebateSlideRenderer
from bot.services.history_tracker import HistoryTracker
from bot.services.quiz_generator import QuizRound, QuizSlideRenderer
from bot.services.reco_generator import RECO_MOODS, RecoAnime, RecoSlideRenderer
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH
from bot.services.story_generator import StoryPack, StorySlideContent, StorySlideRenderer
from bot.services.video_builder import build_dynamic_reel_command
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def _sample_img(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (600, 900), color)
    for x in range(0, 300):
        for y in range(0, 450):
            img.putpixel((x, y), (min(255, color[0] + 90), color[1], color[2]))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_history_tracker_avoids_repeats_and_resets(tmp_path: Path) -> None:
    tracker = HistoryTracker(tmp_path / "hist.json", max_per_bucket=5)
    pool = ["A", "B", "C"]
    rng = random.Random(1)
    first = tracker.pick_fresh(pool, lambda x: x, bucket="quiz", count=2, rng=rng)
    assert len(first) == 2
    remaining = set(pool) - set(first)
    second = tracker.pick_fresh(pool, lambda x: x, bucket="quiz", count=1, rng=rng)
    assert second[0] in remaining
    # Once exhausted, resets cleanly instead of returning empty
    third = tracker.pick_fresh(pool, lambda x: x, bucket="quiz", count=2, rng=rng)
    assert len(third) == 2


def test_story_renderer_outputs_4_png_slides() -> None:
    img = _sample_img((40, 70, 130))
    pack = StoryPack(
        anime_title="Attack on Titan",
        source_url="https://anilist.co/anime/16498",
        slides=(
            StorySlideContent("HISTOIRE VRAIE", "HOOK TEST", "Accroche choc."),
            StorySlideContent("CHAPITRE 01", "DÉBUTS", "Premier chapitre."),
            StorySlideContent("CHAPITRE 02", "SUCCÈS", "Second chapitre."),
            StorySlideContent("CONCLUSION", "HÉRITAGE", "Conclusion forte.", "Ton moment préféré ?"),
        ),
        image_pool=(img,),
    )
    renderer = StorySlideRenderer(fonts_dir=None)
    for idx, content in enumerate(pack.slides, start=1):
        png = renderer.render_slide_bytes(content, index=idx, total=4, image_bytes=img)
        with Image.open(io.BytesIO(png)) as out:
            assert out.format == "PNG"
            assert out.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_quiz_renderer_blurs_question_and_sharpens_answer() -> None:
    rnd = QuizRound(
        title="Fullmetal Alchemist: Brotherhood",
        year=2009,
        studio="BONES",
        episodes=64,
        score=90,
        genre_label="Action",
        source_url=None,
        image_bytes=_sample_img((50, 80, 140)),
    )
    renderer = QuizSlideRenderer(fonts_dir=None)
    q_png = renderer.render_question_bytes(rnd, round_index=1, total_rounds=3, slide_index=1, total_slides=6)
    a_png = renderer.render_answer_bytes(rnd, round_index=1, total_rounds=3, slide_index=2, total_slides=6)
    assert q_png != a_png
    for raw in (q_png, a_png):
        with Image.open(io.BytesIO(raw)) as out:
            assert out.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_debate_and_reco_renderers_output_1080x1920() -> None:
    img_a = _sample_img((150, 40, 40))
    img_b = _sample_img((30, 70, 150))
    matchup = DebateMatchup(
        left=DebateContender("Gojo Satoru", "Jujutsu Kaisen", img_a),
        right=DebateContender("Saitama", "One-Punch Man", img_b),
    )
    vs_png = DebateSlideRenderer(fonts_dir=None).render_matchup_bytes(matchup, index=1, total=3)
    with Image.open(io.BytesIO(vs_png)) as out:
        assert out.size == (SLIDE_WIDTH, SLIDE_HEIGHT)

    mood = RECO_MOODS["cry"]
    items = [
        RecoAnime("Violet Evergarden", "Bouleversant.", 2018, 13, 86, "Kyoto Animation", None, img_a),
        RecoAnime("A Silent Voice", "Émouvant.", 2016, 1, 88, "Kyoto Animation", None, img_b),
    ]
    reco_r = RecoSlideRenderer(fonts_dir=None)
    c_png = reco_r.render_cover_bytes(mood, items)
    i_png = reco_r.render_item_bytes(items[0], mood, index=2, total=3)
    for raw in (c_png, i_png):
        with Image.open(io.BytesIO(raw)) as out:
            assert out.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_dynamic_reel_ffmpeg_command_uses_zoompan_xfade_and_progress_bar() -> None:
    cmd = build_dynamic_reel_command(
        "ffmpeg",
        [Path("s1.png"), Path("s2.png"), Path("s3.png")],
        Path("out.mp4"),
        seconds_per_slide=3.2,
        transition_s=0.45,
    )
    joined = " ".join(cmd)
    assert "zoompan=" in joined
    assert "xfade=" in joined
    assert "drawbox=" in joined
    assert "#FF2A2A" in joined
    assert "libx264" in cmd and "yuv420p" in cmd


def test_fallback_caption_matches_format_tone() -> None:
    quiz_cap = build_fallback_tiktok_caption(
        [Slide(id=1, category=Category.ANECDOTE, title="Quiz Anime #1", description="x")],
        Category.ANECDOTE,
    )
    assert "#quizanime" in quiz_cap

    trib_cap = build_fallback_tiktok_caption(
        [Slide(id=2, category=Category.ACTUS, title="Hommage à Test", description="x")],
        Category.ACTUS,
    )
    assert "#hommage" in trib_cap

    vs_cap = build_fallback_tiktok_caption(
        [Slide(id=3, category=Category.ANECDOTE, title="Gojo VS Saitama", description="x")],
        Category.ANECDOTE,
    )
    assert "#duelanime" in vs_cap


def test_all_new_studio_callbacks_under_64_bytes() -> None:
    for markup in (
        build_studio_category_keyboard(),
        build_reco_mood_keyboard(),
        build_studio_actions_keyboard(Category.ANECDOTE),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= CALLBACK_MAX_BYTES
