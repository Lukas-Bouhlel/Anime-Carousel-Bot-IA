"""Business logic services package."""

from bot.services.ai_generator import (
    AIGenerationError,
    EnrichedSlideDraft,
    GeminiCarouselGenerator,
    GeneratedSlideDraft,
    enrich_and_store_from_sources,
    generate_and_store_carousel,
)
from bot.services.anime_sources import (
    AniListClient,
    AnimeSourceError,
    RawAnimeItem,
    fetch_raw_items,
)
from bot.services.carousel_service import (
    CarouselService,
    SlideNotFoundError,
    ValidationError,
)
from bot.services.github_pages_host import GitHubPagesHost, MediaHostError
from bot.services.slide_renderer import SlideRenderer, SlideRenderInput
from bot.services.tiktok_client import TikTokAPIError, TikTokClient, TikTokDraftResult
from bot.services.video_builder import (
    CarouselVideoBuilder,
    VideoBuildError,
    build_ffmpeg_command,
    list_music_tracks,
    match_anime_music,
    resolve_ffmpeg_bin,
)

__all__ = [
    "AIGenerationError",
    "AniListClient",
    "AnimeSourceError",
    "CarouselService",
    "CarouselVideoBuilder",
    "EnrichedSlideDraft",
    "GeminiCarouselGenerator",
    "GeneratedSlideDraft",
    "GitHubPagesHost",
    "MediaHostError",
    "RawAnimeItem",
    "SlideNotFoundError",
    "SlideRenderInput",
    "SlideRenderer",
    "TikTokAPIError",
    "TikTokClient",
    "TikTokDraftResult",
    "ValidationError",
    "VideoBuildError",
    "build_ffmpeg_command",
    "enrich_and_store_from_sources",
    "fetch_raw_items",
    "generate_and_store_carousel",
    "list_music_tracks",
    "match_anime_music",
    "resolve_ffmpeg_bin",
]
