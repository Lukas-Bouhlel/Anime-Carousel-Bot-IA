"""Unit tests for Tribute (ANN RSS + B&W slide) and Movie Announcement (2-slide pair)."""

from __future__ import annotations

import io
from datetime import date

from unittest.mock import AsyncMock

import httpx
from PIL import Image

from bot.handlers.studio import build_studio_category_keyboard
from bot.services.movie_announcement import MovieAnnouncement, MovieSlideRenderer
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH
from bot.services.tribute_service import (
    TributeCandidate,
    TributeSlideRenderer,
    _is_placeholder_url,
    _merge_tribute_sources,
    _names_match,
    parse_ann_tributes,
    parse_wikipedia_anime_deaths,
    parse_wikipedia_general_deaths,
    rank_tributes_by_popularity,
)
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def _sample_jpg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_parse_ann_tributes_filters_obituaries_and_recent_dates() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Veteran Voice Actor Taro Yamada Passes Away at 72</title>
        <description>He voiced iconic heroes in multiple series.</description>
        <link>https://www.animenewsnetwork.com/news/1</link>
        <pubDate>Tue, 22 Dec 2026 12:00:00 +0000</pubDate>
      </item>
      <item>
        <title>New Anime Season Announced for 2027</title>
        <description>Trailer revealed today.</description>
        <link>https://www.animenewsnetwork.com/news/2</link>
        <pubDate>Wed, 23 Dec 2026 12:00:00 +0000</pubDate>
      </item>
      <item>
        <title>Old Composer Hanako Sato Dies at 80</title>
        <description>Old news outside 2-day window.</description>
        <link>https://www.animenewsnetwork.com/news/3</link>
        <pubDate>Mon, 01 Dec 2025 12:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""
    found = parse_ann_tributes(rss, target_date=date(2026, 12, 23), max_age_days=2)
    assert len(found) == 1
    assert found[0].person_name == "Taro Yamada"
    assert found[0].passing_date == date(2026, 12, 22)


def test_tribute_renderer_outputs_grayscale_1080x1920() -> None:
    png = TributeSlideRenderer(fonts_dir=None).render_bytes(
        person_name="Akira Toriyama",
        tribute_message="Auteur légendaire de Dragon Ball et Dr. Slump, il a marqué plusieurs générations.",
        passing_date=date(2024, 3, 1),
        image_bytes=_sample_jpg((220, 60, 40)),
    )
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == (SLIDE_WIDTH, SLIDE_HEIGHT)
        # Verify strictly black & white (R == G == B within minor grain tolerance)
        px = img.convert("RGB").getpixel((540, 400))
        assert isinstance(px, tuple)
        assert abs(px[0] - px[1]) <= 2 and abs(px[1] - px[2]) <= 2


def test_movie_renderer_outputs_two_1080x1920_slides() -> None:
    movie = MovieAnnouncement(
        title="Chainsaw Man: Reze Arc",
        description="Denji rencontre Reze dans un arc explosif et bouleversant.",
        release_date=date(2026, 9, 19),
        release_year=2026,
        is_official=True,
        studio="MAPPA",
        has_trailer=True,
        image_bytes=_sample_jpg((40, 70, 140)),
    )
    renderer = MovieSlideRenderer(fonts_dir=None)
    single = renderer.render_announcement_slide_bytes(movie)
    p1 = renderer.render_cover_slide_bytes(movie)
    p2 = renderer.render_date_slide_bytes(movie)
    for raw in (single, p1, p2):
        with Image.open(io.BytesIO(raw)) as img:
            assert img.format == "PNG"
            assert img.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_studio_menu_tribute_and_film_callbacks_under_64_bytes() -> None:
    markup = build_studio_category_keyboard()
    cbs = [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]
    assert "s:trib" in cbs
    assert "s:month" in cbs
    assert "s:2027" in cbs
    assert "s:actu30" in cbs
    assert all(len(c.encode("utf-8")) <= CALLBACK_MAX_BYTES for c in cbs)


