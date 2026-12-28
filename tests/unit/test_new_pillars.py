"""Unit tests for the new /studio pillars: 'Attentes 2027' & '1 Actu en 30s'."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from bot.handlers.studio import build_studio_actions_keyboard, build_studio_category_keyboard
from bot.models.slide import Category
from bot.services.actu_30s import (
    Actu30Candidate,
    _build_actu30_ffmpeg_cmd,
    build_4beat_segments,
    compute_beat_durations,
    render_beat_overlays,
)
from bot.services.expected_2027 import (
    Expected2027Renderer,
    ExpectedAnime,
    _compact_title_fallback,
    _format_date_label,
    _format_type_label,
    fetch_expected_2027,
)
from bot.services.trailer_extractor import (
    FrameScore,
    is_valid_youtube_id,
    select_best_timestamps,
)
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def _solid_png(color: tuple[int, int, int], size: tuple[int, int] = (460, 650)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_format_date_label_official_vs_announced() -> None:
    assert _format_date_label({"year": 2027, "month": 10, "day": 12}, "FALL", 2027) == ("12 OCT. 2027", True)
    assert _format_date_label({"year": 2027}, "WINTER", 2027) == ("HIVER 2027", False)
    assert _format_date_label({"year": 2027, "month": 4}, None, 2027) == ("AVR. 2027", False)
    assert _format_date_label({}, None, 2027) == ("2027", False)


def test_expected_2027_renderer_outputs_1080x1920_pack(tmp_path: Path) -> None:
    assert _format_type_label("TV") == "ANIME"
    assert _format_type_label("ONA") == "ANIME"
    assert _format_type_label("MOVIE") == "FILM"
    assert (
        _compact_title_fallback("MASHLE: MAGIC AND MUSCLES The Tri-Magicathlon Divine Visionary Final Exam Arc")
        == "MASHLE Final Exam Arc"
    )
    assert _compact_title_fallback("Sousou no Frieren 3rd Season") == "Frieren Saison 3"
    assert _compact_title_fallback("DAN DA DAN Season 3") == "DAN DA DAN Saison 3"

    items = [
        ExpectedAnime(
            rank=i,
            title=f"Anime Test {i}",
            pitch_fr="Une suite monumentale attendue par des millions de fans.",
            format_label="ANIME" if i % 2 else "FILM",
            date_label="OCT. 2027" if i == 1 else "2027",
            is_official=(i == 1),
            studio="MAPPA",
            has_trailer=(i <= 2),
            source_url="https://anilist.co/anime/1",
            image_bytes=_solid_png((40 * i, 20, 80)),
        )
        for i in (5, 4, 3, 2, 1)
    ]
    renderer = Expected2027Renderer(media_dir=tmp_path)
    cover_path, item_paths = renderer.render_pack_to_files(items, year=2027)
    outro_path = renderer.render_outro_to_file(items, year=2027)

    assert Path(cover_path).is_file()
    assert len(item_paths) == 5
    assert Path(outro_path).is_file()
    for path_str in [cover_path, *item_paths, outro_path]:
        with Image.open(path_str) as im:
            assert im.size == (1080, 1920)


async def test_fetch_expected_2027_countdown_order_and_anime_label() -> None:
    from unittest.mock import AsyncMock, patch

    import httpx

    fake_media = [
        {
            "title": {"english": f"Show {i}", "romaji": f"Show {i}"},
            "format": "MOVIE" if i == 2 else "TV",
            "season": "SPRING",
            "seasonYear": 2027,
            "startDate": {"year": 2027, "month": 4, "day": None},
            "description": "Synopsis test.",
            "siteUrl": f"https://anilist.co/anime/{i}",
            "studios": {"nodes": [{"name": "MAPPA"}]},
            "trailer": {"id": "abc", "site": "youtube"},
            "coverImage": {"extraLarge": f"https://example.com/{i}.jpg"},
        }
        for i in range(1, 6)
    ]
    req = httpx.Request("POST", "https://graphql.anilist.co")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(200, json={"data": {"Page": {"media": fake_media}}}, request=req)

    fake_png = _solid_png((80, 30, 30))
    mock_dl = AsyncMock(spec=httpx.AsyncClient)
    mock_dl.get.return_value = httpx.Response(200, content=fake_png, request=httpx.Request("GET", "https://example.com/1.jpg"))

    with (
        patch("bot.services.expected_2027.fetch_kitsu_poster_url", new=AsyncMock(return_value=None)),
        patch("bot.services.expected_2027.enhance_image_bytes", new=AsyncMock(return_value=(fake_png, False))),
        patch("bot.services.expected_2027.httpx.AsyncClient") as mock_cls,
    ):
        mock_cls.return_value.__aenter__.return_value = mock_dl
        results = await fetch_expected_2027(year=2027, limit=5, http_client=mock_http)

    assert [r.rank for r in results] == [5, 4, 3, 2, 1]
    assert [r.format_label for r in results] == ["ANIME", "ANIME", "ANIME", "FILM", "ANIME"]


def test_actu30_beat_durations_exact_and_scaled() -> None:
    assert compute_beat_durations(30.0) == (3.0, 17.0, 6.0, 4.0)
    b = compute_beat_durations(28.5)
    assert b[0] == 3.0 and b[2] == 6.0 and b[3] == 4.0
    assert abs(sum(b) - 28.5) < 1e-6
    short = compute_beat_durations(12.0)
    assert all(x > 0 for x in short)
    assert abs(sum(short) - 12.0) < 1e-3


def test_actu30_overlays_are_1080x1920_rgba() -> None:
    item = Actu30Candidate(
        title="Chainsaw Man Season 2",
        format_label="SÉRIE TV",
        date_label="OCT. 2027",
        is_official=True,
        studio="MAPPA",
        has_trailer=True,
        description="Suite attendue.",
        source_url="https://anilist.co/anime/1",
        cover_url="https://example.com/c.jpg",
    )
    overlays = render_beat_overlays(item)
    assert len(overlays) == 4
    for raw in overlays:
        with Image.open(io.BytesIO(raw)) as im:
            assert im.size == (1080, 1920)
            assert im.mode == "RGBA"


def test_actu30_segments_and_ffmpeg_cmd_mute_clips(tmp_path: Path) -> None:
    imgs = [tmp_path / f"v{i}.png" for i in range(4)]
    ovs = (tmp_path / "o1.png", tmp_path / "o2.png", tmp_path / "o3.png", tmp_path / "o4.png")
    clip = tmp_path / "trailer.mp4"
    clip.write_bytes(b"mp4")
    segments, body_count = build_4beat_segments(
        total_duration_s=30.0,
        image_paths=imgs,
        overlay_paths=ovs,
        anime_clips=[clip],
    )
    assert body_count == 5
    assert len(segments) == 8  # 1 hook + 5 body + 1 why + 1 cta
    assert segments[0].beat == 1 and segments[0].duration_s == 3.0
    assert segments[1].asset_path == clip
    assert segments[-1].beat == 4 and segments[-1].duration_s == 4.0

    music = tmp_path / "musique_1.mp3"
    music.write_bytes(b"mp3")
    cmd = _build_actu30_ffmpeg_cmd(
        "ffmpeg",
        segments,
        tmp_path / "voice.mp3",
        tmp_path / "cap.ass",
        tmp_path / "out.mp4",
        duration_s=30.0,
        music_path=music,
    )
    joined = " ".join(cmd)
    assert "zoompan=" in joined
    assert "overlay=" in joined
    assert "ass=" in joined
    assert "amix=" in joined and "normalize=0" in joined
    assert "afade=" in joined
    # Only the voice input (idx 16) and BGM input (idx 17) are mapped to audio — clip audio is muted
    assert "[2:a]" not in joined and "[4:a]" not in joined


def test_studio_menu_has_only_four_pillars_and_valid_callbacks() -> None:
    markup = build_studio_category_keyboard()
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert cbs == ["s:month", "s:trib", "s:2027", "s:actu30", "s:dilemma", "s:trial"]
    for cb in cbs + [f"s:a30ok:{i}" for i in range(6)]:
        assert len(cb.encode("utf-8")) <= CALLBACK_MAX_BYTES
    for row in build_studio_actions_keyboard(Category.TOP_MOIS).inline_keyboard:
        for btn in row:
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= CALLBACK_MAX_BYTES


def test_trailer_extractor_id_validation_and_best_moment_selection() -> None:
    assert is_valid_youtube_id("dQw4w9WgXcQ") is True
    assert is_valid_youtube_id("short") is False
    assert is_valid_youtube_id("bad;rm -rf /") is False

    scores = [
        # Near-black logo intro -> MUST be rejected
        FrameScore(timestamp_s=2.0, motion=90.0, saturation=10.0, detail=5.0, luma=8.0),
        # Near-white flash frame -> MUST be rejected
        FrameScore(timestamp_s=6.0, motion=80.0, saturation=5.0, detail=10.0, luma=248.0),
        # High-energy valid scenes spaced apart
        FrameScore(timestamp_s=10.0, motion=45.0, saturation=140.0, detail=65.0, luma=110.0),
        FrameScore(timestamp_s=11.0, motion=42.0, saturation=138.0, detail=62.0, luma=112.0),  # too close to 10.0
        FrameScore(timestamp_s=22.0, motion=60.0, saturation=155.0, detail=70.0, luma=125.0),
        FrameScore(timestamp_s=35.0, motion=50.0, saturation=120.0, detail=60.0, luma=105.0),
        FrameScore(timestamp_s=48.0, motion=55.0, saturation=165.0, detail=72.0, luma=118.0),
        FrameScore(timestamp_s=60.0, motion=48.0, saturation=130.0, detail=64.0, luma=115.0),
    ]
    picked = select_best_timestamps(scores, count=5, min_gap_s=4.2)
    assert picked == [10.0, 22.0, 35.0, 48.0, 60.0]


def test_build_4beat_segments_dedicates_beat2_to_trailer_clips(tmp_path: Path) -> None:
    imgs = [tmp_path / "cover.png", tmp_path / "banner.png"]
    ovs = (tmp_path / "o1.png", tmp_path / "o2.png", tmp_path / "o3.png", tmp_path / "o4.png")
    clips = [tmp_path / f"shot_{i}.mp4" for i in range(5)]
    segments, body_count = build_4beat_segments(
        total_duration_s=30.0,
        image_paths=imgs,
        overlay_paths=ovs,
        anime_clips=clips,
    )
    assert body_count == 5
    beat2_assets = [s.asset_path for s in segments if s.beat == 2]
    assert beat2_assets == clips


def test_build_4beat_segments_continuous_trailer_cover_and_outro(tmp_path: Path) -> None:
    cover = tmp_path / "cover.png"
    ovs = (tmp_path / "o1.png", tmp_path / "o2.png", tmp_path / "o3.png", tmp_path / "o4.png")
    trailer = tmp_path / "full_muted.mp4"
    trailer.write_bytes(b"mp4")
    segments, body_count = build_4beat_segments(
        total_duration_s=30.0,
        image_paths=[cover],
        overlay_paths=ovs,
        full_trailer_path=trailer,
    )
    assert body_count == 1
    assert len(segments) == 3
    assert segments[0].beat == 1 and segments[0].duration_s == 3.0 and segments[0].asset_path == cover
    assert segments[1].beat == 2 and segments[1].duration_s == 23.0 and segments[1].asset_path == trailer
    assert segments[1].second_overlay_path == ovs[2] and segments[1].second_overlay_at_s == 17.0
    assert segments[2].beat == 4 and segments[2].duration_s == 4.0 and segments[2].asset_path == cover

    cmd = _build_actu30_ffmpeg_cmd(
        "ffmpeg",
        segments,
        tmp_path / "voice.mp3",
        tmp_path / "cap.ass",
        tmp_path / "out.mp4",
        duration_s=30.0,
    )
    joined = " ".join(cmd)
    assert "enable='lt(t,17.000)'" in joined
    assert "enable='gte(t,17.000)'" in joined
    assert "[2:a]" not in joined


def test_music_sync_snap_and_xfade_offset_cmd(tmp_path: Path) -> None:
    from bot.services.music_sync import snap_to_beat

    assert snap_to_beat(3.0, 0.5455, min_s=2.4, max_s=4.2) == 2.728
    assert snap_to_beat(4.0, 0.5455, min_s=3.4, max_s=4.8) == 3.818

    cover = tmp_path / "cover.png"
    ovs = (tmp_path / "o1.png", tmp_path / "o2.png", tmp_path / "o3.png", tmp_path / "o4.png")
    trailer = tmp_path / "full_muted.mp4"
    trailer.write_bytes(b"mp4")
    segments, _ = build_4beat_segments(
        total_duration_s=30.0,
        image_paths=[cover],
        overlay_paths=ovs,
        full_trailer_path=trailer,
        opening_s=3.0,
        closing_s=3.818,
    )
    assert segments[0].duration_s == 3.0
    assert segments[-1].duration_s == 3.818
    music = tmp_path / "musique_1.mp3"
    music.write_bytes(b"mp3")
    cmd = _build_actu30_ffmpeg_cmd(
        "ffmpeg",
        segments,
        tmp_path / "voice.mp3",
        tmp_path / "cap.ass",
        tmp_path / "out.mp4",
        duration_s=30.0,
        music_path=music,
        music_start_s=30.54,
        transition_s=0.45,
    )
    joined = " ".join(cmd)
    assert "xfade=transition=smoothleft:duration=0.450:offset=3.000" in joined
    assert "xfade=transition=fadeblack:duration=0.450:offset=26.182" in joined
    assert "-ss 30.54" in joined


async def test_search_announcements_prioritizes_upcoming_and_callback_sizes() -> None:
    from unittest.mock import AsyncMock

    import httpx

    from bot.handlers.studio_formats import _build_actu30_list_markup
    from bot.services.actu_30s import search_announcements

    fake_media = [
        {
            "title": {"english": "The Apothecary Diaries", "romaji": "Kusuriya no Hitorigoto"},
            "status": "FINISHED",
            "format": "TV",
            "season": "FALL",
            "seasonYear": 2023,
            "startDate": {"year": 2023, "month": 10, "day": 22},
            "description": "Season 1.",
            "siteUrl": "https://anilist.co/anime/1",
            "studios": {"nodes": [{"name": "OLM"}]},
            "trailer": {"id": "aaaaaaaaaaa", "site": "youtube"},
            "coverImage": {"extraLarge": "https://example.com/1.jpg"},
        },
        {
            "title": {"english": "The Apothecary Diaries Season 3 Cour 2", "romaji": "Kusuriya S3 C2"},
            "status": "NOT_YET_RELEASED",
            "format": "TV",
            "season": "SPRING",
            "seasonYear": 2027,
            "startDate": {"year": 2027, "month": 4, "day": 2},
            "description": "Season 3 Cour 2.",
            "siteUrl": "https://anilist.co/anime/2",
            "studios": {"nodes": [{"name": "OLM"}]},
            "trailer": {"id": "xz4oxoJD0JQ", "site": "youtube"},
            "coverImage": {"extraLarge": "https://example.com/2.jpg"},
        },
    ]
    req = httpx.Request("POST", "https://graphql.anilist.co")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(200, json={"data": {"Page": {"media": fake_media}}}, request=req)
    results = await search_announcements("Apothecary Diaries", limit=5, http_client=mock_http)
    assert [r.title for r in results] == [
        "The Apothecary Diaries Season 3 Cour 2",
        "The Apothecary Diaries",
    ]
    assert results[0].trailer_id == "xz4oxoJD0JQ"
    markup = _build_actu30_list_markup(results)
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert "s:a30search" in cbs
    assert all(len(cb.encode("utf-8")) <= CALLBACK_MAX_BYTES for cb in cbs)


def test_list_background_music_and_music_picker_callbacks(tmp_path: Path) -> None:
    from bot.handlers.studio_formats import _build_actu30_music_markup
    from bot.services.narrated_video import list_background_music

    songs = tmp_path / "songs"
    songs.mkdir()
    (songs / "musique_2.mp3").write_bytes(b"mp3")
    (songs / "musique_1.mp3").write_bytes(b"mp3")
    (songs / "ignore.txt").write_text("nope", encoding="utf-8")

    tracks = list_background_music(songs_dir=songs, fallback_dir=tmp_path / "none")
    assert [t.name for t in tracks] == ["musique_1.mp3", "musique_2.mp3"]

    markup = _build_actu30_music_markup(19, tracks)
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert cbs == ["s:a30m:19:0", "s:a30m:19:1", "s:a30m:19:r", "s:actu30"]
    assert all(len(cb.encode("utf-8")) <= CALLBACK_MAX_BYTES for cb in cbs)


async def test_write_actu30_script_retries_short_output_and_keeps_outro(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from bot.services.actu_30s import write_actu30_script

    openers_file = tmp_path / "openers.json"
    item = Actu30Candidate(
        title="The Apothecary Diaries Season 3 Cour 2",
        format_label="ANIME",
        date_label="02 AVR. 2027",
        is_official=True,
        studio="OLM",
        has_trailer=True,
        description="Suite des enquêtes de Maomao au palais impérial.",
        source_url="https://anilist.co/anime/1",
        cover_url="https://example.com/c.jpg",
    )
    short_draft = "C'est officiel ! Maomao revient le 2 avril 2027 pour la suite des mystères du palais."
    full_draft = (
        "Maomao n'en a pas fini avec les secrets du palais : la suite de la saison 3 des Carnets "
        "de l'Apothicaire vient d'être confirmée pour le 2 avril 2027. On va pouvoir se replonger "
        "dans les intrigues politiques, les complots silencieux et les enquêtes redoutables au cœur "
        "de la cour impériale, avec une tension qui monte encore d'un cran entre les différents clans. "
        "Jinshi et Maomao vont devoir démêler des affaires encore plus complexes où chaque détail compte "
        "vraiment. Perso, je suis super impatiente de retrouver leur duo et cette ambiance unique à l'écran."
    )
    fake_gen = AsyncMock()
    fake_gen._text_model = "gemini-test"
    fake_gen._post_json.side_effect = [
        {"candidates": [{"content": {"parts": [{"text": short_draft}]}}]},
        {"candidates": [{"content": {"parts": [{"text": full_draft}]}}]},
    ]
    out = await write_actu30_script(item, fake_gen, openers_path=openers_file)
    assert fake_gen._post_json.await_count == 2
    assert "Maomao n'en a pas fini" in out
    assert "elle vous donne envie ?" in out
    assert "abonnez-vous pour ne pas rater la suite !" in out
    fb = await write_actu30_script(item, None, openers_path=openers_file)
    assert "OLM" not in fb
    assert "partie 2 de la saison 3" in fb.lower()
    assert "elle vous donne envie ?" in fb
    sent_payload = fake_gen._post_json.call_args_list[0].args[1]
    sent_prompt = sent_payload["contents"][0]["parts"][0]["text"]
    assert "la partie 2 de la saison 3" in sent_prompt

    # Cryptic Japanese arc subtitles (e.g. Jujutsu Kaisen: Shimetsu Kaiyuu - Kouhen) -> clear FR label!
    jjk = Actu30Candidate(
        title="Jujutsu Kaisen: Shimetsu Kaiyuu - Kouhen",
        format_label="ANIME",
        date_label="AUTOMNE 2027",
        is_official=False,
        studio="MAPPA",
        has_trailer=True,
        description="Suite de la saison 3 de Jujutsu Kaisen.",
        source_url="https://anilist.co/anime/2",
        cover_url="https://example.com/jjk.jpg",
    )
    jjk_fb = await write_actu30_script(jjk, None, openers_path=openers_file)
    assert "partie 2 de la saison 3" in jjk_fb.lower()
    assert "shimetsu" not in jjk_fb.lower() and "kouhen" not in jjk_fb.lower()

    sekiro = Actu30Candidate(
        title="Sekiro: No Defeat",
        format_label="ANIME",
        date_label="06 JANV. 2027",
        is_official=True,
        studio="Qzil.la",
        has_trailer=True,
        description="Adaptation anime du jeu d'action samouraï.",
        source_url="https://anilist.co/anime/197620",
        cover_url="https://example.com/s.jpg",
    )
    sekiro_fb = await write_actu30_script(sekiro, None, openers_path=openers_file)
    assert "no defeat" not in sekiro_fb.lower()
    assert "sekiro" in sekiro_fb.lower() and "anime" in sekiro_fb.lower()
    assert "[" not in sekiro_fb and "]" not in sekiro_fb
    assert "elle vous donne envie ?" in sekiro_fb
    assert sekiro_fb != fb
    assert "[" not in out and "]" not in out

    # Next Gemini call receives recent openers blacklist so videos never sound like duplicates
    fake_gen._post_json.reset_mock()
    fake_gen._post_json.side_effect = None
    fake_gen._post_json.return_value = {"candidates": [{"content": {"parts": [{"text": full_draft}]}}]}
    await write_actu30_script(sekiro, fake_gen, openers_path=openers_file)
    next_prompt = fake_gen._post_json.call_args.args[1]["contents"][0]["parts"][0]["text"]
    assert "OUVERTURES DÉJÀ UTILISÉES" in next_prompt
    assert "Maomao n'en a pas fini" in next_prompt


async def test_film_and_no_english_words_in_spoken_script(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from bot.services.actu_30s import _scrub_english_for_french_tts, _spoken_anime_title, write_actu30_script

    openers_file = tmp_path / "openers.json"
    assert _spoken_anime_title("THE ONE PIECE") == "ONE PIECE"
    assert _spoken_anime_title("ONE PIECE FILM: GOD VALLEY") == "ONE PIECE GOD VALLEY"
    assert _spoken_anime_title("Chainsaw Man: Shikaku-hen") == "Chainsaw Man"
    assert _spoken_anime_title("Dandadan Movie") == "Dandadan"
    scrubbed = _scrub_english_for_french_tts("Gros scoop ! Marquez bien : un remake movie de The One Piece avec un trailer de hype !")
    assert "scoop" not in scrubbed.lower()
    assert "grande nouvelle" in scrubbed.lower()
    assert "movie" not in scrubbed.lower()
    assert "marquez" not in scrubbed.lower()
    assert "retenez bien" in scrubbed.lower()
    fem_check = _scrub_english_for_french_tts("Perso, je suis trop impatient et je suis bluffé, mais Luffy est prêt !")
    assert "je suis trop impatiente" in fem_check
    assert "je suis bluffée" in fem_check
    assert "Luffy est prêt" in fem_check
    assert _scrub_english_for_french_tts("Le film Naruto x Ninku arrive") == "Le film Naruto ixe Ninku arrive"
    assert _scrub_english_for_french_tts("Naruto × Ninku arrive") == "Naruto ixe Ninku arrive"
    assert _scrub_english_for_french_tts("Hunter x Hunter revient") == "Hunter Hunter revient"
    from bot.services.elevenlabs_client import WordTimestamp
    from bot.services.subtitle_builder import build_tiktok_ass

    ass_x = build_tiktok_ass(
        [WordTimestamp("Naruto", 0.0, 0.4), WordTimestamp("ixe", 0.4, 0.7), WordTimestamp("Ninku", 0.7, 1.1)]
    )
    assert "IXE" not in ass_x and "X" in ass_x
    assert "remake" not in scrubbed.lower()
    assert "trailer" not in scrubbed.lower()
    assert "hype" not in scrubbed.lower()
    assert "the one piece" not in scrubbed.lower()
    assert "une nouvelle version" in scrubbed.lower()
    assert "une bande-annonce" in scrubbed.lower()

    op_film = Actu30Candidate(
        title="ONE PIECE FILM: GOD VALLEY",
        format_label="FILM",
        date_label="06 AOÛT 2027",
        is_official=True,
        studio="Toei Animation",
        has_trailer=True,
        description="Nouveau film One Piece.",
        source_url="https://anilist.co/anime/215855",
        cover_url="https://example.com/op.jpg",
    )
    fb_film = await write_actu30_script(op_film, None, openers_path=openers_file)
    assert "film" in fb_film.lower() and "one piece" in fb_film.lower()

    fake_gen = AsyncMock()
    fake_gen._text_model = "gemini-test"
    fake_gen._post_json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": (
                                "Cap sur le grand écran ! Enfin un nouveau movie de The One Piece avec un trailer énorme "
                                "confirmé pour le 6 août 2027 : Luffy reprend la mer pour nous faire revivre "
                                "l'épopée mythique depuis East Blue avec une intensité folle, des combats "
                                "mémorables et une aventure qui promet de retourner tous les fans dès la sortie "
                                "en salle. Alors, cette annonce, elle vous donne envie ? "
                                "Dites-le en commentaire, et abonnez-vous pour ne pas rater la suite !"
                            )
                        }
                    ]
                }
            }
        ]
    }
    cleaned = await write_actu30_script(op_film, fake_gen, openers_path=openers_file)
    assert cleaned.startswith("Cap sur le grand écran !")
    assert "movie" not in cleaned.lower()
    assert "trailer" not in cleaned.lower()
    assert "the one piece" not in cleaned.lower()
    assert "film" in cleaned.lower() and "bande-annonce" in cleaned.lower()


async def test_dragon_ball_kakumei_curated_in_search_and_hot_list(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    import httpx

    from bot.services.actu_30s import fetch_hot_announcements, search_announcements, write_actu30_script

    req = httpx.Request("POST", "https://graphql.anilist.co")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(200, json={"data": {"Page": {"media": []}}}, request=req)

    # Works even with the user's "kukumei" spelling
    found = await search_announcements("dragon ball kukumei", limit=5, http_client=mock_http)
    assert found and found[0].title == "Dragon Ball Kakumei: Sang Azur"
    assert found[0].trailer_id == "sjFHWdlbO-s"
    assert found[0].is_official is False and found[0].format_label == "FAN-ANIME"

    hot = await fetch_hot_announcements(limit=5, http_client=mock_http)
    assert any(c.title == "Dragon Ball Kakumei: Sang Azur" for c in hot)

    fb = await write_actu30_script(found[0], None, openers_path=tmp_path / "openers.json")
    assert "fan-anime" in fb.lower()
    assert "sang azur" not in fb.lower()
    assert "[" not in fb and "]" not in fb


def test_longer_trailer_picker_and_no_loop_on_short_trailer(tmp_path: Path) -> None:
    from bot.services.trailer_extractor import pick_longer_trailer_candidate

    rows = [
        ("xz4oxoJD0JQ", 15.0, "TOHO animation", "The Apothecary Diaries Season 3 Official Teaser"),  # excluded
        ("1Xr9qWRKAmc", 16.0, "TOHO animation", "The Apothecary Diaries Season 3 Official Teaser"),  # too short
        ("zzzzzzzzzzz", 180.0, "Random Fan", "The Apothecary Diaries Season 3 Reaction Review"),  # rejected
        ("Jrl-i_uw3fQ", 109.0, "Crunchyroll India", "The Apothecary Diaries Season 3 | OFFICIAL TRAILER"),  # burnt subs rejected
        ("4yoAbcCKMzQ", 161.0, "TOHO animation", "The Apothecary Diaries Movie Official Final Trailer"),  # movie penalized
        ("oyHqh8ue4zw", 100.0, "TOHO animation チャンネル", "TVアニメ『薬屋のひとりごと』本PV"),  # season 1 PV
        ("9rProUQlD-I", 105.0, "TOHO animation チャンネル", "TVアニメ『薬屋のひとりごと』第3期 本PV"),  # season 3 match!
    ]
    assert (
        pick_longer_trailer_candidate(
            rows,
            "The Apothecary Diaries Season 3",
            native_title="薬屋のひとりごと 第3期 第2クール",
            exclude_id="xz4oxoJD0JQ",
        )
        == "9rProUQlD-I"
    )
    # Global / English-subtitled uploads (e.g. CyberAgent ANIME Global) MUST be rejected in favor of raw JP PV
    kg_rows = [
        ("WKxTx5WL7nA", 60.0, "CyberAgent ANIME Global", "KAGURABACHI｜Official First Trailer"),
        ("h3oz5l1aq2I", 71.0, "Crunchyroll", "Kagurabachi | Official Trailer | Crunchyroll"),
        ("MF_lIdbXEMc", 61.0, "SHOCHIKU animeチャンネル【公式】", "TVアニメ『カグラバチ』第1弾PV"),
    ]
    assert (
        pick_longer_trailer_candidate(kg_rows, "Kagurabachi", native_title="カグラバチ")
        == "MF_lIdbXEMc"
    )
    # Third-party repost (TrailerWorlds TV) must lose to official TOHO animation channel
    ap_rows = [
        ("OlTw7f-nTQg", 104.0, "TrailerWorlds TV", "The Apothecary Diaries | Official Trailer | TVアニメ『薬屋のひとりごと』第3期 本PV"),
        ("9rProUQlD-I", 105.0, "TOHO animation チャンネル", "TVアニメ『薬屋のひとりごと』第3期 本PV"),
    ]
    assert (
        pick_longer_trailer_candidate(ap_rows, "The Apothecary Diaries Season 3", native_title="薬屋のひとりごと 第3期")
        == "9rProUQlD-I"
    )

    # Short 15s trailer on 28s video (body=21s): pre-outro still is strictly <= 3.0s
    # and the trailer fills all remaining body time (looping seamlessly only when needed).
    cover = tmp_path / "cover.png"
    vis1 = tmp_path / "banner.png"
    vis2 = tmp_path / "char.png"
    ovs = (tmp_path / "o1.png", tmp_path / "o2.png", tmp_path / "o3.png", tmp_path / "o4.png")
    trailer = tmp_path / "teaser15.mp4"
    trailer.write_bytes(b"mp4")
    segs, _ = build_4beat_segments(
        total_duration_s=28.0,
        image_paths=[cover, vis1, vis2],
        overlay_paths=ovs,
        full_trailer_path=trailer,
        trailer_duration_s=15.0,
        opening_s=3.0,
        closing_s=4.0,
    )
    tr_seg = next(s for s in segs if s.asset_path == trailer)
    fill_segs = [s for s in segs if s.beat == 3]
    assert len(fill_segs) == 1
    assert fill_segs[0].duration_s == 3.0
    assert tr_seg.duration_s == 18.0
    assert tr_seg.loop_clip is True
    assert abs(sum(s.duration_s for s in segs) - 28.0) < 1e-6
    cmd = _build_actu30_ffmpeg_cmd("ffmpeg", segs, tmp_path / "v.mp3", tmp_path / "c.ass", tmp_path / "o.mp4", duration_s=28.0)
    assert "-stream_loop" in cmd

    # Real Naruto x Ninku case (33.3s video, 15.0s clean reel): still stays capped at 3.0s, NOT 11.9s!
    naruto_segs, _ = build_4beat_segments(
        total_duration_s=33.3,
        image_paths=[cover, vis1],
        overlay_paths=ovs,
        full_trailer_path=trailer,
        trailer_duration_s=15.0,
        opening_s=3.0,
        closing_s=4.0,
    )
    n_tr = next(s for s in naruto_segs if s.asset_path == trailer)
    n_fill = [s for s in naruto_segs if s.beat == 3]
    assert len(n_fill) == 1 and n_fill[0].duration_s == 3.0
    assert abs(n_tr.duration_s - 23.3) < 1e-6 and n_tr.loop_clip is True
    assert abs(sum(s.duration_s for s in naruto_segs) - 33.3) < 1e-6

    # When gap is <= 3.0s (20s trailer on 21s body), NO looping occurs and still fills exact 1.6s remainder.
    segs_noloop, _ = build_4beat_segments(
        total_duration_s=28.0,
        image_paths=[cover, vis1],
        overlay_paths=ovs,
        full_trailer_path=trailer,
        trailer_duration_s=20.0,
        opening_s=3.0,
        closing_s=4.0,
    )
    nl_tr = next(s for s in segs_noloop if s.asset_path == trailer)
    nl_fill = [s for s in segs_noloop if s.beat == 3]
    assert len(nl_fill) == 1 and abs(nl_fill[0].duration_s - 1.6) < 1e-6
    assert abs(nl_tr.duration_s - 19.4) < 1e-6 and nl_tr.loop_clip is False
    cmd_noloop = _build_actu30_ffmpeg_cmd(
        "ffmpeg", segs_noloop, tmp_path / "v.mp3", tmp_path / "c.ass", tmp_path / "o.mp4", duration_s=28.0
    )
    assert "-stream_loop" not in cmd_noloop


def test_cleanup_old_videos_respects_retention_and_keeps_recent(tmp_path: Path) -> None:
    import os

    from bot.services.cleanup import cleanup_old_videos

    now = 1_800_000_000.0
    vdir = tmp_path / "videos"
    vdir.mkdir()
    # 5 old MP4s (72h old) -> keeps 3 newest, removes 2 oldest
    for i in range(5):
        p = vdir / f"v_{i}.mp4"
        p.write_bytes(b"mp4")
        t = now - (72 * 3600) + i * 60
        os.utime(p, (t, t))
    # 1 stale cache dir (10 days old) + 1 fresh cache dir (1 day old)
    stale_c = vdir / "trailer_cache" / "old_id"
    fresh_c = vdir / "trailer_cache" / "new_id"
    stale_c.mkdir(parents=True)
    fresh_c.mkdir(parents=True)
    sf = stale_c / "full_muted.mp4"
    ff = fresh_c / "full_muted.mp4"
    sf.write_bytes(b"old")
    ff.write_bytes(b"new")
    os.utime(sf, (now - 10 * 86400, now - 10 * 86400))
    os.utime(ff, (now - 1 * 86400, now - 1 * 86400))

    dv, dc = cleanup_old_videos(vdir, video_max_age_hours=48.0, cache_max_age_days=7.0, keep_recent_videos=3, now_ts=now)
    assert (dv, dc) == (2, 1)
    assert sorted(p.name for p in vdir.glob("*.mp4")) == ["v_2.mp4", "v_3.mp4", "v_4.mp4"]
    assert not stale_c.exists() and fresh_c.exists()


def test_monthly_picker_keyboard_shows_current_and_next_three_months() -> None:
    from datetime import date

    from bot.handlers.studio import build_monthly_picker_keyboard

    markup = build_monthly_picker_keyboard(today=date(2026, 12, 26))
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data]
    assert cbs == ["s:mg:2026:12", "s:mg:2027:1", "s:mg:2027:2", "s:mg:2027:3", "s:menu"]
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert labels[:4] == ["• Décembre 2026 (actuel)", "Janvier 2027", "Février 2027", "Mars 2027"]
    assert all(len(cb.encode("utf-8")) <= CALLBACK_MAX_BYTES for cb in cbs)


def test_select_clean_windows_skips_black_white_and_text_cards() -> None:
    from bot.services.trailer_extractor import CleanFrameScore, select_clean_windows

    scores = [
        # Intro text card (desaturated + sharp white edges) -> skip!
        CleanFrameScore(0.0, motion=15.0, saturation=18.0, detail=40.0, luma=90.0, text_edge_ratio=0.055),
        CleanFrameScore(1.0, motion=15.0, saturation=18.0, detail=40.0, luma=90.0, text_edge_ratio=0.055),
        CleanFrameScore(2.0, motion=15.0, saturation=18.0, detail=40.0, luma=90.0, text_edge_ratio=0.055),
        # Clean colorful anime window 1 (t=3..5s)
        CleanFrameScore(3.0, motion=45.0, saturation=95.0, detail=55.0, luma=115.0, text_edge_ratio=0.002),
        CleanFrameScore(4.0, motion=48.0, saturation=105.0, detail=58.0, luma=120.0, text_edge_ratio=0.003),
        CleanFrameScore(5.0, motion=42.0, saturation=98.0, detail=52.0, luma=110.0, text_edge_ratio=0.001),
        # Black screen fade (t=6..8s) -> skip!
        CleanFrameScore(6.0, motion=5.0, saturation=10.0, detail=8.0, luma=10.0, text_edge_ratio=0.0),
        CleanFrameScore(7.0, motion=5.0, saturation=10.0, detail=8.0, luma=10.0, text_edge_ratio=0.0),
        CleanFrameScore(8.0, motion=5.0, saturation=10.0, detail=8.0, luma=10.0, text_edge_ratio=0.0),
        # Clean colorful anime window 2 (t=9..11s)
        CleanFrameScore(9.0, motion=55.0, saturation=110.0, detail=62.0, luma=125.0, text_edge_ratio=0.004),
        CleanFrameScore(10.0, motion=52.0, saturation=108.0, detail=60.0, luma=118.0, text_edge_ratio=0.002),
        CleanFrameScore(11.0, motion=50.0, saturation=100.0, detail=58.0, luma=112.0, text_edge_ratio=0.002),
    ]
    picked = select_clean_windows(scores, window_s=3, target_windows=2)
    assert picked == [(3.0, 3.0), (9.0, 3.0)]
