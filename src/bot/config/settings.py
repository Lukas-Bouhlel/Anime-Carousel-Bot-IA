"""Environment configuration loader."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings loaded from environment variables."""

    bot_token: str
    admin_ids: frozenset[int]
    db_path: str = "data/anime_carousel.db"
    timezone: str = "Europe/Paris"
    default_channel_id: str | None = None
    gemini_api_key: str | None = None
    gemini_text_model: str = "gemini-3.1-flash-lite"
    gemini_image_model: str = "gemini-3.1-flash-image"
    media_dir: str = "data/media"
    tiktok_client_key: str | None = None
    tiktok_client_secret: str | None = None
    tiktok_redirect_uri: str = "http://localhost:8080/callback"
    tiktok_access_token: str | None = None
    tiktok_refresh_token: str | None = None
    github_pages_base_url: str | None = None
    elevenlabs_api_key: str | None = None
    elevenlabs_voice_id: str = "TX3LPaxmHKxFdv7VOQHJ"
    elevenlabs_model_id: str = "eleven_multilingual_v2"
    nadeshiko_api_key: str | None = None


def _parse_admin_ids(raw: str) -> frozenset[int]:
    """Parse a comma-separated list of Telegram numeric user IDs."""
    cleaned = raw.strip()
    if not cleaned:
        return frozenset()
    ids: set[int] = set()
    for token in cleaned.split(","):
        part = token.strip()
        if not part:
            continue
        if not part.lstrip("-").isdigit():
            raise ValueError(f"Invalid ADMIN_IDS entry: {part!r} is not an integer.")
        ids.add(int(part))
    return frozenset(ids)


def load_settings(env_path: str | Path | None = None) -> Settings:
    """Load settings from optional `.env` file and process environment."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise ValueError("BOT_TOKEN is required and must not be empty.")

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    db_path = os.getenv("DB_PATH", "data/anime_carousel.db").strip() or "data/anime_carousel.db"
    timezone = os.getenv("TZ", "Europe/Paris").strip() or "Europe/Paris"
    raw_channel = os.getenv("DEFAULT_CHANNEL_ID", "").strip()
    default_channel_id = raw_channel or None
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip() or None
    gemini_text_model = (
        os.getenv("GEMINI_TEXT_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"
    )
    gemini_image_model = (
        os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip()
        or "gemini-3.1-flash-image"
    )
    media_dir = os.getenv("MEDIA_DIR", "data/media").strip() or "data/media"
    tiktok_client_key = os.getenv("TIKTOK_CLIENT_KEY", "").strip() or None
    tiktok_client_secret = os.getenv("TIKTOK_CLIENT_SECRET", "").strip() or None
    tiktok_redirect_uri = (
        os.getenv("TIKTOK_REDIRECT_URI", "http://localhost:8080/callback").strip()
        or "http://localhost:8080/callback"
    )
    tiktok_access_token = os.getenv("TIKTOK_ACCESS_TOKEN", "").strip() or None
    tiktok_refresh_token = os.getenv("TIKTOK_REFRESH_TOKEN", "").strip() or None
    github_pages_base_url = os.getenv("GITHUB_PAGES_BASE_URL", "").strip().rstrip("/") or None
    elevenlabs_api_key = os.getenv("ELEVEN_LABS_API_KEY", "").strip() or None
    elevenlabs_voice_id = (
        os.getenv("ELEVEN_LABS_VOICE_ID", "TX3LPaxmHKxFdv7VOQHJ").strip()
        or "TX3LPaxmHKxFdv7VOQHJ"
    )
    elevenlabs_model_id = (
        os.getenv("ELEVEN_LABS_MODEL_ID", "eleven_multilingual_v2").strip()
        or "eleven_multilingual_v2"
    )
    nadeshiko_api_key = os.getenv("NADESHIKO_API_KEY", "").strip() or None

    return Settings(
        bot_token=bot_token,
        admin_ids=admin_ids,
        db_path=db_path,
        timezone=timezone,
        default_channel_id=default_channel_id,
        gemini_api_key=gemini_api_key,
        gemini_text_model=gemini_text_model,
        gemini_image_model=gemini_image_model,
        media_dir=media_dir,
        tiktok_client_key=tiktok_client_key,
        tiktok_client_secret=tiktok_client_secret,
        tiktok_redirect_uri=tiktok_redirect_uri,
        tiktok_access_token=tiktok_access_token,
        tiktok_refresh_token=tiktok_refresh_token,
        github_pages_base_url=github_pages_base_url,
        elevenlabs_api_key=elevenlabs_api_key,
        elevenlabs_voice_id=elevenlabs_voice_id,
        elevenlabs_model_id=elevenlabs_model_id,
        nadeshiko_api_key=nadeshiko_api_key,
    )
