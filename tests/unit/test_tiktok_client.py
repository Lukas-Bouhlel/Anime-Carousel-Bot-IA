"""Unit tests for TikTokClient (Content Posting API inbox draft upload)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from bot.handlers.studio import build_studio_actions_keyboard
from bot.models.slide import Category
from bot.services.tiktok_client import TikTokAPIError, TikTokClient
from bot.ui.keyboards import CALLBACK_MAX_BYTES


async def test_upload_draft_inits_and_puts_video(tmp_path: Path) -> None:
    video = tmp_path / "carousel.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json={
            "data": {
                "publish_id": "v_pub_123",
                "upload_url": "https://open-upload.tiktokapis.com/video/abc",
            },
            "error": {"code": "ok", "message": ""},
        },
        request=httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"),
    )
    mock_http.put.return_value = httpx.Response(
        201,
        request=httpx.Request("PUT", "https://open-upload.tiktokapis.com/video/abc"),
    )

    client = TikTokClient(access_token="tok_abc", http_client=mock_http)
    result = await client.upload_draft(video)

    assert result.publish_id == "v_pub_123"
    assert result.video_size == video.stat().st_size
    assert mock_http.post.await_count == 1
    assert mock_http.put.await_count == 1
    put_headers = mock_http.put.call_args.kwargs["headers"]
    assert put_headers["Content-Type"] == "video/mp4"
    assert put_headers["Content-Range"].startswith("bytes 0-")


async def test_init_raises_on_tiktok_error_code() -> None:
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json={"data": {}, "error": {"code": "access_token_invalid", "message": "Expired"}},
        request=httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"),
    )
    client = TikTokClient(access_token="expired", http_client=mock_http)
    with pytest.raises(TikTokAPIError, match="access_token_invalid"):
        await client.init_inbox_video_upload(1024)


async def test_refresh_access_token_updates_state() -> None:
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json={"access_token": "new_access", "refresh_token": "new_refresh"},
        request=httpx.Request("POST", "https://open.tiktokapis.com/v2/oauth/token/"),
    )
    client = TikTokClient(
        access_token="old",
        client_key="ck",
        client_secret="cs",
        refresh_token="rt",
        http_client=mock_http,
    )
    new_access, new_refresh = await client.refresh_access_token()
    assert (new_access, new_refresh) == ("new_access", "new_refresh")


def test_studio_actions_keyboard_with_tiktok_button_under_64_bytes() -> None:
    markup = build_studio_actions_keyboard(Category.TOP_MOIS)
    callbacks = [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]
    assert "s:ttp:tm" in callbacks
    assert "s:tt:tm" in callbacks
    assert all(len(c.encode("utf-8")) <= CALLBACK_MAX_BYTES for c in callbacks)


async def test_upload_photo_carousel_draft_sends_pull_from_url() -> None:
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json={
            "data": {"publish_id": "p_pub_456"},
            "error": {"code": "ok", "message": ""},
        },
        request=httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/content/init/"),
    )
    client = TikTokClient(access_token="tok_abc", http_client=mock_http)
    urls = [
        "https://lukas-bouhlel.github.io/Anime-Carousel-Bot-IA/slides/abc/slide_1.png",
        "https://lukas-bouhlel.github.io/Anime-Carousel-Bot-IA/slides/abc/slide_2.png",
    ]
    res = await client.upload_photo_carousel_draft(
        urls,
        title="Top Anime",
        description="Top Anime #anime",
    )
    assert res.publish_id == "p_pub_456"
    sent = mock_http.post.call_args.kwargs["json"]
    assert sent["media_type"] == "PHOTO"
    assert sent["post_mode"] == "MEDIA_UPLOAD"
    assert sent["source_info"]["photo_images"] == urls


async def test_init_inbox_video_upload_refreshes_on_401() -> None:
    req_init = httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/")
    req_tok = httpx.Request("POST", "https://open.tiktokapis.com/v2/oauth/token/")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [
        httpx.Response(401, json={"error": {"code": "access_token_invalid"}}, request=req_init),
        httpx.Response(200, json={"access_token": "fresh_tok", "refresh_token": "fresh_rt"}, request=req_tok),
        httpx.Response(
            200,
            json={
                "data": {"publish_id": "v_pub_retry", "upload_url": "https://upload.example/1"},
                "error": {"code": "ok"},
            },
            request=req_init,
        ),
    ]
    client = TikTokClient(
        access_token="expired",
        client_key="ck",
        client_secret="cs",
        refresh_token="rt",
        http_client=mock_http,
    )
    res = await client.init_inbox_video_upload(2048)
    assert res.publish_id == "v_pub_retry"
    assert mock_http.post.await_count == 3


async def test_init_inbox_video_upload_surfaces_pending_draft_limit_400() -> None:
    req_init = httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        400,
        json={"error": {"code": "spam_risk_too_many_pending_share", "message": "spam_risk_too_many_pending_share"}},
        request=req_init,
    )
    client = TikTokClient(access_token="tok_ok", http_client=mock_http)
    with pytest.raises(TikTokAPIError, match="Trop de brouillons TikTok en attente"):
        await client.init_inbox_video_upload(2048)
