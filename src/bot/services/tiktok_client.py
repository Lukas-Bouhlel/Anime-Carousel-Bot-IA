"""Async TikTok Content Posting API client (Draft / Inbox upload mode)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

TIKTOK_API_BASE: Final[str] = "https://open.tiktokapis.com"
TIKTOK_INBOX_INIT_URL: Final[str] = f"{TIKTOK_API_BASE}/v2/post/publish/inbox/video/init/"
TIKTOK_CONTENT_INIT_URL: Final[str] = f"{TIKTOK_API_BASE}/v2/post/publish/content/init/"
TIKTOK_TOKEN_URL: Final[str] = f"{TIKTOK_API_BASE}/v2/oauth/token/"
MAX_SINGLE_CHUNK_BYTES: Final[int] = 64 * 1024 * 1024  # 64 MB


class TikTokAPIError(RuntimeError):
    """Raised when a TikTok API request fails."""


@dataclass(frozen=True, slots=True)
class TikTokDraftResult:
    """Result of uploading an MP4 carousel draft into TikTok's inbox."""

    publish_id: str
    upload_url: str
    video_size: int


def _update_env_tokens(env_path: Path, access_token: str, refresh_token: str | None) -> None:
    """Persist rotated TikTok OAuth tokens back into `.env` without touching other lines."""
    if not env_path.is_file():
        return
    content = env_path.read_text(encoding="utf-8")
    content = re.sub(
        r"^TIKTOK_ACCESS_TOKEN=.*$",
        f"TIKTOK_ACCESS_TOKEN={access_token}",
        content,
        flags=re.MULTILINE,
    )
    if refresh_token:
        content = re.sub(
            r"^TIKTOK_REFRESH_TOKEN=.*$",
            f"TIKTOK_REFRESH_TOKEN={refresh_token}",
            content,
            flags=re.MULTILINE,
        )
    env_path.write_text(content, encoding="utf-8")


def _raise_tiktok_http_error(response: httpx.Response, label: str) -> None:
    """Surface TikTok's JSON `error.code` (e.g. pending draft limit) instead of bare HTTP 400."""
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = str(body["error"].get("code") or "").strip()
        msg = str(body["error"].get("message") or "").strip()
        if code == "spam_risk_too_many_pending_share":
            raise TikTokAPIError(
                "Trop de brouillons TikTok en attente : ouvre TikTok, publie ou supprime des brouillons dans ta boîte puis réessaie."
            )
        if code and code != "ok":
            raise TikTokAPIError(f"TikTok API error ({code}): {msg or code}")
    try:
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise TikTokAPIError(f"{label}: {exc}") from exc


