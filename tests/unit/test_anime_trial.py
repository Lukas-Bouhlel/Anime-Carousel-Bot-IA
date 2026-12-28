"""Unit tests for 'Le Procès d'anime' and VO quote lookup (Immersion Kit v2 + Nadeshiko)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from PIL import Image

from bot.handlers.trial_handler import build_trial_menu_keyboard
from bot.services.anime_trial import (
    _compose_character_courtroom_scene,
    _compose_exhibit_base,
    build_curated_trial_script,
    build_trial_ffmpeg_cmd,
    fetch_character_assets,
    generate_custom_trial_script,
    list_curated_trials,
    render_courtroom_backdrop,
    render_trial_overlay,
)
from bot.services.vo_quote_finder import (
    VOQuerySpec,
    fetch_vo_quote_clip,
    search_immersionkit_vo,
    search_nadeshiko_vo,
)


def test_curated_trials_are_concise_single_fact_and_follow_style() -> None:
    trials = list_curated_trials()
    assert [t.episode_key for t in trials] == ["light", "eren", "itachi"]
    for t in trials:
        assert len(t.scenes) == 6
        assert [s.role for s in t.scenes] == ["hook", "exhibit", "fact", "defense", "verdict", "cta"]
        assert "prouve-moi le contraire" in t.scenes[0].voiceover.lower()
        assert "spoiler" not in t.scenes[0].voiceover.lower()
        assert "spoiler" not in t.description.lower()
        assert t.scenes[1].voiceover == ""  # Silent narrator during real VO audio exhibit
        assert "j'ai tort ?" in t.scenes[-1].voiceover.lower()
        assert len(t.hashtags) == 5
        assert len(t.vo_queries) == 1  # Single clean natural quote per episode
        assert all(s.image_prompt.endswith("dark anime courtroom, red dramatic light, 9:16, no text") for s in t.scenes)
        total_words = sum(len(s.voiceover.split()) for s in t.scenes)
        assert total_words <= 80  # Fits comfortably inside max 45 seconds!

    markup = build_trial_menu_keyboard()
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert cbs == ["s:tr:cur:light", "s:tr:cur:eren", "s:tr:cur:itachi", "s:tr:custom", "s:menu"]
    assert all(len(cb.encode("utf-8")) <= 64 for cb in cbs)


async def test_vo_quote_finder_immersionkit_and_nadeshiko_with_video() -> None:
    fake_mp3 = b"ID3" + (b"\x00" * 2048)
    fake_jpg = b"\xff\xd8" + (b"\x00" * 2048)
    fake_mp4 = b"\x00\x00\x00\x18ftyp" + (b"\x00" * 2048)

    def _ik_handler(request: httpx.Request) -> httpx.Response:
        if "apiv2.immersionkit.com/search" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "examples": [
                        {
                            "id": "anime_death_note_000000455",
                            "title": "death_note",
                            "sentence": "僕は正義だ！",
                            "sound": "A_DeathNote_12_0.16.29.210-0.16.30.350.mp3",
                            "image": "A_DeathNote_12_0.16.29.780.jpg",
                        }
                    ]
                },
            )
        if str(request.url).endswith(".mp3"):
            return httpx.Response(200, content=fake_mp3)
        if str(request.url).endswith(".jpg"):
            return httpx.Response(200, content=fake_jpg)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_ik_handler)) as client:
        clip = await search_immersionkit_vo(
            VOQuerySpec(
                query_ja="僕は正義だ",
                anime_en="Death Note",
                ik_deck_slug="death_note",
                ik_example_id="anime_death_note_000000455",
            ),
            http_client=client,
        )
    assert clip is not None and clip.provider == "immersionkit"
    assert clip.source_label == "Death Note · Ép. 12"
    assert clip.audio_bytes == fake_mp3 and clip.image_bytes == fake_jpg

    def _nade_handler(request: httpx.Request) -> httpx.Response:
        if "apiv2.immersionkit.com" in str(request.url):
            return httpx.Response(200, json={"examples": []})
        if "api.nadeshiko.co/v1/search" in str(request.url):
            assert request.headers.get("Authorization") == "Bearer test-nade-key"
            return httpx.Response(
                200,
                json={
                    "segments": [
                        {
                            "mediaPublicId": "cqlbG1y3oMcS",
                            "episode": 5,
                            "textJa": {"content": "俺は進み続ける"},
                            "urls": {
                                "audioUrl": "https://cdn.nadeshiko.co/media/110277/5/test.mp3",
                                "imageUrl": "https://cdn.nadeshiko.co/media/110277/5/test.webp",
                                "videoUrl": "https://cdn.nadeshiko.co/media/110277/5/test.mp4",
                            },
                        }
                    ]
                },
            )
        if str(request.url).endswith(".mp3"):
            return httpx.Response(200, content=fake_mp3)
        if str(request.url).endswith(".webp"):
            return httpx.Response(200, content=fake_jpg)
        if str(request.url).endswith(".mp4"):
            return httpx.Response(200, content=fake_mp4)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_nade_handler)) as client:
        clip2 = await fetch_vo_quote_clip(
            [VOQuerySpec(query_ja="俺は進み続ける", anime_en="Attack on Titan Final Season", nadeshiko_media_id="cqlbG1y3oMcS", episode=5)],
            nadeshiko_api_key="test-nade-key",
            http_client=client,
        )
        direct = await search_nadeshiko_vo(
            VOQuerySpec(query_ja="俺は進み続ける", nadeshiko_media_id="cqlbG1y3oMcS", episode=5),
            api_key="",
            http_client=client,
        )
    assert clip2 is not None and clip2.provider == "nadeshiko"
    assert clip2.source_label == "Attack on Titan Final Season · Ép. 5"
    assert clip2.video_bytes == fake_mp4
    assert direct is None


async def test_fetch_character_assets_anilist() -> None:
    fake_png = b"\x89PNG" + (b"\x00" * 2048)

    def _anilist_handler(request: httpx.Request) -> httpx.Response:
        if "graphql.anilist.co" in str(request.url):
            body = json.loads(request.content)
            assert body["variables"]["s"] == "Eren Yeager"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "Character": {
                            "image": {"large": "https://cdn.example/eren.png"},
                            "media": {"nodes": [{"bannerImage": "https://cdn.example/aot_banner.png"}]},
                        }
                    }
                },
            )
        return httpx.Response(200, content=fake_png)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_anilist_handler)) as client:
        portrait, key_vis = await fetch_character_assets("Eren Jäger", "L'Attaque des Titans", http_client=client)
    assert portrait == fake_png and key_vis == fake_png


async def test_custom_trial_script_enforces_style_and_hashtags() -> None:
    fake_gen = AsyncMock()
    fake_gen._text_model = "gemini-test"
    payload = {
        "character": "Lelouch",
        "anime": "Code Geass",
        "anime_en": "Code Geass",
        "opinion": "Lelouch a sacrifié trop d'innocents.",
        "quote_ja": "",
        "quote_fr": "« À vérifier »",
        "source_label": "Code Geass · Épisode à vérifier",
        "episode": None,
        "scenes": {
            "hook": {"headline": "LELOUCH COUPABLE", "voiceover": "Lelouch avait tort. Prouve-moi le contraire.", "image_prompt": "masked strategist in courtroom"},
            "exhibit": {"headline": "EXTRAIT VO", "image_prompt": "chess king piece falling"},
            "fact": {"headline": "LE FAIT", "voiceover": "Un fait avéré.", "image_prompt": "red chess board"},
            "defense": {"headline": "DÉFENSE", "voiceover": "Il cherchait la paix.", "image_prompt": "scales of justice"},
            "verdict": {"headline": "VERDICT", "voiceover": "La fin ne justifie pas tout.", "image_prompt": "wooden gavel"},
            "cta": {"headline": "J'AI TORT ?", "voiceover": "J'ai tort ? Dis-moi pourquoi.", "image_prompt": "empty dock"},
        },
        "title": "Le Procès de Lelouch",
        "description": "Débat Code Geass.",
        "hashtags": ["CodeGeass", "#Lelouch", "#LeProcesDanime"],
        "pinned_comment": "Lelouch : héros ou tyran ?",
    }
    fake_gen._post_json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}
    script = await generate_custom_trial_script("Lelouch", None, generator=fake_gen)
    assert len(script.scenes) == 6
    assert len(script.hashtags) == 5
    assert all(s.image_prompt.endswith("dark anime courtroom, red dramatic light, 9:16, no text") for s in script.scenes)


def test_trial_visuals_and_continuous_music_with_moving_exhibit(tmp_path: Path) -> None:
    script = build_curated_trial_script("light")
    bg = render_courtroom_backdrop("hook", seed=1)
    pbuf = io.BytesIO()
    Image.new("RGB", (400, 600), (160, 40, 50)).save(pbuf, format="PNG")
    hook_bg = _compose_character_courtroom_scene(bg, pbuf.getvalue(), role="hook")
    with Image.open(io.BytesIO(hook_bg)) as im:
        assert im.size == (1080, 1920)
    ex_bg = _compose_exhibit_base(bg, None, video_overlay_mode=True)
    with Image.open(io.BytesIO(ex_bg)) as im:
        assert im.size == (1080, 1920)
    ov = render_trial_overlay(script.scenes[1], script, source_label="Death Note · Ép. 12", draw_exhibit_border=True)
    with Image.open(io.BytesIO(ov)) as im:
        assert im.size == (1080, 1920) and im.mode == "RGBA"

    bases = [tmp_path / f"b{i}.png" for i in range(6)]
    ovs = [tmp_path / f"o{i}.png" for i in range(6)]
    auds = [tmp_path / f"a{i}.wav" for i in range(6)]
    ex_vid = tmp_path / "exhibit.mp4"
    music = tmp_path / "m.mp3"
    cmd = build_trial_ffmpeg_cmd(
        "ffmpeg",
        base_paths=bases,
        overlay_paths=ovs,
        durations=[4.0, 2.5, 9.0, 7.0, 6.0, 3.0],
        audio_paths=auds,
        ass_path=tmp_path / "t.ass",
        output_path=tmp_path / "out.mp4",
        exhibit_video_path=ex_vid,
        music_path=music,
    )
    joined = " ".join(cmd)
    # Music MUST keep playing continuously even while the character speaks (no mute-cut!).
    assert "if(between(t," not in joined
    assert "volume=0.09" in joined
    assert "overlay=x=70:y=580:shortest=1" in joined
    assert "-stream_loop -1" in joined
    assert "volume=1.25,alimiter=limit=0.92" in joined
    assert "-maxrate 4500k" in joined
