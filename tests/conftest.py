"""Shared pytest fixtures: SQLite :memory: DB and lightweight Telegram fakes."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config.settings import Settings
from bot.handlers.admin import SETTINGS_KEY
from bot.handlers.commands import SERVICE_KEY
from bot.repositories.sqlite_repo import SQLiteRepository
from bot.services.carousel_service import CarouselService


@pytest.fixture()
def repo() -> Generator[SQLiteRepository, None, None]:
    """Fresh in-memory SQLite repository per test."""
    repository = SQLiteRepository(":memory:")
    repository.init_schema()
    try:
        yield repository
    finally:
        repository.close()


@pytest.fixture()
def service(repo: SQLiteRepository) -> CarouselService:
    """CarouselService wired to the in-memory repository."""
    return CarouselService(repo)


@pytest.fixture()
def settings() -> Settings:
    """Test settings with a configured channel and non-hardcoded admin ID."""
    return Settings(
        bot_token="test-token",
        admin_ids=frozenset({1001}),
        db_path=":memory:",
        timezone="Europe/Paris",
        default_channel_id="@anime_test_channel",
    )


@dataclass
class FakeBot:
    """Minimal async Telegram Bot fake for scheduler tests."""

    send_message: AsyncMock = field(default_factory=AsyncMock)
    send_photo: AsyncMock = field(default_factory=AsyncMock)
    edit_message_text: AsyncMock = field(default_factory=AsyncMock)


@pytest.fixture()
def fake_bot() -> FakeBot:
    bot = FakeBot()
    bot.send_message.return_value = SimpleNamespace(chat_id=-10042, message_id=99)
    bot.send_photo.return_value = SimpleNamespace(chat_id=-10042, message_id=100)
    return bot


@pytest.fixture()
def fake_context(
    service: CarouselService,
    settings: Settings,
    fake_bot: FakeBot,
) -> SimpleNamespace:
    """Minimal ContextTypes.DEFAULT_TYPE substitute."""
    return SimpleNamespace(
        bot=fake_bot,
        bot_data={
            SERVICE_KEY: service,
            SETTINGS_KEY: settings,
        },
        args=[],
    )