def test_parse_wikipedia_anime_deaths_filters_and_cleans_wikitext() -> None:
    wikitext = """
== Deaths ==
* '''April 14''': [[Kazuo Ebisawa]], Japanese art director (''[[Today's Menu for the Emiya Family]]'', ''[[Demon Slayer: Kimetsu no Yaiba (TV series)|Demon Slayer: Kimetsu no Yaiba]]'').<ref>{{cite web|title=news}}</ref>
* '''September 30''':
** [[Peppino Mazzullo]], Italian actor and voice actor (''[[Topo Gigio]]''), dies at age 99.
** Kenichirō Katsura, Japanese animator and director (''[[Macross 7]]''), dies at age 59.
* '''October 22''': [[Tetsuya Chiba]], Japanese manga artist (''[[Ashita no Joe]]''), dies from [[myelodysplastic syndrome]] at age 87.<ref>ref</ref>
* '''Date unknown''': Minoru Nonaka, Japanese manga artist (''[[Armored Trooper Votoms]]'').
"""
    entries = parse_wikipedia_anime_deaths(wikitext, year=2026)
    names = [e.person_name for e in entries]
    assert names == ["Kazuo Ebisawa", "Kenichirō Katsura", "Tetsuya Chiba"]
    assert entries[0].work_titles == ("Today's Menu for the Emiya Family", "Demon Slayer: Kimetsu no Yaiba")
    assert entries[1].passing_date == date(2026, 9, 30)
    assert entries[2].summary == "Mangaka (Ashita no Joe), nous a quittés à 87 ans."
    assert "<ref" not in entries[2].summary and "[[" not in entries[2].summary

    oct_only = parse_wikipedia_anime_deaths(wikitext, year=2026, month=10)
    assert [e.person_name for e in oct_only] == ["Tetsuya Chiba"]


def test_parse_wikipedia_general_deaths_and_accent_dedup() -> None:
    wikitext = """
== December ==
=== 11 ===
*[[Kazuhisa Kondo]], 67, Japanese manga artist (''[[Mobile Suit Gundam]]'').<ref>forbes</ref>
*[[John Doe]], 70, American actor.
"""
    gen = parse_wikipedia_general_deaths(wikitext, year=2026, month=12)
    assert len(gen) == 1
    assert gen[0].person_name == "Kazuhisa Kondo"
    assert gen[0].passing_date == date(2026, 12, 11)

    primary = [
        TributeCandidate(
            person_name="Kazuhisa Kondō",
            headline="Mangaka",
            summary="Mangaka (Mobile Suit Gundam 0079), nous a quittés à 67 ans.",
            passing_date=date(2026, 12, 11),
            source_url="https://en.wikipedia.org/wiki/2026_in_anime#Deaths",
        )
    ]
    merged = _merge_tribute_sources(primary, gen)
    assert len(merged) == 1
    assert merged[0].person_name == "Kazuhisa Kondō"


async def test_rank_tributes_prioritizes_popular_mangaka_and_seiyu() -> None:
    candidates = [
        TributeCandidate(
            person_name="Popular Director",
            headline="Réalisateur",
            summary="Réalisateur anime (Show), nous a quittés à 70 ans.",
            passing_date=date(2026, 12, 1),
        ),
        TributeCandidate(
            person_name="Minor Seiyu",
            headline="Seiyū",
            summary="Seiyū (Other), nous a quittés à 55 ans.",
            passing_date=date(2026, 5, 1),
        ),
        TributeCandidate(
            person_name="Legend Mangaka",
            headline="Mangaka",
            summary="Mangaka (Classic), nous a quittés à 87 ans.",
            passing_date=date(2026, 10, 22),
        ),
    ]
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.get.return_value = httpx.Response(
        200,
        json={
            "query": {
                "pages": [
                    {"title": "Popular Director", "langlinkscount": 25},
                    {"title": "Minor Seiyu", "langlinkscount": 2},
                    {"title": "Legend Mangaka", "langlinkscount": 18},
                ]
            }
        },
        request=httpx.Request("GET", "https://en.wikipedia.org/w/api.php"),
    )
    ranked = await rank_tributes_by_popularity(candidates, mock_http)
    assert [c.person_name for c in ranked] == ["Legend Mangaka", "Minor Seiyu", "Popular Director"]


def test_tribute_cover_renders_exact_count_1080x1920() -> None:
    png = TributeSlideRenderer(fonts_dir=None).render_cover_bytes(
        period_label="en 2026",
        total_people=33,
        portrait_images=(_sample_jpg((60, 60, 60)),),
    )
    with Image.open(io.BytesIO(png)) as img:
        assert img.format == "PNG"
        assert img.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_placeholder_url_filter_and_name_match() -> None:
    assert _is_placeholder_url("https://s4.anilist.co/file/anilistcdn/staff/large/default.jpg") is True
    assert _is_placeholder_url("https://upload.wikimedia.org/sig.svg") is True
    assert _is_placeholder_url("https://s4.anilist.co/file/anilistcdn/staff/large/n123.png") is False
    assert _names_match("Kōzō Shioya", "Kozo Shioya") is True
    assert _names_match("Tetsuya Chiba", "Chiba Tetsuya") is True
    assert _names_match("Keiichi Noda", "Keiichi Takasawa") is False
