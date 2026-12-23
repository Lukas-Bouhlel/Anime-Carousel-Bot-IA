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
from bot.services.monthly_releases import (
    RELEASES_PER_SLIDE,
    ReleaseEntry,
    fetch_all_month_releases,
    merge_and_filter_releases,
    paginate_releases,
)
from bot.services.monthly_renderer import MonthlySlideRenderer
from bot.services.movie_announcement import (
    MovieAnnouncement,
    MovieSlideRenderer,
    download_movie_images,
    fetch_upcoming_movies,
)
from bot.services.slide_renderer import SlideRenderer, SlideRenderInput
from bot.services.tiktok_client import TikTokAPIError, TikTokClient, TikTokDraftResult
from bot.services.tribute_service import (
    TributeCandidate,
    TributeSlideRenderer,
    fetch_today_tributes,
    format_french_date,
    parse_ann_tributes,
)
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
    "MonthlySlideRenderer",
    "MovieAnnouncement",
    "MovieSlideRenderer",
    "RELEASES_PER_SLIDE",
    "RawAnimeItem",
    "ReleaseEntry",
    "SlideNotFoundError",
    "SlideRenderInput",
    "SlideRenderer",
    "TikTokAPIError",
    "TikTokClient",
    "TikTokDraftResult",
    "TributeCandidate",
    "TributeSlideRenderer",
    "ValidationError",
    "VideoBuildError",
    "build_ffmpeg_command",
    "download_movie_images",
    "enrich_and_store_from_sources",
    "fetch_all_month_releases",
    "fetch_raw_items",
    "fetch_today_tributes",
    "fetch_upcoming_movies",
    "format_french_date",
    "generate_and_store_carousel",
    "list_music_tracks",
    "match_anime_music",
    "merge_and_filter_releases",
    "paginate_releases",
    "parse_ann_tributes",
    "resolve_ffmpeg_bin",
]
