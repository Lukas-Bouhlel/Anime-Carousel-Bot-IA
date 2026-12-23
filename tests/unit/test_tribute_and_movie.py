"""Unit tests for Tribute (ANN RSS + B&W slide) and Movie Announcement (2-slide pair)."""

from __future__ import annotations

import io
from datetime import date

from PIL import Image

from bot.handlers.studio import build_studio_category_keyboard
from bot.services.movie_announcement import MovieAnnouncement, MovieSlideRenderer
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH
from bot.services.tribute_service import TributeSlideRenderer, parse_ann_tributes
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
    p1 = renderer.render_cover_slide_bytes(movie)
    p2 = renderer.render_date_slide_bytes(movie)
    for raw in (p1, p2):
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
    assert "s:film" in cbs
    assert all(len(c.encode("utf-8")) <= CALLBACK_MAX_BYTES for c in cbs)
