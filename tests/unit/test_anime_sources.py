"""Unit tests for AniList anime source client and multimodal enrichment."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from bot.models.slide import Category
from bot.services.ai_generator import GeminiCarouselGenerator, enrich_and_store_from_sources
from bot.services.anime_sources import (
    AniListClient,
    AnimeSourceError,
    RawAnimeItem,
    fetch_raw_items,
    score_funny_pil_image,
    score_image_quality,
    score_pil_image,
)
from bot.services.carousel_service import CarouselService


def _anilist_payload() -> dict[str, object]:
    return {
        "data": {
            "Page": {
                "media": [
                    {
                        "id": 154587,
                        "title": {"english": "Frieren", "romaji": "Sousou no Frieren"},
                        "description": "<b>Une épopée</b> mélancolique &amp; lumineuse.<br>Chef-d'œuvre.",
                        "averageScore": 91,
                        "seasonYear": 2023,
                        "siteUrl": "https://anilist.co/anime/154587",
                        "coverImage": {
                            "extraLarge": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/frieren.jpg",
                            "large": None,
                        },
                        "bannerImage": None,
                    }
                ]
            }
        }
    }


async def test_fetch_raw_items_parses_anilist_and_cleans_html() -> None:
    req = httpx.Request("POST", "https://graphql.anilist.co")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(200, json=_anilist_payload(), request=req)

    client = AniListClient(http_client=mock_http)
    items = await fetch_raw_items(Category.TOP_MOIS, limit=1, client=client)

    assert len(items) == 1
    assert items[0].title == "Frieren"
    assert items[0].raw_description == "Une épopée mélancolique & lumineuse. Chef-d'œuvre."
    assert items[0].score == 91
    assert mock_http.post.call_args.kwargs["json"]["variables"]["sort"] == ["TRENDING_DESC"]


async def test_download_image_rejects_non_http() -> None:
    client = AniListClient()
    with pytest.raises(AnimeSourceError, match="non-http"):
        await client.download_image("file:///etc/passwd")


async def test_download_image_wraps_remote_protocol_error() -> None:
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.get.side_effect = httpx.RemoteProtocolError("Server disconnected")
    client = AniListClient(http_client=mock_http)
    with pytest.raises(AnimeSourceError, match="Failed to download image"):
        await client.download_image("https://example.com/dropped.jpg")


async def test_enrich_and_store_from_sources_pipeline(
    service: CarouselService,
    tmp_path: Path,
) -> None:
    fake_jpg = b"\xff\xd8\xff\xe0fake-jpeg"
    source_http = AsyncMock(spec=httpx.AsyncClient)
    source_http.post.return_value = httpx.Response(
        200,
        json=_anilist_payload(),
        request=httpx.Request("POST", "https://graphql.anilist.co"),
    )
    source_http.get.return_value = httpx.Response(
        200,
        content=fake_jpg,
        headers={"content-type": "image/jpeg"},
        request=httpx.Request("GET", "https://s4.anilist.co/frieren.jpg"),
    )
    anilist = AniListClient(http_client=source_http)

    gemini_json = json.dumps(
        {
            "title": "Frieren domine le top",
            "description": "Une aventure bouleversante portée par Madhouse.",
            "key_points": ["Note 91/100", "Animation magistrale"],
            "image_prompt": "Vertical 9:16 enhanced anime poster, glowing twilight",
        }
    )
    gemini_http = AsyncMock(spec=httpx.AsyncClient)
    gemini_http.post.return_value = httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": gemini_json}]}}]},
        request=httpx.Request("POST", "https://generativelanguage.googleapis.com/test"),
    )
    generator = GeminiCarouselGenerator(
        api_key="test-key",
        media_dir=tmp_path,
        http_client=gemini_http,
    )

    created = await enrich_and_store_from_sources(
        service,
        generator,
        category=Category.TOP_MOIS,
        count=1,
        source_client=anilist,
    )

    assert len(created) == 1
    slide = created[0]
    assert slide.title == "Frieren domine le top"
    assert "• Note 91/100" in slide.description
    assert "Source : Frieren (anilist)" in slide.description
    assert slide.action_url == "https://anilist.co/anime/154587"
    assert slide.media_url is not None and Path(slide.media_url).read_bytes() == fake_jpg

    # Verify raw image was actually sent inline to Gemini multimodal
    sent_parts = gemini_http.post.call_args.kwargs["json"]["contents"][0]["parts"]
    assert any("inline_data" in p for p in sent_parts)


def _img_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 80, 160)).save(buf, format="JPEG")
    return buf.getvalue()


def test_score_image_quality_prefers_hd_portrait() -> None:
    hd_portrait = score_image_quality(900, 1400)
    small_thumb = score_image_quality(200, 300)
    wide_banner = score_image_quality(1600, 400)
    assert hd_portrait > wide_banner > small_thumb


def test_score_pil_image_penalizes_white_background_logo() -> None:
    white_card = Image.new("RGB", (900, 1400), (255, 255, 255))
    vibrant = Image.new("RGB", (900, 1400), (25, 35, 90))
    # Add colorful contrast block simulating real anime artwork
    for x in range(0, 450):
        for y in range(0, 700):
            vibrant.putpixel((x, y), (220, 70, 50))
    assert score_pil_image(vibrant) > score_pil_image(white_card) + 50.0


def test_score_funny_pil_image_prefers_single_frame_over_meme_strip() -> None:
    single = Image.new("RGB", (1280, 960), (40, 80, 140))
    meme_strip = Image.new("RGB", (900, 1650), (40, 80, 140))
    for img in (single, meme_strip):
        for x in range(0, img.width // 2):
            for y in range(0, img.height // 2):
                img.putpixel((x, y), (220, 90, 50))
    assert score_funny_pil_image(single) > score_funny_pil_image(meme_strip)
    assert score_funny_pil_image(Image.new("RGB", (200, 200), (80, 80, 80))) < 0


async def test_select_best_image_picks_latest_arc_hd_portrait() -> None:
    small_bytes = _img_bytes(300, 420)
    hd_portrait_bytes = _img_bytes(1000, 1500)

    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.get.side_effect = [
        httpx.Response(
            200,
            content=small_bytes,
            headers={"content-type": "image/jpeg"},
            request=httpx.Request("GET", "https://img.example/small.jpg"),
        ),
        httpx.Response(
            200,
            content=hd_portrait_bytes,
            headers={"content-type": "image/jpeg"},
            request=httpx.Request("GET", "https://img.example/hd_portrait.jpg"),
        ),
    ]

    client = AniListClient(http_client=mock_http)
    item = RawAnimeItem(
        source="anilist",
        title="Jujutsu Kaisen",
        raw_description="Culling Game",
        image_url="https://img.example/small.jpg",
        candidate_image_urls=(
            "https://img.example/small.jpg",
            "https://img.example/hd_portrait.jpg",
        ),
        main_character_name="Yuji Itadori",
    )

    chosen_bytes, mime = await client.select_best_image(item)
    assert chosen_bytes == hd_portrait_bytes
    assert mime == "image/jpeg"


async def test_parse_extracts_latest_sequel_and_main_character() -> None:
    payload: dict[str, object] = {
        "data": {
            "Page": {
                "media": [
                    {
                        "id": 1,
                        "title": {"english": "Demon Slayer"},
                        "description": "Arc",
                        "averageScore": 85,
                        "seasonYear": 2019,
                        "siteUrl": "https://anilist.co/anime/1",
                        "coverImage": {"extraLarge": "https://s4.anilist.co/s1.jpg", "large": None},
                        "bannerImage": None,
                        "characters": {
                            "edges": [
                                {
                                    "role": "MAIN",
                                    "node": {
                                        "name": {"full": "Tanjiro Kamado"},
                                        "image": {"large": "https://s4.anilist.co/tanjiro.jpg"},
                                    },
                                }
                            ]
                        },
                        "relations": {
                            "edges": [
                                {
                                    "relationType": "SEQUEL",
                                    "node": {
                                        "type": "ANIME",
                                        "seasonYear": 2025,
                                        "status": "RELEASING",
                                        "coverImage": {
                                            "extraLarge": "https://s4.anilist.co/arc_2025.jpg",
                                            "large": None,
                                        },
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        }
    }
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json=payload,
        request=httpx.Request("POST", "https://graphql.anilist.co"),
    )
    items = await AniListClient(http_client=mock_http).fetch_trending(limit=1)
    assert items[0].image_url == "https://s4.anilist.co/arc_2025.jpg"
    assert items[0].main_character_name == "Tanjiro Kamado"
    assert items[0].candidate_image_urls == (
        "https://s4.anilist.co/arc_2025.jpg",
        "https://s4.anilist.co/s1.jpg",
        "https://s4.anilist.co/tanjiro.jpg",
    )


async def test_long_running_anime_prioritizes_web_key_visual() -> None:
    key_visual_bytes = _img_bytes(1080, 1500)
    old_cover_bytes = _img_bytes(500, 700)

    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.get.side_effect = [
        httpx.Response(
            200,
            content=key_visual_bytes,
            headers={"content-type": "image/jpeg"},
            request=httpx.Request("GET", "https://anitrendz.net/one-piece-elbaph-key-visual.jpg"),
        ),
        httpx.Response(
            200,
            content=old_cover_bytes,
            headers={"content-type": "image/jpeg"},
            request=httpx.Request("GET", "https://s4.anilist.co/old-1999.jpg"),
        ),
    ]
    fake_search = lambda query, max_results: [  # noqa: E731
        "https://anitrendz.net/one-piece-elbaph-key-visual.jpg"
    ]

    client = AniListClient(http_client=mock_http, key_visual_search=fake_search)
    item = RawAnimeItem(
        source="anilist",
        title="ONE PIECE",
        raw_description="Long running",
        image_url="https://s4.anilist.co/old-1999.jpg",
        year=1999,
        candidate_image_urls=("https://s4.anilist.co/old-1999.jpg",),
    )

    chosen_bytes, mime = await client.select_best_image(item)
    assert chosen_bytes == key_visual_bytes
    assert mime == "image/jpeg"


async def test_fetch_by_sort_deduplicates_same_franchise() -> None:
    payload: dict[str, object] = {
        "data": {
            "Page": {
                "media": [
                    {
                        "id": 1,
                        "title": {"english": "Black Clover"},
                        "description": "Original",
                        "coverImage": {"extraLarge": "https://s4.anilist.co/bc1.jpg"},
                    },
                    {
                        "id": 2,
                        "title": {"english": "Black Clover: Season 2"},
                        "description": "Duplicate franchise",
                        "coverImage": {"extraLarge": "https://s4.anilist.co/bc2.jpg"},
                    },
                    {
                        "id": 3,
                        "title": {"english": "Frieren"},
                        "description": "Another anime",
                        "coverImage": {"extraLarge": "https://s4.anilist.co/fr.jpg"},
                    },
                ]
            }
        }
    }
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json=payload,
        request=httpx.Request("POST", "https://graphql.anilist.co"),
    )
    items = await AniListClient(http_client=mock_http).fetch_trending(limit=2)
    assert [i.title for i in items] == ["Black Clover", "Frieren"]
