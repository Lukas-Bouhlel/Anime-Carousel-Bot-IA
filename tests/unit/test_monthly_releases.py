"""Unit tests for monthly multi-source anime releases and 6-per-slide renderer."""

from __future__ import annotations

import io
from datetime import date
from pathlib import Path

from PIL import Image

from bot.handlers.studio import build_studio_category_keyboard
from bot.services.monthly_releases import (
    ReleaseEntry,
    infer_season_label,
    merge_and_filter_releases,
    paginate_releases,
)
from bot.services.monthly_renderer import MonthlySlideRenderer
from bot.services.slide_renderer import SLIDE_HEIGHT, SLIDE_WIDTH
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def test_merge_and_filter_enforces_official_vs_leak_rule() -> None:
    today = date(2026, 12, 23)
    entries = [
        # Past unconfirmed leak -> MUST be dropped
        ReleaseEntry("Old Rumor", date(2026, 12, 10), "NOUVEAU", False, "anilist"),
        # Future unconfirmed leak -> MUST be kept and flagged LEAK
        ReleaseEntry("Future Leak", date(2026, 12, 29), "SAISON 2", False, "anilist"),
        # Duplicate franchise: official Kitsu entry MUST beat leak AniList entry
        ReleaseEntry("Black Clover", date(2026, 12, 28), "NOUVEAU", False, "anilist"),
        ReleaseEntry("Black Clover: Season 3", date(2026, 12, 26), "SAISON 3", True, "kitsu", "https://img/bc.jpg"),
        # Official earlier release
        ReleaseEntry("Frieren Season 2", date(2026, 12, 5), "SAISON 2", True, "anilist"),
    ]
    merged = merge_and_filter_releases(entries, today=today)
    assert [e.title for e in merged] == [
        "Frieren Season 2",
        "Black Clover: Season 3",
        "Future Leak",
    ]
    assert merged[1].is_official is True
    assert merged[2].is_official is False


def test_paginate_releases_six_per_slide() -> None:
    items = [
        ReleaseEntry(f"Anime {i}", date(2026, 12, min(i + 1, 28)), "NOUVEAU", True, "anilist")
        for i in range(14)
    ]
    pages = paginate_releases(items, per_page=6)
    assert [len(p) for p in pages] == [6, 6, 2]


def test_infer_season_label() -> None:
    assert infer_season_label("Blue Box Season 2", "TV") == "SAISON 2"
    assert infer_season_label("Ranma 1/2 3rd Season", "TV") == "SAISON 3"
    assert infer_season_label("Original Series", "ONA") == "ONA"
    assert infer_season_label("New Show", "TV") == "NOUVEAU"


def test_monthly_renderer_outputs_1080x1920_png(tmp_path: Path) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), (45, 90, 180)).save(buf, format="JPEG")
    sample_bytes = buf.getvalue()

    entries = [
        ReleaseEntry(
            title=f"Anime Demo {i}",
            release_date=date(2026, 12, 10 + i),
            season_label=f"SAISON {i}",
            is_official=(i % 2 == 1),
            source="anilist",
            image_bytes=sample_bytes,
        )
        for i in range(1, 7)
    ]
    renderer = MonthlySlideRenderer(media_dir=tmp_path, fonts_dir=None)
    png_bytes = renderer.render_page_bytes(
        entries,
        year=2026,
        month=12,
        page_index=1,
        total_pages=3,
    )
    with Image.open(io.BytesIO(png_bytes)) as img:
        assert img.format == "PNG"
        assert img.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_studio_menu_has_monthly_button_under_64_bytes() -> None:
    markup = build_studio_category_keyboard()
    callbacks = [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]
    assert "s:month" in callbacks
    assert all(len(c.encode("utf-8")) <= CALLBACK_MAX_BYTES for c in callbacks)
