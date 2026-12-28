"""Application entrypoint, dependency wiring, preflight checks, and polling startup."""

from __future__ import annotations

import atexit
import logging
import os
import signal
from pathlib import Path

from telegram.ext import Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from bot.config.settings import Settings, load_settings
from bot.handlers.admin import (
    AI_GENERATOR_KEY,
    SETTINGS_KEY,
    add_slide_command,
    del_slide_command,
    generate_command,
    list_slides_command,
    publish_now_command,
)
from bot.handlers.callbacks import carousel_callback
from bot.handlers.dilemma_handler import handle_dilemma_music_text
from bot.handlers.commands import (
    SERVICE_KEY,
    carousel_command,
    categories_command,
    help_command,
    start_command,
)
from bot.handlers.studio import (
    MEDIA_HOST_KEY,
    SLIDE_RENDERER_KEY,
    TIKTOK_CLIENT_KEY,
    VIDEO_BUILDER_KEY,
    studio_callback,
    studio_command,
)
from bot.handlers.studio_formats import ELEVENLABS_CLIENT_KEY, handle_actu30_search_text
from bot.handlers.trial_handler import (
    NADESHIKO_API_KEY_DATA,
    handle_trial_text,
    handle_trial_vo_upload,
)
from bot.jobs.scheduler import register_jobs
from bot.repositories.sqlite_repo import SQLiteRepository
from bot.services.ai_generator import GeminiCarouselGenerator
from bot.services.carousel_service import CarouselService
from bot.services.elevenlabs_client import ElevenLabsClient
from bot.services.github_pages_host import GitHubPagesHost
from bot.services.slide_renderer import SlideRenderer
from bot.services.tiktok_client import TikTokClient
from bot.services.video_builder import CarouselVideoBuilder, VideoBuildError, resolve_ffmpeg_bin

logger = logging.getLogger(__name__)
_PID_FILE = Path("data/bot.pid")


def _terminate_old_instance(pid_file: Path) -> int | None:
    """Terminate a previously running bot instance recorded in `pid_file`."""
    if not pid_file.is_file():
        return None
    try:
        old_pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if old_pid <= 0 or old_pid == os.getpid():
        return None
    try:
        os.kill(old_pid, signal.SIGTERM)
        logger.warning("Stopped previous bot instance (PID %s).", old_pid)
        return old_pid
    except OSError:
        return None


def _acquire_single_instance(pid_file: Path = _PID_FILE) -> None:
    """Ensure only one `bot.main` instance runs at a time."""
    _terminate_old_instance(pid_file)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    current_pid = os.getpid()
    pid_file.write_text(str(current_pid), encoding="utf-8")

    def _cleanup() -> None:
        try:
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(current_pid):
                pid_file.unlink()
        except OSError:
            pass

    atexit.register(_cleanup)


def run_preflight(settings: Settings) -> None:
    """Run startup checks and print a clear green/warn status banner."""
    _acquire_single_instance()
    checks: list[tuple[str, bool, str]] = [
        ("Instance unique", True, f"PID {os.getpid()} (lock {_PID_FILE})"),
        ("ADMIN_IDS", bool(settings.admin_ids), f"{len(settings.admin_ids)} admin(s)"),
        ("SQLite", True, settings.db_path),
        ("Canal Telegram", bool(settings.default_channel_id), settings.default_channel_id or "non défini"),
        ("Gemini AI", bool(settings.gemini_api_key), settings.gemini_text_model if settings.gemini_api_key else "GEMINI_API_KEY manquante"),
        ("ElevenLabs TTS", bool(settings.elevenlabs_api_key), settings.elevenlabs_model_id if settings.elevenlabs_api_key else "ELEVEN_LABS_API_KEY manquante"),
        ("Nadeshiko VO API", bool(settings.nadeshiko_api_key), "configurée" if settings.nadeshiko_api_key else "NADESHIKO_API_KEY manquante"),
        ("TikTok Draft API", bool(settings.tiktok_access_token), "configurée" if settings.tiktok_access_token else "TIKTOK_ACCESS_TOKEN manquant"),
    ]
    try:
        ffmpeg_path = resolve_ffmpeg_bin()
        checks.append(("FFmpeg", True, ffmpeg_path))
    except VideoBuildError:
        checks.append(("FFmpeg", False, "introuvable (winget install Gyan.FFmpeg)"))

    lines = ["=== Preflight anime_carousel_bot ==="]
    for label, ok, detail in checks:
        icon = "[OK]" if ok else "[WARN]"
        lines.append(f"  {icon} {label:<18} {detail}")
    lines.append("====================================")
    logger.info("\n%s", "\n".join(lines))


