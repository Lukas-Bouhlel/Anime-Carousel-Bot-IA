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


async def test_fallback_dilemmas_are_balanced_and_original(tmp_path: Path) -> None:
    from bot.services.dilemma_video import _ENGAGEMENT_HOOK_DILEMMAS, pick_engagement_hook

    state_p = tmp_path / "hooks.json"
    with patch("bot.services.dilemma_video._DILEMMA_HOOK_STATE_PATH", state_p):
        items = await generate_dilemmas(None)
        assert len(items) == 5
        # Viral hook sits cleanly in 3rd position (index 2 of 5)
        assert items[2].difficulty in {"partage", "abonne", "enregistre"}
        # Non-hook slots are sorted hardest -> easiest (slot 1 strictly impossible!)
        assert items[0].difficulty == "impossible"
        assert items[0].percentage <= items[1].percentage <= items[3].percentage <= items[4].percentage
        diffs = {d.difficulty for d in items}
        assert {"facile", "equilibre", "impossible", "oui_non"}.issubset(diffs)
        joined = " ".join(f"{d.benefit_text} {d.downside_text}" for d in items).lower()
        # Must NOT recycle the user's banned reference examples
        assert "one for all" not in joined
        assert "lampe goku" not in joined
        assert "all might" not in joined

        # Rotation never repeats the previous hook back-to-back
        next_hook = pick_engagement_hook(state_path=state_p)
        assert (next_hook.benefit_text, next_hook.downside_text) != (items[2].benefit_text, items[2].downside_text)
        rot_p = tmp_path / "rot_hooks.json"
        seen = [pick_engagement_hook(state_path=rot_p) for _ in range(len(_ENGAGEMENT_HOOK_DILEMMAS))]
        assert len({(h.benefit_text, h.downside_text) for h in seen}) == len(_ENGAGEMENT_HOOK_DILEMMAS)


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


def test_character_matching_and_voice_synced_dilemma_ass() -> None:
    from bot.services.dilemma_video import _character_matches_candidate, build_dilemma_ass
    from bot.services.elevenlabs_client import WordTimestamp

    # Reject Spider-Man result for Muzan!
    assert _character_matches_candidate("Muzan", "https://fightersgeneration.com/spiderman-vs-ry.gif", "spiderman vs") is False
    assert _character_matches_candidate("Muzan", "https://media.tenor.com/abc/muzan-demon-slayer.gif", "Muzan Kibutsuji") is True
    assert _character_matches_candidate("L Lawliet", "https://media.tenor.com/xyz/l-death-note.gif", "L Death Note") is True
    assert _character_matches_candidate("L Lawliet", "https://media.tenor.com/xyz/lawliet-sit.gif", "Lawliet") is True
    assert _character_matches_candidate("L Lawliet", "https://media.tenor.com/xyz/light-yagami-death-note.gif", "Light Yagami Death Note") is False
    assert _character_matches_candidate("L Lawliet", "https://media.tenor.com/xyz/l-letter.gif", "L letter") is False

    d = AnimeDilemma(
        benefit_text="Tu maîtrises l'Infini de Gojo",
        benefit_highlight="Gojo",
        benefit_gif_query="Satoru Gojo gif",
        downside_text="Mais tu affrontes Sukuna chaque mois",
        downside_highlight="Sukuna",
        downside_gif_query="Sukuna gif",
        percentage=54,
        difficulty="equilibre",
        benefit_character="Satoru Gojo",
        downside_character="Sukuna",
    )
    words = [
        WordTimestamp("Tu", 0.0, 0.2),
        WordTimestamp("maîtrises", 0.2, 0.6),
        WordTimestamp("l'Infini", 0.6, 1.0),
        WordTimestamp("de", 1.0, 1.1),
        WordTimestamp("Gojo,", 1.1, 1.5),
        WordTimestamp("Mais", 1.6, 1.8),
        WordTimestamp("tu", 1.8, 1.9),
        WordTimestamp("affrontes", 1.9, 2.3),
        WordTimestamp("Sukuna", 2.3, 2.7),
        WordTimestamp("chaque", 2.7, 3.0),
        WordTimestamp("mois.", 3.0, 3.4),
    ]
    ass = build_dilemma_ass(d, words, speech_dur_s=3.5, total_dur_s=8.35)
    assert "TopText" in ass and "BotText" in ass
    assert "&H001BE0FF&" in ass  # yellow #FFE01B active highlight
    assert r"\pos(540,758)" in ass and r"\pos(540,1158)" in ass
    assert "Gojo" in ass and "Sukuna" in ass
    # Strictly single-line top AND bottom (no \N line breaks anywhere!)
    assert r"\N" not in ass


