"""Unit tests for GeminiCarouselGenerator and generate_and_store_carousel."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from bot.models.slide import Category
from bot.services.ai_generator import (
    AIGenerationError,
    GeminiCarouselGenerator,
    generate_and_store_carousel,
)
from bot.services.carousel_service import CarouselService


def _mock_response(payload: dict[str, object], status_code: int = 200) -> httpx.Response:
    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/test")
    return httpx.Response(status_code=status_code, json=payload, request=request)


async def test_generate_and_store_carousel_saves_local_image(
    service: CarouselService,
    tmp_path: Path,
) -> None:
    drafts_json = json.dumps(
        [
            {
                "title": "Frieren S2",
                "description": "Le voyage reprend avec une animation sublime.",
                "image_prompt": "Vibrant anime fantasy landscape, no text",
            }
        ]
    )
    fake_png = b"\x89PNG\r\n\x1a\nfake"
    b64_png = base64.b64encode(fake_png).decode("ascii")

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post.side_effect = [
        _mock_response({"candidates": [{"content": {"parts": [{"text": drafts_json}]}}]}),
        _mock_response({"predictions": [{"bytesBase64Encoded": b64_png}]}),
    ]

    gen = GeminiCarouselGenerator(
        api_key="test-key",
        media_dir=tmp_path,
        http_client=mock_client,
    )
    created = await generate_and_store_carousel(
        service,
        gen,
        category=Category.TOP_MOIS,
        topic="fantasy",
        count=1,
        with_images=True,
    )

    assert len(created) == 1
    assert created[0].title == "Frieren S2"
    assert created[0].media_url is not None
    saved = Path(created[0].media_url)
    assert saved.is_file()
    assert saved.read_bytes() == fake_png


async def test_generate_image_failure_falls_back_to_text_only(
    service: CarouselService,
    tmp_path: Path,
) -> None:
    drafts_json = json.dumps(
        [{"title": "Actu Anime", "description": "Annonce officielle.", "image_prompt": "prompt"}]
    )
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post.side_effect = [
        _mock_response({"candidates": [{"content": {"parts": [{"text": drafts_json}]}}]}),
        _mock_response({"error": "quota"}, status_code=429),
    ]

    gen = GeminiCarouselGenerator(api_key="test-key", media_dir=tmp_path, http_client=mock_client)
    created = await generate_and_store_carousel(service, gen, category=Category.ACTUS, count=1)

    assert len(created) == 1
    assert created[0].media_url is None


async def test_generate_slides_raises_on_invalid_json(tmp_path: Path) -> None:
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post.return_value = _mock_response(
        {"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]}
    )
    gen = GeminiCarouselGenerator(api_key="test-key", media_dir=tmp_path, http_client=mock_client)

    with pytest.raises(AIGenerationError, match="Invalid JSON"):
        await gen.generate_slides(category=Category.ANECDOTE, count=1)
