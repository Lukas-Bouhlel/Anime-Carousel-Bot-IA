"""Unit tests for local Real-ESRGAN enhancer, TMDB upgrade, and Kitsu HD poster matching."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

from bot.services.anime_sources import fetch_kitsu_poster_url, score_image_quality, upgrade_tmdb_url
from bot.services.image_enhancer import _cap_dimensions, _needs_upscale, enhance_image_bytes


def _png_bytes(width: int, height: int, color: tuple[int, int, int] = (40, 90, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_upgrade_tmdb_url_rewrites_to_original() -> None:
    assert (
        upgrade_tmdb_url("https://image.tmdb.org/t/p/w500/abc123.jpg")
        == "https://image.tmdb.org/t/p/original/abc123.jpg"
    )
    assert (
        upgrade_tmdb_url("https://s4.anilist.co/file/cover.jpg")
        == "https://s4.anilist.co/file/cover.jpg"
    )


def test_score_image_quality_penalizes_460px_anilist_cover() -> None:
    full_hd = score_image_quality(1080, 1600)
    kitsu_hd = score_image_quality(920, 1270)
    anilist_460 = score_image_quality(460, 643)
    staff_230 = score_image_quality(230, 346)
    assert full_hd > kitsu_hd > anilist_460 > staff_230


async def test_fetch_kitsu_poster_url_matches_franchise_and_year() -> None:
    payload = {
        "data": [
            {
                "attributes": {
                    "canonicalTitle": "Jujutsu Kaisen 0",
                    "titles": {"en": "Jujutsu Kaisen 0"},
                    "startDate": "2021-12-24",
                    "posterImage": {"original": "https://media.kitsu.io/jjk0.jpg"},
                }
            },
            {
                "attributes": {
                    "canonicalTitle": "Jujutsu Kaisen",
                    "titles": {"en": "Jujutsu Kaisen"},
                    "startDate": "2020-10-03",
                    "posterImage": {"original": "https://media.kitsu.io/jjk_hd.jpg"},
                }
            },
        ]
    }
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.get.return_value = httpx.Response(
        200,
        json=payload,
        request=httpx.Request("GET", "https://kitsu.io/api/edge/anime"),
    )
    url = await fetch_kitsu_poster_url("Jujutsu Kaisen", year=2020, http_client=mock_http)
    assert url == "https://media.kitsu.io/jjk_hd.jpg"


def test_needs_upscale_and_cap_dimensions() -> None:
    small = _png_bytes(460, 643)
    big = _png_bytes(1200, 1800)
    assert _needs_upscale(small, 1080)[0] is True
    assert _needs_upscale(big, 1080)[0] is False
    assert _needs_upscale(b"not-an-image", 1080)[0] is False

    huge = _png_bytes(3000, 4200)
    capped = _cap_dimensions(huge, max_dim=2400)
    with Image.open(io.BytesIO(capped)) as img:
        assert max(img.size) == 2400


async def test_enhance_image_bytes_skips_when_already_hd_or_binary_missing() -> None:
    hd = _png_bytes(1200, 1800)
    out_hd, mime_hd = await enhance_image_bytes(hd, mode="anime", min_width=1080)
    assert out_hd == hd and mime_hd is None

    small = _png_bytes(460, 643)
    with patch("bot.services.image_enhancer.resolve_realesrgan_bin", return_value=None):
        out_fb, mime_fb = await enhance_image_bytes(small, mode="anime", min_width=1080)
    assert out_fb == small and mime_fb is None


async def test_enhance_image_bytes_uses_upscaler_output() -> None:
    small = _png_bytes(460, 643)
    upscaled = _png_bytes(1840, 2572)
    with (
        patch(
            "bot.services.image_enhancer.resolve_realesrgan_bin",
            return_value=(Path("fake.exe"), Path("models")),
        ),
        patch(
            "bot.services.image_enhancer._run_upscale_sync",
            return_value=upscaled,
        ) as mock_run,
    ):
        out, mime = await enhance_image_bytes(small, mode="anime", min_width=1080)
    assert out == upscaled
    assert mime == "image/png"
    assert mock_run.called