def test_action_icon_windows_and_layers() -> None:
    from bot.services.dilemma_video import detect_action_icon_windows, render_action_icon_layers
    from bot.services.elevenlabs_client import WordTimestamp

    icons = render_action_icon_layers()
    assert set(icons.keys()) == {"partage", "abonne", "like", "enregistre"}
    for raw in icons.values():
        with Image.open(io.BytesIO(raw)) as im:
            assert im.size == (1080, 1920)

    d_multi = AnimeDilemma(
        benefit_text="Tu maîtrises le Bankai d'Ichigo",
        benefit_highlight="Ichigo",
        benefit_gif_query="Ichigo gif",
        downside_text="Mais tu likes, enregistres et partages",
        downside_highlight="enregistres",
        downside_gif_query="Ichigo gif",
        percentage=87,
        difficulty="enregistre",
    )
    words = [
        WordTimestamp("Tu", 0.0, 0.2),
        WordTimestamp("maîtrises", 0.2, 0.6),
        WordTimestamp("le", 0.6, 0.7),
        WordTimestamp("Bankai", 0.7, 1.1),
        WordTimestamp("d'Ichigo,", 1.1, 1.6),
        WordTimestamp("Mais", 1.7, 1.9),
        WordTimestamp("tu", 1.9, 2.0),
        WordTimestamp("laïke,", 2.0, 2.5),
        WordTimestamp("enregistres", 2.5, 3.2),
        WordTimestamp("et", 3.2, 3.4),
        WordTimestamp("partages.", 3.4, 4.0),
    ]
    wins = detect_action_icon_windows(d_multi, words, speech_dur_s=4.2)
    assert [name for name, _, _ in wins] == ["like", "enregistre", "partage"]
    assert wins[0][1] == 2.0 and wins[1][1] == 2.5 and wins[2][1] == 3.4 and wins[2][2] == 4.2


def test_dilemma_history_anti_repetition_and_funny_prompt(tmp_path: Path) -> None:
    from bot.services.dilemma_video import (
        _build_dilemma_prompt,
        load_dilemma_history,
        record_dilemma_history,
    )

    hp = tmp_path / "dilemma_history.json"
    d = AnimeDilemma(
        benefit_text="Tu as le Gear 5 de Luffy",
        benefit_highlight="Luffy",
        benefit_gif_query="Luffy gif",
        downside_text="Mais tu affrontes Sukuna chaque mois",
        downside_highlight="Sukuna",
        downside_gif_query="Sukuna gif",
        percentage=52,
        difficulty="equilibre",
        benefit_character="Luffy",
        downside_character="Sukuna",
    )
    hook = AnimeDilemma(
        benefit_text="Tu as l'Infini de Gojo",
        benefit_highlight="Gojo",
        benefit_gif_query="Gojo gif",
        downside_text="Mais tu cliques sur Partager",
        downside_highlight="Partager",
        downside_gif_query="Gojo gif",
        percentage=74,
        difficulty="partage",
        benefit_character="Satoru Gojo",
        downside_character="Satoru Gojo",
    )
    record_dilemma_history([d, hook], path=hp)
    chars, texts = load_dilemma_history(path=hp)
    # Hook dilemmas are excluded from anti-repetition history (they rotate on their own cycle)
    assert "Luffy" in chars and "Sukuna" in chars and "Satoru Gojo" not in chars
    assert len(texts) == 1

    prompt = _build_dilemma_prompt(
        4,
        recent_characters=chars,
        recent_texts=texts,
        spotlight_animes=["Dandadan", "JoJo's Bizarre Adventure", "Spy x Family"],
    )
    assert "Luffy" in prompt and "Sukuna" in prompt
    assert "UN PEU ABUSÉ ET HYPER MARRANT" in prompt
    assert "VRAI SACRIFICE" in prompt
    assert "FIDÈLE à l'histoire" in prompt
    assert "langage volley-ball" in prompt
    assert "Dandadan" in prompt


