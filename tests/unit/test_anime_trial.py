"""Unit tests for 'Le Procès d'anime' and VO quote lookup (Immersion Kit v2 + Nadeshiko)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from PIL import Image

from bot.handlers.trial_handler import _build_trial_preview_keyboard, build_trial_menu_keyboard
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
from bot.services.trial_sprites import (
    CourtroomLevelAssets,
    build_sprite_animation_timeline,
    character_slug,
    compose_character_in_dock_frame,
    ensure_character_sprites,
    find_character_signature_sfx,
    find_character_sprites,
    remove_solid_background,
    slice_sprite_sheet,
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

    # Also verify pre-rendered animated scene clips & synced courtroom SFX wire cleanly into FFmpeg
    scene_vids: list[Path | None] = [tmp_path / f"sv{i}.mp4" for i in range(6)]
    gavel_p = tmp_path / "sfx_gavel_double.mp3"
    cmd_anim = build_trial_ffmpeg_cmd(
        "ffmpeg",
        base_paths=bases,
        overlay_paths=ovs,
        durations=[4.0, 2.5, 9.0, 7.0, 6.0, 3.0],
        audio_paths=auds,
        ass_path=tmp_path / "t.ass",
        output_path=tmp_path / "out_anim.mp4",
        scene_video_paths=scene_vids,
        sfx_events=[(gavel_p, 22.75, 0.92)],
        music_path=music,
    )
    joined_anim = " ".join(cmd_anim)
    assert "[sv0][ov0]overlay=0:0" in joined_anim
    assert "[sv4][ov4]overlay=0:0" in joined_anim
    assert "adelay=22750|22750" in joined_anim
    assert "amix=inputs=3" in joined_anim

    # Verify preview keyboard callback_data stays <= 64 UTF-8 bytes
    prev_kb = _build_trial_preview_keyboard()
    prev_cbs = [btn.callback_data for row in prev_kb.inline_keyboard for btn in row if btn.callback_data]
    assert "s:tr:sprites" in prev_cbs
    assert all(len(cb.encode("utf-8")) <= 64 for cb in prev_cbs)


def test_sprite_slicing_background_removal_and_dock_composition(tmp_path: Path) -> None:
    assert character_slug("Eren Jäger") == "eren_jager"
    assert character_slug("Light Yagami") == "light_yagami"

    # Build synthetic 6-pose sprite sheet on pure white background with an interior white collar
    sheet = Image.new("RGB", (1200, 400), (255, 255, 255))
    for i in range(6):
        x0 = 20 + i * 195
        # Dark outline body + interior white patch (must NOT be erased by edge flood-fill!)
        for y in range(60, 380):
            for x in range(x0, x0 + 140):
                sheet.putpixel((x, y), (35, 30, 40))
        for y in range(110, 150):
            for x in range(x0 + 45, x0 + 95):
                sheet.putpixel((x, y), (255, 255, 255))

    cleaned = remove_solid_background(sheet)
    assert cleaned.getpixel((0, 0))[3] == 0  # Corner background removed
    assert cleaned.getpixel((20 + 60, 130))[3] == 255  # Interior white collar preserved!

    frames = slice_sprite_sheet(cleaned, expected_frames=6)
    assert len(frames) == 6
    assert len({f.size for f in frames}) == 1  # Uniform aligned frame canvas

    # Timeline sums cleanly to requested duration
    tl_hook = build_sprite_animation_timeline("hook", 4.5, 6)
    assert abs(sum(d for _, d in tl_hook) - 4.5) < 0.02
    assert {fi for fi, _ in tl_hook}.issubset({0, 1})  # Closed-mouth brooding while AI narrates
    assert len(tl_hook) == 2  # Exactly 1 deliberate expression shift
    tl_voice = build_sprite_animation_timeline("exhibit", 2.8, 6)
    assert abs(sum(d for _, d in tl_voice) - 2.8) < 0.02
    # During AI-narrated "fact" & "cta", defendant changes expression at most 1-2 times (never fidgety!)
    tl_fact = build_sprite_animation_timeline("fact", 8.5, 6)
    assert abs(sum(d for _, d in tl_fact) - 8.5) < 0.02
    assert {fi for fi, _ in tl_fact}.issubset({0, 1})
    assert len(tl_fact) <= 3  # Max 2 expression changes across the entire fact beat
    tl_cta = build_sprite_animation_timeline("cta", 3.0, 6)
    assert abs(sum(d for _, d in tl_cta) - 3.0) < 0.02
    assert len(tl_cta) == 2  # Exactly 1 shift (smirk -> cold stare)
    # During cult "signature" climax (e.g. Light's crazy laugh!), reaches peak laugh frames 4 & 5!
    tl_sig = build_sprite_animation_timeline("signature", 3.6, 6)
    assert abs(sum(d for _, d in tl_sig) - 3.6) < 0.02
    assert 4 in {fi for fi, _ in tl_sig} and 5 in {fi for fi, _ in tl_sig}

    # Signature SFX alias lookup
    (tmp_path / "signature_eren_jager.mp3").write_bytes(b"ID3" + b"\x00" * 2048)
    assert find_character_signature_sfx("Eren Yeager", sfx_dir=tmp_path) is not None

    # Compose inside mock courtroom dock layers
    assets = CourtroomLevelAssets(
        chambre=Image.new("RGB", (1080, 1920), (20, 14, 24)),
        bureau=Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)),
        accuser=Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)),
        chaine=Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)),
    )
    frame_out = compose_character_in_dock_frame(assets, frames[0], role="hook", intensity=0.8)
    assert frame_out.size == (1080, 1920) and frame_out.mode == "RGB"

    # Discovery via alias (e.g. "Eren Yeager" finds "stripe_eren_jager.webp")
    (tmp_path / "stripe_eren_jager.webp").write_bytes(b"fake")
    (tmp_path / "stripe_eren_jager_voice.webp").write_bytes(b"fake")
    found = find_character_sprites("Eren Yeager", sprites_dir=tmp_path)
    assert found.has_both


async def test_ensure_character_sprites_auto_generates_and_caches(tmp_path: Path) -> None:
    import base64

    sheet = Image.new("RGB", (1200, 400), (255, 255, 255))
    for i in range(6):
        x0 = 20 + i * 195
        for y in range(60, 380):
            for x in range(x0, x0 + 130):
                sheet.putpixel((x, y), (45, 25, 35))
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    b64_png = base64.b64encode(buf.getvalue()).decode("ascii")

    calls = 0

    def _gemini_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}]
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_gemini_handler)) as client:
        res = await ensure_character_sprites(
            "Itachi Uchiha",
            "Naruto",
            api_key="test-key",
            sprites_dir=tmp_path,
            http_client=client,
        )
        assert res.has_both and calls == 2
        assert res.action_path is not None and res.action_path.is_file()
        assert res.voice_path is not None and res.voice_path.is_file()

        # Second call hits disk cache (zero extra API calls)
        res2 = await ensure_character_sprites(
            "Itachi Uchiha",
            "Naruto",
            api_key="test-key",
            sprites_dir=tmp_path,
            http_client=client,
        )
        assert res2.has_both and calls == 2
