"""Unit tests for SlideRenderer (1080x1920 Pillow composer) and /studio keyboards."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from bot.handlers.studio import (
    build_studio_category_keyboard,
    build_studio_count_keyboard,
)
from bot.models.slide import Category
from bot.services.slide_renderer import (
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    SlideRenderer,
    SlideRenderInput,
)
from bot.ui.keyboards import CALLBACK_MAX_BYTES


def _make_sample_jpeg() -> bytes:
    img = Image.new("RGB", (600, 900), (40, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_render_bytes_with_image_outputs_1080x1920_png(tmp_path: Path) -> None:
    renderer = SlideRenderer(media_dir=tmp_path, fonts_dir=None)
    png_bytes = renderer.render_bytes(
        SlideRenderInput(
            category=Category.TOP_MOIS,
            title="Frieren domine la saison",
            description="Une fresque fantasy lumineuse et touchante.",
            index=1,
            total=3,
            key_points=("Note 91/100", "Animation Madhouse"),
            credit="Source : Frieren (anilist)",
            image_bytes=_make_sample_jpeg(),
        )
    )
    with Image.open(io.BytesIO(png_bytes)) as rendered:
        assert rendered.format == "PNG"
        assert rendered.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_render_to_file_fallback_without_image(tmp_path: Path) -> None:
    renderer = SlideRenderer(media_dir=tmp_path, fonts_dir=None)
    out_path = renderer.render_to_file(
        SlideRenderInput(
            category=Category.POWER_LEVEL,
            title="Gojo vs Sukuna",
            description="Duel au sommet entre deux domaines absolus.",
            index=2,
            total=5,
            image_bytes=None,
        )
    )
    saved = Path(out_path)
    assert saved.is_file()
    with Image.open(saved) as rendered:
        assert rendered.size == (SLIDE_WIDTH, SLIDE_HEIGHT)


def test_studio_callback_data_under_64_bytes() -> None:
    markups = [
        build_studio_category_keyboard(),
        build_studio_count_keyboard(Category.TOP_MOIS),
        build_studio_count_keyboard(Category.POWER_LEVEL),
    ]
    for markup in markups:
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) <= CALLBACK_MAX_BYTES