def test_run_ffmpeg_retries_on_windows_illegal_instruction() -> None:
    import subprocess

    from bot.services.dilemma_video import _run_ffmpeg

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        rc = 3221225501 if len(calls) < 3 else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    with (
        patch("bot.services.dilemma_video.subprocess.run", side_effect=_fake_run),
        patch("bot.services.dilemma_video.time.sleep"),
    ):
        proc = _run_ffmpeg(
            ["ffmpeg", "-y", "-i", "in.mp4", "-c:v", "libx264", "out.mp4"],
            timeout_s=30.0,
            label="test",
        )
    assert proc.returncode == 0
    assert len(calls) == 3
    assert "-threads" in calls[0] and calls[0][calls[0].index("-threads") + 1] == "2"
    assert calls[1][calls[1].index("-threads") + 1] == "1"
    assert "-x264-params" in calls[2] and "asm=0" in calls[2]


def test_clean_character_name_and_recent_anime_rotation(tmp_path: Path) -> None:
    from bot.services.dilemma_video import (
        _build_dilemma_prompt,
        _build_gif_queries,
        _clean_character_name,
        load_recent_animes,
        record_dilemma_history,
    )

    assert _clean_character_name("Seto Kaiba (Yu-Gi-Oh)") == "Seto Kaiba"
    assert _clean_character_name("Satoru Gojo [JJK]") == "Satoru Gojo"
    qs = _build_gif_queries("Seto Kaiba (Yu-Gi-Oh)", "Seto Kaiba (Yu-Gi-Oh) gif", funny_mode=False)
    assert all("(" not in q and ")" not in q for q in qs)
    assert "Kaiba anime gif" in qs

    hp = tmp_path / "dilemma_history.json"
    d = AnimeDilemma(
        benefit_text="Invoquer un monstre de Seto Kaiba",
        benefit_highlight="Kaiba",
        benefit_gif_query="Seto Kaiba Yu-Gi-Oh gif",
        downside_text="Mais tu affrontes Escanor chaque mois",
        downside_highlight="Escanor",
        downside_gif_query="Escanor Seven Deadly Sins gif",
        percentage=45,
        difficulty="equilibre",
        benefit_character="Seto Kaiba (Yu-Gi-Oh)",
        downside_character="Escanor",
    )
    record_dilemma_history([d], path=hp)
    recent_animes = load_recent_animes(path=hp)
    assert "Yu-Gi-Oh!" in recent_animes and "Seven Deadly Sins" in recent_animes
    prompt = _build_dilemma_prompt(
        6,
        recent_characters=["Seto Kaiba"],
        recent_texts=[],
        spotlight_animes=["Mob Psycho 100", "Chainsaw Man"],
        recent_animes=recent_animes,
    )
    assert "Yu-Gi-Oh!" in prompt and "Seven Deadly Sins" in prompt


def test_multisource_gif_ranking_and_slugify() -> None:
    from bot.services.dilemma_video import _rank_gif_candidate, _slugify_gif_query

    assert _slugify_gif_query("Tanjiro Demon Slayer gif!") == "tanjiro-demon-slayer"
    gifdb_clean = ("https://gifdb.com/images/high/tanjiro-hinokami-kagura-abc.gif", "tanjiro")
    gifdb_branded = ("https://gifdb.com/images/branded/high/tanjiro-hinokami-kagura-abc.gif", "tanjiro")
    tenor_hd = ("https://media1.tenor.com/m/abcAAAAC/tanjiro.gif", "tanjiro")
    tenor_tiny = ("https://media.tenor.com/abcAAAAM/tanjiro.gif", "tanjiro")
    assert _rank_gif_candidate(gifdb_clean, funny_mode=False) > _rank_gif_candidate(tenor_hd, funny_mode=False)
    assert _rank_gif_candidate(tenor_hd, funny_mode=False) > _rank_gif_candidate(gifdb_branded, funny_mode=False)
    assert _rank_gif_candidate(gifdb_branded, funny_mode=False) > _rank_gif_candidate(tenor_tiny, funny_mode=False)