def build_application(settings: Settings) -> Application:  # type: ignore[type-arg]
    """Wire repository, service, handlers, and scheduled jobs into a PTB Application."""
    repo = SQLiteRepository(settings.db_path)
    repo.init_schema()

    service = CarouselService(repo)
    service.seed_defaults()

    application = ApplicationBuilder().token(settings.bot_token).build()
    application.bot_data[SETTINGS_KEY] = settings
    application.bot_data[SERVICE_KEY] = service
    application.bot_data["repository"] = repo
    application.bot_data[SLIDE_RENDERER_KEY] = SlideRenderer(media_dir=settings.media_dir)
    application.bot_data[VIDEO_BUILDER_KEY] = CarouselVideoBuilder()
    if settings.tiktok_access_token:
        application.bot_data[TIKTOK_CLIENT_KEY] = TikTokClient(
            access_token=settings.tiktok_access_token,
            client_key=settings.tiktok_client_key,
            client_secret=settings.tiktok_client_secret,
            refresh_token=settings.tiktok_refresh_token,
            env_path=Path(".env"),
        )
    if settings.github_pages_base_url:
        application.bot_data[MEDIA_HOST_KEY] = GitHubPagesHost(
            base_url=settings.github_pages_base_url,
            repo_root=Path.cwd(),
        )
    if settings.gemini_api_key:
        application.bot_data[AI_GENERATOR_KEY] = GeminiCarouselGenerator(
            api_key=settings.gemini_api_key,
            text_model=settings.gemini_text_model,
            image_model=settings.gemini_image_model,
            media_dir=settings.media_dir,
        )
    if settings.nadeshiko_api_key:
        application.bot_data[NADESHIKO_API_KEY_DATA] = settings.nadeshiko_api_key
    if settings.elevenlabs_api_key:
        application.bot_data[ELEVENLABS_CLIENT_KEY] = ElevenLabsClient(
            api_key=settings.elevenlabs_api_key,
            voice_id=settings.elevenlabs_voice_id,
            model_id=settings.elevenlabs_model_id,
        )

    # Public commands
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("carousel", carousel_command))
    application.add_handler(CommandHandler("categories", categories_command))
    application.add_handler(CommandHandler("help", help_command))

    # Admin commands
    application.add_handler(CommandHandler("studio", studio_command))
    application.add_handler(CommandHandler("generate", generate_command))
    application.add_handler(CommandHandler("add_slide", add_slide_command))
    application.add_handler(CommandHandler("list_slides", list_slides_command))
    application.add_handler(CommandHandler("del_slide", del_slide_command))
    application.add_handler(CommandHandler("publish_now", publish_now_command))

    # Inline keyboard callbacks (studio prefix first)
    application.add_handler(CallbackQueryHandler(studio_callback, pattern=r"^s:"))
    application.add_handler(CallbackQueryHandler(carousel_callback))
    # Admin text search reply for '🔍 Rechercher un anime' in s:actu30
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_actu30_search_text))
    # Admin YouTube music link reply for '🔴 Dilemmes Anime (Choix %)' (separate group so both run)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_dilemma_music_text), group=1)
    # Admin custom character text & optional manual VO MP3 upload for '⚖️ Le Procès d'anime'
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_trial_text), group=2)
    application.add_handler(
        MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, handle_trial_vo_upload),
        group=3,
    )

    # Scheduled jobs
    register_jobs(application.job_queue)
    return application


def main() -> None:
    """Load configuration and start polling."""
    logging.basicConfig(
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        level=logging.INFO,
    )
    # Prevent httpx from logging full Telegram API URLs containing BOT_TOKEN
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    run_preflight(settings)
    app = build_application(settings)
    logger.info("Starting anime_carousel_bot (db=%s)", settings.db_path)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