class TikTokClient:
    """Uploads MP4 videos as TikTok drafts via `inbox/video/init/` (`video.upload` scope)."""

    def __init__(
        self,
        *,
        access_token: str,
        client_key: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        env_path: Path | None = None,
    ) -> None:
        if not access_token.strip():
            raise ValueError("TIKTOK_ACCESS_TOKEN must not be empty.")
        self._access_token = access_token.strip()
        self._client_key = client_key.strip() if client_key else None
        self._client_secret = client_secret.strip() if client_secret else None
        self._refresh_token = refresh_token.strip() if refresh_token else None
        self._external_client = http_client
        self._env_path = env_path

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }

    async def init_inbox_video_upload(self, video_size: int) -> TikTokDraftResult:
        """Request a TikTok draft upload URL for an MP4 of `video_size` bytes."""
        if video_size <= 0:
            raise TikTokAPIError("Video file is empty.")
        if video_size > MAX_SINGLE_CHUNK_BYTES:
            raise TikTokAPIError("Video exceeds 64 MB single-chunk upload limit.")

        body: dict[str, Any] = {
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": video_size,
                "chunk_size": video_size,
                "total_chunk_count": 1,
            }
        }
        async def _post_init() -> httpx.Response:
            if self._external_client is not None:
                return await self._external_client.post(
                    TIKTOK_INBOX_INIT_URL,
                    headers=self._auth_headers(),
                    json=body,
                    timeout=30.0,
                )
            async with httpx.AsyncClient() as client:
                return await client.post(
                    TIKTOK_INBOX_INIT_URL,
                    headers=self._auth_headers(),
                    json=body,
                    timeout=30.0,
                )

        response = await _post_init()
        if (
            response.status_code == 401
            and self._client_key
            and self._client_secret
            and self._refresh_token
        ):
            await self.refresh_access_token()
            response = await _post_init()

        _raise_tiktok_http_error(response, "TikTok init HTTP error")

        payload = response.json()
        if not isinstance(payload, dict):
            raise TikTokAPIError("Unexpected TikTok init response format.")

        err = payload.get("error") or {}
        if isinstance(err, dict) and err.get("code") not in {None, "ok"}:
            raise TikTokAPIError(f"TikTok API error ({err.get('code')}): {err.get('message')}")

        data = payload.get("data") or {}
        publish_id = str(data.get("publish_id", "")).strip()
        upload_url = str(data.get("upload_url", "")).strip()
        if not publish_id or not upload_url:
            raise TikTokAPIError("TikTok init response missing publish_id or upload_url.")

        return TikTokDraftResult(
            publish_id=publish_id,
            upload_url=upload_url,
            video_size=video_size,
        )

    async def upload_photo_carousel_draft(
        self,
        photo_urls: Sequence[str],
        *,
        title: str,
        description: str = "",
    ) -> TikTokDraftResult:
        """Create a swipeable TikTok Photo Carousel draft via `PULL_FROM_URL`."""
        cleaned_urls = [u.strip() for u in photo_urls if u.strip().startswith("https://")]
        if not cleaned_urls:
            raise TikTokAPIError("At least one public HTTPS photo URL is required.")
        if len(cleaned_urls) > 35:
            raise TikTokAPIError("TikTok photo carousels support at most 35 images.")

        body: dict[str, Any] = {
            "post_info": {
                "title": title.strip()[:90],
                "description": description.strip()[:4000],
            },
            "source_info": {
                "source": "PULL_FROM_URL",
                "photo_cover_index": 0,
                "photo_images": cleaned_urls,
            },
            "post_mode": "MEDIA_UPLOAD",
            "media_type": "PHOTO",
        }
        async def _post_init() -> httpx.Response:
            if self._external_client is not None:
                return await self._external_client.post(
                    TIKTOK_CONTENT_INIT_URL,
                    headers=self._auth_headers(),
                    json=body,
                    timeout=30.0,
                )
            async with httpx.AsyncClient() as client:
                return await client.post(
                    TIKTOK_CONTENT_INIT_URL,
                    headers=self._auth_headers(),
                    json=body,
                    timeout=30.0,
                )

        response = await _post_init()
        if (
            response.status_code == 401
            and self._client_key
            and self._client_secret
            and self._refresh_token
        ):
            await self.refresh_access_token()
            response = await _post_init()
        _raise_tiktok_http_error(response, "TikTok photo init HTTP error")

        payload = response.json()
        if not isinstance(payload, dict):
            raise TikTokAPIError("Unexpected TikTok photo init response format.")

        err = payload.get("error") or {}
        if isinstance(err, dict) and err.get("code") not in {None, "ok"}:
            raise TikTokAPIError(f"TikTok API error ({err.get('code')}): {err.get('message')}")

        data = payload.get("data") or {}
        publish_id = str(data.get("publish_id", "")).strip()
        if not publish_id:
            raise TikTokAPIError("TikTok photo init response missing publish_id.")

        return TikTokDraftResult(
            publish_id=publish_id,
            upload_url=cleaned_urls[0],
            video_size=len(cleaned_urls),
        )

    async def upload_video_file(self, video_path: Path, upload_url: str) -> None:
        """PUT the raw MP4 bytes to TikTok's pre-signed `upload_url`."""
        video_bytes = video_path.read_bytes()
        size = len(video_bytes)
        headers = {
            "Content-Type": "video/mp4",
            "Content-Length": str(size),
            "Content-Range": f"bytes 0-{size - 1}/{size}",
        }
        if self._external_client is not None:
            response = await self._external_client.put(
                upload_url,
                headers=headers,
                content=video_bytes,
                timeout=120.0,
            )
        else:
            async with httpx.AsyncClient() as client:
                response = await client.put(
                    upload_url,
                    headers=headers,
                    content=video_bytes,
                    timeout=120.0,
                )
        try:
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise TikTokAPIError(f"TikTok video upload HTTP error: {exc}") from exc

    async def upload_draft(self, video_path: str | Path) -> TikTokDraftResult:
        """Initialize and upload an MP4 video directly into TikTok drafts (inbox)."""
        path = Path(video_path)
        if not path.is_file():
            raise TikTokAPIError(f"Video file not found: {path}")
        result = await self.init_inbox_video_upload(path.stat().st_size)
        await self.upload_video_file(path, result.upload_url)
        return result

    async def refresh_access_token(self) -> tuple[str, str | None]:
        """Refresh the OAuth2 access token using `refresh_token`."""
        if not self._client_key or not self._client_secret or not self._refresh_token:
            raise TikTokAPIError(
                "TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET and TIKTOK_REFRESH_TOKEN are required."
            )
        data = {
            "client_key": self._client_key,
            "client_secret": self._client_secret,
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if self._external_client is not None:
            response = await self._external_client.post(
                TIKTOK_TOKEN_URL,
                headers=headers,
                data=data,
                timeout=20.0,
            )
        else:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    TIKTOK_TOKEN_URL,
                    headers=headers,
                    data=data,
                    timeout=20.0,
                )
        try:
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise TikTokAPIError(f"TikTok token refresh HTTP error: {exc}") from exc

        payload = response.json()
        if not isinstance(payload, dict):
            raise TikTokAPIError("Unexpected TikTok token refresh response format.")
        new_access = str(payload.get("access_token", "")).strip()
        new_refresh = str(payload.get("refresh_token", "")).strip() or None
        if not new_access:
            err_code = str(payload.get("error", "")).strip()
            err_desc = str(payload.get("error_description", "")).strip()
            if err_code:
                hint = (
                    " Relance `python scripts/tiktok_auth.py` pour te reconnecter."
                    if err_code == "invalid_grant"
                    else ""
                )
                raise TikTokAPIError(
                    f"TikTok token refresh failed ({err_code}: {err_desc}).{hint}"
                )
            raise TikTokAPIError("TikTok token refresh response missing access_token.")
        self._access_token = new_access
        if new_refresh:
            self._refresh_token = new_refresh
        if self._env_path is not None:
            _update_env_tokens(self._env_path, new_access, new_refresh)
        return new_access, new_refresh