def test_gif_watermark_text_scoring_and_bad_hints(tmp_path: Path) -> None:
    from PIL import ImageDraw

    from bot.services.dilemma_video import _gif_has_bad_url_hint, score_gif_text_watermark

    assert _gif_has_bad_url_hint("https://gifdb.com/mashed-kaiba-nerd.gif", "kaiba") is True
    assert _gif_has_bad_url_hint("https://gifdb.com/images/high/tanjiro-hinokami-kagura.gif", "tanjiro") is False

    # Synthetic moving anime GIF with NO text => score 0
    clean_frames = []
    for k in range(3):
        fr = Image.new("RGB", (480, 270), (20 + k * 25, 40, 80 + k * 20))
        ImageDraw.Draw(fr).ellipse([40 + k * 90, 50, 140 + k * 90, 150], fill=(200, 90, 40))
        clean_frames.append(fr)
    clean_path = tmp_path / "clean.gif"
    clean_frames[0].save(clean_path, save_all=True, append_images=clean_frames[1:], loop=0, duration=100)

    # Same moving GIF WITH a static white/black `@handle` watermark bar => score > 0
    wm_frames = []
    for fr in clean_frames:
        wf = fr.copy()
        d = ImageDraw.Draw(wf)
        d.rectangle([170, 232, 310, 260], fill=(10, 10, 10))
        for x in range(178, 300, 8):
            d.rectangle([x, 236, x + 3, 256], fill=(250, 250, 250))
        wm_frames.append(wf)
    wm_path = tmp_path / "wm.gif"
    wm_frames[0].save(wm_path, save_all=True, append_images=wm_frames[1:], loop=0, duration=100)

    with Image.open(clean_path) as im_c, Image.open(wm_path) as im_w:
        assert score_gif_text_watermark(im_c) == 0
        assert score_gif_text_watermark(im_w) >= 2


def test_strict_word_boundary_and_anime_context_rejects_sunglasses_and_robots() -> None:
    from bot.services.dilemma_video import _character_matches_candidate

    # Previously matched `sung` inside `sunglasses`!
    assert _character_matches_candidate("Sung Jinwoo", "https://gifdb.com/images/high/sunglasses-beach.gif", "sunglasses") is False
    assert _character_matches_candidate("Sung Jinwoo", "https://media.tenor.com/abc/sung-generic.gif", "sung") is False
    assert _character_matches_candidate("Sung Jinwoo", "https://media.tenor.com/abc/sung-jinwoo-solo-leveling.gif", "sung jinwoo") is True
    assert _character_matches_candidate("Sung Jin-Woo", "https://media.tenor.com/abc/solo-leveling-jinwoo.gif", "jinwoo") is True
    # Ambiguous dictionary name `Chrome` must have anime/franchise context!
    assert _character_matches_candidate("Chrome", "https://media.tenor.com/abc/chrome-robot-3d.gif", "chrome") is False
    assert _character_matches_candidate("Chrome", "https://media.tenor.com/abc/chrome-dr-stone-anime.gif", "chrome dr stone") is True
    # `Ban` must NOT match `bankai` or `banana`!
    assert _character_matches_candidate("Ban", "https://media.tenor.com/abc/ichigo-bankai.gif", "bankai") is False
    assert _character_matches_candidate("Ban", "https://media.tenor.com/abc/ban-seven-deadly-sins.gif", "ban seven deadly sins") is True
    # Unverified/off-topic GIPHY real slugs (like Dante from Devil May Cry) MUST be rejected for Sung Jinwoo!
    assert _character_matches_candidate("Sung Jinwoo", "https://media.giphy.com/media/abc/giphy.gif", "devil may cry dante netflix") is False
    assert _character_matches_candidate("Sung Jinwoo", "https://media.giphy.com/media/XlcHZaLeH29OTvRd1z/giphy.gif", "jinwoo sololeveling sungjinwoo") is True


def test_natural_openers_and_gif_beauty_scoring() -> None:
    from bot.services.dilemma_video import _gif_beauty_score, normalize_benefit_opener

    assert normalize_benefit_opener("Obtenir les pouvoirs de Sung Jin-Woo") == "Tu obtiens les pouvoirs de Sung Jin-Woo"
    assert normalize_benefit_opener("Avoir la force de Baki") == "Tu as la force de Baki"
    assert normalize_benefit_opener("Posséder le Sharingan d'Itachi") == "Tu possèdes le Sharingan d'Itachi"
    assert normalize_benefit_opener("Tu pourrais avoir l'Infini de Gojo") == "Tu pourrais avoir l'Infini de Gojo"
    assert normalize_benefit_opener("Tu as le Gear 5 de Luffy") == "Tu as le Gear 5 de Luffy"

    # Vibrant HD 16:9 image beats muddy pitch-black small image
    dark = Image.new("RGB", (400, 225), (6, 6, 8))
    vivid = Image.new("RGB", (889, 500), (20, 90, 180))
    from PIL import ImageDraw

    ImageDraw.Draw(vivid).rectangle([100, 60, 420, 320], fill=(240, 160, 30))
    assert _gif_beauty_score(vivid) > _gif_beauty_score(dark)


def test_canonical_gif_id_dhash_dedup_and_mash_pronunciation() -> None:
    from bot.services.dilemma_video import (
        _canonical_gif_id,
        _gif_dhash,
        _is_dhash_duplicate,
        apply_french_anime_tts_phonetics,
    )

    # Same GIFDB clip unbranded vs branded => IDENTICAL canonical ID!
    assert _canonical_gif_id("https://gifdb.com/images/high/tatsumaki-opm-abc123.gif") == _canonical_gif_id(
        "https://gifdb.com/images/branded/high/tatsumaki-opm-abc123.gif"
    )
    # Same Tenor clip HD vs thumbnail => IDENTICAL canonical ID!
    assert _canonical_gif_id("https://media1.tenor.com/m/xyz123AAAAC/tatsumaki.gif") == _canonical_gif_id(
        "https://media.tenor.com/xyz123AAAAM/tatsumaki.gif"
    )

    # Visually identical frames (even resized!) => duplicate dHash detected; different art => distinct
    im1 = Image.new("RGB", (480, 270), (20, 40, 90))
    from PIL import ImageDraw

    ImageDraw.Draw(im1).rectangle([30, 40, 220, 210], fill=(220, 180, 40))
    im1_resized = im1.resize((640, 360), Image.Resampling.BILINEAR)
    im2 = Image.new("RGB", (480, 270), (200, 20, 40))
    ImageDraw.Draw(im2).ellipse([280, 20, 450, 240], fill=(20, 220, 200))
    h1 = _gif_dhash(im1)
    assert _is_dhash_duplicate(_gif_dhash(im1_resized), [h1]) is True
    assert _is_dhash_duplicate(_gif_dhash(im2), [h1]) is False

    # `Mash` => `Mache` (NOT `Mach`, which French TTS reads as `/mak/`!)
    assert apply_french_anime_tts_phonetics("Tu obtiens la magie de Mash Burnedead") == (
        "Tu obtiens la magie de Mache Beurnedèd"
    )
    assert apply_french_anime_tts_phonetics("Mashle") == "Macheule"


def test_french_anime_tts_phonetics_preserves_word_count_and_french_words() -> None:
    from bot.services.dilemma_video import apply_french_anime_tts_phonetics

    cases = [
        ("Mais Muzan t'envoie une lune", "Mais Mouzane t'envoie une lune"),
        ("Tu obtiens le Gear 5 de Luffy", "Tu obtiens le Guir 5 de Louffi"),
        ("Tu maîtrises l'Infini de Gojo, mais Sukuna te traque", "Tu maîtrises l'Infini de Godjo, mais Soukouna te traque"),
        ("Tu as le Sharingan d'Itachi", "Tu as le Charingane d'Itatchi"),
        ("Tu affrontes Levi Ackerman et Eren Jaeger", "Tu affrontes Livaï Akermane et Érène Yéguer"),
        ("Tu obtiens le Death Note de Light", "Tu obtiens le Death Note de Laïte"),
        ("Tu bats Pain mais tu manges du pain", "Tu bats Peïne mais tu manges du pain"),
        ("Tu deviens aussi rapide que Killua et Gon", "Tu deviens aussi rapide que Kiloua et Gone"),
        ("Tu as le pouvoir de Naruto et Sasuke", "Tu as le pouvoir de Narouto et Sassouké"),
        ("Tu as le pouvoir de Jin Woo et Ryūjin Jakka de Kaiba", "Tu as le pouvoir de Djine Wou et Ryoudjine Djaka de Kaïba"),
        ("Tu as la force d'All Might", "Tu as la force d'All Maïte"),
    ]
    for src, expected in cases:
        got = apply_french_anime_tts_phonetics(src)
        assert got == expected
        # Crucial: exact 1:1 token count keeps ASS voice-synced highlighting aligned!
        assert len(got.split()) == len(src.split())


def test_funny_meme_gif_slots_queries_and_ranking() -> None:
    import random

    from bot.services.dilemma_video import (
        _ENGAGEMENT_HOOK_DILEMMAS,
        _build_gif_queries,
        _rank_gif_candidate,
        choose_funny_gif_slots,
        is_landscape_16_9,
    )

    assert choose_funny_gif_slots(1) == set()
    for seed in range(25):
        slots = choose_funny_gif_slots(7, rng=random.Random(seed))
        assert 1 <= len(slots) <= 2
        assert len({idx for idx, _ in slots}) == len(slots)
        # Never place a funny/meme GIF on the first dilemma (index 0)
        assert all(1 <= idx < 7 and side in {"top", "bot"} for idx, side in slots)

    # Strict 16:9 landscape aspect filter rejects square & portrait GIFs
    assert is_landscape_16_9(498, 280, strict=True) is True
    assert is_landscape_16_9(498, 270, strict=True) is True
    assert is_landscape_16_9(498, 498, strict=True) is False
    assert is_landscape_16_9(498, 498, strict=False) is False
    assert is_landscape_16_9(360, 640, strict=False) is False

    # Every subscribe hook motivates positively and alternates strictly every 2 videos with like/save/share!
    assert len(_ENGAGEMENT_HOOK_DILEMMAS) == 24
    assert len({_h.benefit_character.lower() for _h in _ENGAGEMENT_HOOK_DILEMMAS}) == 24
    for i, h in enumerate(_ENGAGEMENT_HOOK_DILEMMAS):
        if i % 2 == 0:
            assert h.difficulty == "abonne"
            assert "si tu t'abonnes" in h.benefit_text.lower()
            assert "plus il y a d'abonnés" not in h.downside_text.lower()
            assert "one for all" not in h.benefit_text.lower()
        else:
            assert h.difficulty in {"enregistre", "partage"}
    assert any(h.difficulty == "enregistre" and "liker" in h.downside_text.lower() for h in _ENGAGEMENT_HOOK_DILEMMAS)
    assert any(
        h.difficulty == "partage" and "quand tu cliques sur partager" in h.downside_text.lower()
        for h in _ENGAGEMENT_HOOK_DILEMMAS
    )
    assert any("ramens" in h.downside_text.lower() and "naruto" in h.benefit_text.lower() for h in _ENGAGEMENT_HOOK_DILEMMAS)

    qs = _build_gif_queries("Madara", "Madara Uchiha Naruto gif", funny_mode=True)
    assert "Madara dancing funny anime gif" in qs[0]
    assert qs[-1] == "Madara gif"

    funny_pair = ("https://media.tenor.com/AAAAM/madara-dancing.gif", "Madara dancing meme")
    serious_pair = ("https://media.tenor.com/AAAAC/madara-fight.gif", "Madara Uchiha fight")
    assert _rank_gif_candidate(funny_pair, funny_mode=True) > _rank_gif_candidate(serious_pair, funny_mode=True)
    assert _rank_gif_candidate(serious_pair, funny_mode=False) > _rank_gif_candidate(funny_pair, funny_mode=False)
    # On index 0 (`serious_only=True`), even an HD meme GIF ranks BELOW a serious clip!
    hd_funny = ("https://media.tenor.com/AAAAC/madara-dancing.gif", "Madara dancing meme")
    assert _rank_gif_candidate(serious_pair, funny_mode=False, serious_only=True) > _rank_gif_candidate(
        hd_funny, funny_mode=False, serious_only=True
    )


def test_strip_redundant_anime_title_only_when_matching_character() -> None:
    from bot.services.dilemma_video import strip_redundant_anime_title

    # Redundant manga titles sharing the character's name MUST be stripped
    assert strip_redundant_anime_title("Tu as le mode Sage de Naruto dans Naruto", "Naruto") == "Tu as le mode Sage de Naruto"
    assert strip_redundant_anime_title("Tu obtiens la magie de Frieren dans Frieren", "Frieren") == "Tu obtiens la magie de Frieren"
    assert strip_redundant_anime_title("Tu as la force de Baki Hanma de Baki", "Baki Hanma") == "Tu as la force de Baki Hanma"
    assert strip_redundant_anime_title("Tu as la vitesse de Taro Sakamoto dans Sakamoto Days", "Taro Sakamoto") == "Tu as la vitesse de Taro Sakamoto"
    assert strip_redundant_anime_title("Tu maîtrises la magie de Mash Burnedead dans Mashle", "Mash Burnedead") == "Tu maîtrises la magie de Mash Burnedead"
    assert strip_redundant_anime_title("Tu as les pouvoirs de Mob dans Mob Psycho 100", "Mob") == "Tu as les pouvoirs de Mob"
    assert strip_redundant_anime_title("Tu as le chakra de Boruto (Boruto)", "Boruto") == "Tu as le chakra de Boruto"
    assert strip_redundant_anime_title("Tu as le Rasengan de Naruto dans Naruto Shippuden", "Naruto") == "Tu as le Rasengan de Naruto"

    # Non-redundant titles & plain single character references MUST remain untouched!
    assert strip_redundant_anime_title("Tu as le chakra de Naruto", "Naruto") == "Tu as le chakra de Naruto"
    assert strip_redundant_anime_title("Tu obtiens la magie de Frieren", "Frieren") == "Tu obtiens la magie de Frieren"
    assert strip_redundant_anime_title("Tu as la force de Saitama dans One Punch Man", "Saitama") == "Tu as la force de Saitama dans One Punch Man"
    assert strip_redundant_anime_title("Tu as les flammes de Natsu dans Fairy Tail", "Natsu") == "Tu as les flammes de Natsu dans Fairy Tail"


async def test_generate_dilemmas_retries_wordy_draft_for_punchy_text(tmp_path: Path) -> None:
    import json
    from unittest.mock import AsyncMock

    long_batch = [
        {
            "benefit_text": "Tu obtiens absolument toute la puissance électrique dévastatrice de Killua Zoldyck",
            "benefit_character": "Killua Zoldyck",
            "benefit_highlight": "Killua",
            "benefit_gif_query": "Killua anime gif",
            "downside_text": "Mais tu ne pourras plus jamais toucher aucune des personnes que tu aimes vraiment",
            "downside_character": "Killua Zoldyck",
            "downside_highlight": "toucher",
            "downside_gif_query": "Killua sad gif",
            "percentage": 10,
            "difficulty": "impossible",
        },
    ] * 4
    short_batch = [
        {
            "benefit_text": "Tu as la foudre de Killua",
            "benefit_character": "Killua Zoldyck",
            "benefit_highlight": "Killua",
            "benefit_gif_query": "Killua anime gif",
            "downside_text": "Mais tu ne peux plus toucher tes proches",
            "downside_character": "Killua Zoldyck",
            "downside_highlight": "toucher",
            "downside_gif_query": "Killua sad gif",
            "percentage": 10,
            "difficulty": "impossible",
        },
        {
            "benefit_text": "Tu as le sabre de Thorfinn",
            "benefit_character": "Thorfinn",
            "benefit_highlight": "Thorfinn",
            "benefit_gif_query": "Thorfinn anime gif",
            "downside_text": "Mais tu n'as plus le droit de frapper",
            "downside_character": "Thorfinn",
            "downside_highlight": "frapper",
            "downside_gif_query": "Thorfinn Vinland gif",
            "percentage": 44,
            "difficulty": "equilibre",
        },
        {
            "benefit_text": "Tu as les passes de Kageyama",
            "benefit_character": "Kageyama Tobio",
            "benefit_highlight": "Kageyama",
            "benefit_gif_query": "Kageyama Haikyuu gif",
            "downside_text": "Mais tu cries à moi dès qu'on lance",
            "downside_character": "Kageyama Tobio",
            "downside_highlight": "cries",
            "downside_gif_query": "Kageyama funny gif",
            "percentage": 68,
            "difficulty": "oui_non",
        },
        {
            "benefit_text": "Tu as le Gear 5 de Luffy",
            "benefit_character": "Luffy",
            "benefit_highlight": "Luffy",
            "benefit_gif_query": "Luffy Gear 5 gif",
            "downside_text": "Mais tu ris sans arrêt en combat",
            "downside_character": "Luffy",
            "downside_highlight": "ris",
            "downside_gif_query": "Luffy laughing gif",
            "percentage": 89,
            "difficulty": "facile",
        },
    ]
    fake_gen = AsyncMock()
    fake_gen._text_model = "gemini-test"
    fake_gen._post_json.side_effect = [
        {"candidates": [{"content": {"parts": [{"text": json.dumps(long_batch)}]}}]},
        {"candidates": [{"content": {"parts": [{"text": json.dumps(short_batch)}]}}]},
    ]
    with patch("bot.services.dilemma_video._DILEMMA_HISTORY_PATH", tmp_path / "hist.json"):
        res = await generate_dilemmas(fake_gen, count=4, include_engagement_hook=False)
    assert fake_gen._post_json.await_count == 2
    assert res[0].benefit_text == "Tu as la foudre de Killua"
    assert all(len(d.benefit_text) <= 48 and len(d.downside_text) <= 60 for d in res)


async def test_engagement_hook_blocks_repeated_gojo_and_rotates_popular_animes(tmp_path: Path) -> None:
    import json
    from unittest.mock import AsyncMock

    from bot.services.dilemma_video import (
        _ANIME_UNIVERSE_POOL,
        _ENGAGEMENT_HOOK_DILEMMAS,
        _HOOK_CHARACTER_POOL,
        _load_hook_state,
        generate_engagement_hook,
        pick_engagement_hook,
    )

    assert len(_ANIME_UNIVERSE_POOL) >= 60
    assert len(_HOOK_CHARACTER_POOL) >= 45

    state_p = tmp_path / "hooks.json"
    # Simulate Gojo / Jujutsu Kaisen having just been used in the previous hook!
    state_p.write_text(
        json.dumps(
            {
                "last_idx": 6,
                "recent_hook_characters": ["Satoru Gojo"],
                "recent_hook_animes": ["Jujutsu Kaisen"],
                "recent_hook_texts": ["Tu as l'Infini de Gojo / Mais tu épouses la 1re personne"],
            }
        ),
        encoding="utf-8",
    )
    # Fallback index 7 would normally be Gojo (partage); must skip Gojo/JJK and pick a fresh partage/enregistre hook!
    fb = pick_engagement_hook(state_path=state_p)
    assert "gojo" not in fb.benefit_character.lower()
    assert "sukuna" not in fb.benefit_character.lower()
    assert fb.difficulty in {"partage", "enregistre"}

    # Even if Gemini stubbornly tries Gojo on attempt 1, it is rejected & retried with a fresh anime!
    fake_gen = AsyncMock()
    fake_gen._text_model = "gemini-test"
    fake_gen._post_json.side_effect = [
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "benefit_text": "Tu as l'Infini de Gojo",
                                        "benefit_character": "Satoru Gojo",
                                        "benefit_highlight": "Gojo",
                                        "benefit_gif_query": "Satoru Gojo Jujutsu Kaisen gif",
                                        "downside_text": "Mais la 1re personne quand tu cliques sur Partager t'épouse",
                                        "downside_character": "Satoru Gojo",
                                        "downside_highlight": "Partager",
                                        "downside_gif_query": "Gojo shocked gif",
                                        "percentage": 78,
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        },
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "benefit_text": "Tu as les flammes d'Escanor",
                                        "benefit_character": "Escanor",
                                        "benefit_highlight": "Escanor",
                                        "benefit_gif_query": "Escanor Seven Deadly Sins sunlight gif",
                                        "downside_text": "Mais tu dois liker et enregistrer cette vidéo pour les garder",
                                        "downside_character": "Escanor",
                                        "downside_highlight": "enregistrer",
                                        "downside_gif_query": "Escanor proud anime gif",
                                        "percentage": 91,
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        },
    ]
    chosen = await generate_engagement_hook(
        fake_gen,
        [],
        fallback=_ENGAGEMENT_HOOK_DILEMMAS[5],  # enregistre
        state_path=state_p,
    )
    assert chosen.benefit_character == "Escanor"
    assert fake_gen._post_json.await_count == 2
    _, r_chars, r_animes, _ = _load_hook_state(state_p)
    assert "Escanor" in r_chars
    assert "Seven Deadly Sins" in r_animes
