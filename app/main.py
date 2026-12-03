"""FastAPI application entry-point.

Configures the app, lifespan events (DB + service init), and router mounting.
"""

import logging

from app.logger import setup_root_logging

setup_root_logging()

logging.basicConfig(level=logging.INFO)
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings
from app.database import close_db, connect_db

# Services – initialised during lifespan, accessible to routers.
r2_service = None
youtube_service_manager = None
instagram_service_manager = None
gemini_service = None
_auto_publisher_task = None
_youtube_uploader_task = None
_velocity_booster_task = None
_comment_analysis_task = None
_comment_reply_task = None
_sync_analysis_task = None
_growth_tracking_task = None
_storage_usage_task = None
_daily_digest_task = None
_pin_email_task = None
_metrics_persistence_task = None
_batch_analysis_task = None
_retention_analysis_task = None
_source_import_task = None
_auto_scheduler_task = None
_post_publisher_task = None
_threads_publisher_task = None
_threads_token_task = None
_comment_dm_task = None
_comment_collector_task = None
_voted_city_task = None
_city_requester_task = None
_city_catalog_task = None
_fallback_video_task = None
_comment_log_task = None
_dm_catch_up_task = None
_comment_ai_reply_task = None

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    """Startup / shutdown lifecycle manager.

    - Connects to MongoDB and creates indexes.
    - Initialises R2, YouTube, and Gemini service singletons.
    - On shutdown, closes the database connection.
    """
    global r2_service, youtube_service_manager, instagram_service_manager, gemini_service

    settings = get_settings()

    # ---- Database ----
    db = await connect_db(settings.MONGODB_URI, settings.MONGODB_DB_NAME)
    logger.info("Connected to MongoDB (%s)", settings.MONGODB_DB_NAME)

    import asyncio

    from app.services.ai_call_logger import bind_ai_logger_db
    from app.services.error_reporting import (
        bind_error_queue_db,
        create_monitored_task,
        install_loop_exception_handler,
        report_error,
    )

    bind_error_queue_db(db)
    bind_ai_logger_db(db)
    install_loop_exception_handler()

    # ---- R2 ----
    from app.services.r2 import R2Service

    r2_service = R2Service(
        endpoint_url=settings.R2_ENDPOINT_URL,
        access_key_id=settings.R2_ACCESS_KEY_ID,
        secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        bucket_name=settings.R2_BUCKET_NAME,
    )
    logger.info("R2 service initialised")

    # ---- YouTube (per-channel token manager, tokens stored in DB) ----
    from app.services.youtube import YouTubeServiceManager

    youtube_service_manager = YouTubeServiceManager(
        db=db,
        client_id=settings.YOUTUBE_CLIENT_ID,
        client_secret=settings.YOUTUBE_CLIENT_SECRET,
    )
    logger.info("YouTube service manager initialised (DB-backed tokens)")

    # ---- Instagram (per-channel token manager, tokens stored in DB) ----
    from app.services.instagram import InstagramServiceManager

    instagram_service_manager = InstagramServiceManager(
        db=db,
        app_id=settings.INSTAGRAM_APP_ID,
        app_secret=settings.INSTAGRAM_APP_SECRET,
    )
    logger.info("Instagram service manager initialised (DB-backed tokens)")

    # ---- Gemini ----
    from app.services.gemini import GeminiService

    # Project and location are the gateway's business now — it owns the Vertex
    # credentials and the routing.
    gemini_service = GeminiService()
    logger.info("Gemini service initialised")

    # ---- Background auto-publisher (Instagram scheduled reels) ----
    from app.services.auto_publisher import run_auto_publisher

    global \
        _auto_publisher_task, \
        _youtube_uploader_task, \
        _comment_analysis_task, \
        _comment_reply_task, \
        _sync_analysis_task
    _auto_publisher_task = create_monitored_task(
        run_auto_publisher(db, r2_service),
        feature="Background: Instagram auto-publisher",
    )
    logger.info("Background auto-publisher (Instagram) started")

    # ---- Background YouTube uploader (queued YouTube videos) ----
    from app.services.youtube_uploader import run_youtube_uploader

    _youtube_uploader_task = create_monitored_task(
        run_youtube_uploader(db, r2_service),
        feature="Background: YouTube uploader",
    )
    logger.info("Background YouTube uploader started")

    # ---- Background Velocity Booster (auto-boost pace if engagement low) ----
    from app.services.velocity_booster import run_velocity_booster

    _velocity_booster_task = create_monitored_task(
        run_velocity_booster(db, youtube_service_manager, instagram_service_manager, gemini_service),
        feature="Background: Velocity booster",
    )

    logger.info("Background Velocity Booster started")

    # ---- Background comment analysis cron (24-hour cycle) ----
    from app.services.comment_analysis_cron import run_comment_analysis_cron

    _comment_analysis_task = create_monitored_task(
        run_comment_analysis_cron(db, youtube_service_manager, instagram_service_manager, gemini_service),
        feature="Background: Comment analysis cron",
    )
    logger.info("Background comment analysis cron started")

    # ---- Background metrics persistence (every hour) ----
    from app.services.metrics import metrics_service

    async def run_metrics_persistence():
        while True:
            await asyncio.sleep(3600)  # 1 hour
            try:
                await metrics_service.persist_snapshot(db)
            except Exception as e:
                logger.error(f"Failed to persist metrics: {e}")
                await report_error(
                    feature="Background: Metrics persistence",
                    message=f"Failed to persist metrics snapshot: {e!s}",
                    exception=e,
                )

    global _metrics_persistence_task
    _metrics_persistence_task = create_monitored_task(
        run_metrics_persistence(),
        feature="Background: Metrics persistence loop",
    )
    logger.info("Background metrics persistence started")

    # ---- Background comment reply cron (every 6 hours) ----
    from app.services.comment_reply_cron import run_comment_reply_cron

    _comment_reply_task = create_monitored_task(
        run_comment_reply_cron(db, youtube_service_manager, instagram_service_manager, gemini_service),
        feature="Background: Comment reply cron",
    )
    logger.info("Background comment reply cron started")

    # ---- Background trial-reel graduation checks (state lives in Mongo, so restarts resume) ----
    from app.services.trial_graduation_cron import run_trial_graduation_cron

    _trial_graduation_task = create_monitored_task(
        run_trial_graduation_cron(db, instagram_service_manager),
        feature="Background: Trial graduation cron",
    )
    logger.info("Background trial graduation cron started")

    # ---- Background auto-sync + analysis cron (opted-in channels, per-channel interval) ----
    from app.services.sync_analysis_cron import run_sync_analysis_cron

    _sync_analysis_task = create_monitored_task(
        run_sync_analysis_cron(db, youtube_service_manager, instagram_service_manager, gemini_service),
        feature="Background: Sync-analysis cron",
    )
    logger.info("Background sync-analysis cron started")

    # ---- Background growth tracking cron (every 24 hours by default) ----
    from app.services.growth_cron import run_growth_tracking_cron

    global _growth_tracking_task
    _growth_tracking_task = create_monitored_task(
        run_growth_tracking_cron(db, youtube_service_manager, instagram_service_manager),
        feature="Background: Growth tracking cron",
    )
    logger.info("Background growth tracking cron started")

    # ---- Sequential batch analysis worker ----
    from app.services.batch_upload_service import run_batch_analysis_worker

    global _batch_analysis_task
    _batch_analysis_task = create_monitored_task(
        run_batch_analysis_worker(db, r2_service, gemini_service),
        feature="Background: Batch analysis worker",
    )
    logger.info("Background batch analysis worker started")

    # ---- Sequential retention analysis worker (manual "predict" triggers) ----
    from app.services.retention_queue import run_retention_analysis_worker

    global _retention_analysis_task
    _retention_analysis_task = create_monitored_task(
        run_retention_analysis_worker(db, r2_service, gemini_service),
        feature="Background: Retention analysis worker",
    )
    logger.info("Background retention analysis worker started")

    # ---- Source import worker (external S3/R2 bucket → our R2) ----
    from app.services.source_import_worker import run_source_import_worker

    global _source_import_task
    _source_import_task = create_monitored_task(
        run_source_import_worker(db, r2_service),
        feature="Background: Source import worker",
    )
    logger.info("Background source import worker started")

    # ---- Daily auto-scheduler cron ----
    from app.services.auto_scheduler_cron import run_auto_scheduler

    global _auto_scheduler_task
    _auto_scheduler_task = create_monitored_task(
        run_auto_scheduler(db),
        feature="Background: Auto-scheduler cron",
    )
    logger.info("Background auto-scheduler cron started")

    # ---- Instagram post publisher (image / carousel / story) ----
    # Separate from the reel publisher so a slow carousel never holds up a reel.
    from app.services.post_publisher import run_post_publisher

    global _post_publisher_task
    _post_publisher_task = create_monitored_task(
        run_post_publisher(db, r2_service),
        feature="Background: Instagram post publisher",
    )
    logger.info("Background Instagram post publisher started")

    # ---- Threads: video post publisher and token refresher ----
    from app.services.threads_publisher import run_threads_publisher
    from app.services.threads_token_refresher import run_threads_token_refresher

    global _threads_publisher_task, _threads_token_task
    _threads_publisher_task = create_monitored_task(
        run_threads_publisher(db, r2_service),
        feature="Background: Threads publisher",
    )
    _threads_token_task = create_monitored_task(
        run_threads_token_refresher(db),
        feature="Background: Threads token refresher",
    )
    logger.info("Background Threads publisher and token refresher started")

    # ---- Storage usage: measured once a day, emails when above the limit ----
    from app.services.storage_usage_cron import run_storage_usage_cron

    global _storage_usage_task
    _storage_usage_task = create_monitored_task(
        run_storage_usage_cron(db, r2_service),
        feature="Background: Storage usage cron",
    )
    logger.info("Background storage usage cron started")

    # ---- Daily digest: yesterday's numbers for every active channel, emailed each morning ----
    from app.services.daily_digest_cron import run_daily_digest_cron

    global _daily_digest_task
    _daily_digest_task = create_monitored_task(
        run_daily_digest_cron(db),
        feature="Background: Daily digest cron",
    )
    logger.info("Background daily digest cron started")

    # ---- Pinned comments: emails the reels whose first comment still needs pinning by hand ----
    from app.services.pin_email_cron import run_pin_email_cron

    global _pin_email_task
    _pin_email_task = create_monitored_task(
        run_pin_email_cron(db, instagram_service_manager),
        feature="Background: Pin email cron",
    )
    logger.info("Background pin email cron started")

    # ---- Fallback videos: checks reels hourly, publishes the picked fallback when one misses its bar ----
    from app.services.fallback_video_cron import run_fallback_video_cron

    global _fallback_video_task
    _fallback_video_task = create_monitored_task(
        run_fallback_video_cron(db, instagram_service_manager),
        feature="Background: Fallback video cron",
    )
    logger.info("Background fallback video cron started")

    # ---- Comment log: backfills every Instagram channel's comments, then fills webhook gaps ----
    from app.services.comment_log import run_comment_log_sync

    global _comment_log_task
    _comment_log_task = create_monitored_task(
        run_comment_log_sync(db, instagram_service_manager),
        feature="Background: Comment log sync",
    )

    # ---- DM store: backfills every Instagram inbox, then re-reads only conversations that changed ----
    from app.services.dm_store import run_dm_catch_up

    global _dm_catch_up_task
    _dm_catch_up_task = create_monitored_task(
        run_dm_catch_up(db, instagram_service_manager),
        feature="Background: DM catch-up",
    )

    # ---- Comment-to-DM: sends queued DMs, polls for comments the webhook missed ----
    from app.services.comment_dm_worker import run_comment_dm_worker

    global _comment_dm_task
    _comment_dm_task = create_monitored_task(
        run_comment_dm_worker(db, instagram_service_manager, gemini_service),
        feature="Background: Comment DM worker",
    )
    logger.info("Background comment-to-DM worker started")

    # ---- Collectors: the owner's questions asked of every comment, counted into lists ----
    from app.services.comment_collector_worker import run_comment_collector_worker

    global _comment_collector_task
    _comment_collector_task = create_monitored_task(
        run_comment_collector_worker(db, instagram_service_manager, gemini_service),
        feature="Background: Comment collectors",
    )

    # ---- Voted-city reels: spot the hand-posted reel, then post its first comment and thank-yous ----
    from app.services.voted_city_worker import run_voted_city_worker

    global _voted_city_task
    _voted_city_task = create_monitored_task(
        run_voted_city_worker(db, instagram_service_manager, settings),
        feature="Background: Voted-city reels",
    )

    # ---- City requesters: a new city meet reel tells everyone who asked for that city ----
    from app.services.city_requester_worker import run_city_requester_worker

    global _city_requester_task
    _city_requester_task = create_monitored_task(
        run_city_requester_worker(db, instagram_service_manager, settings),
        feature="Background: City requester replies",
    )

    # ---- City catalog: the DMs' city list, read from the site's meet tool every hour ----
    from app.services.city_catalog import run_city_catalog

    global _city_catalog_task
    _city_catalog_task = create_monitored_task(run_city_catalog(), feature="Background: City catalog")

    # ---- AI comment replies: answers webhook comments once each channel's delay has passed ----
    from app.services.comment_ai_reply_worker import run_comment_ai_reply_worker

    global _comment_ai_reply_task
    _comment_ai_reply_task = create_monitored_task(
        run_comment_ai_reply_worker(db, instagram_service_manager, gemini_service),
        feature="Background: AI comment reply worker",
    )
    logger.info("Background AI comment reply worker started")

    yield

    # ---- Shutdown ----
    if _metrics_persistence_task:
        _metrics_persistence_task.cancel()
        # Take final snapshot
        try:
            await metrics_service.persist_snapshot(db)
        except Exception as exc:
            # Shutdown must not be blocked, but losing the final snapshot silently
            # makes post-mortems harder.
            logger.warning("Final metrics snapshot failed during shutdown: %s", exc)

    for task in (
        _auto_publisher_task,
        _youtube_uploader_task,
        _velocity_booster_task,
        _comment_analysis_task,
        _comment_reply_task,
        _metrics_persistence_task,
        _sync_analysis_task,
        _growth_tracking_task,
        _batch_analysis_task,
        _retention_analysis_task,
        _source_import_task,
        _auto_scheduler_task,
        _post_publisher_task,
        _threads_publisher_task,
        _threads_token_task,
        _comment_dm_task,
        _comment_collector_task,
        _voted_city_task,
        _city_requester_task,
        _city_catalog_task,
        _comment_ai_reply_task,
        _fallback_video_task,
        _storage_usage_task,
        _daily_digest_task,
        _pin_email_task,
        _comment_log_task,
        _dm_catch_up_task,
    ):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    from app.services.ai_call_logger import bind_ai_logger_db
    from app.services.error_reporting import bind_error_queue_db

    bind_error_queue_db(None)
    bind_ai_logger_db(None)
    await close_db()
    logger.info("Database connection closed")


# ------------------------------------------------------------------
# App & router registration
# ------------------------------------------------------------------

from fastapi.middleware.cors import CORSMiddleware

from app.middleware import StructuredLoggingMiddleware

app = FastAPI(
    title="Video Automation Server",
    description="Automated multi-channel YouTube & Instagram video management",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(StructuredLoggingMiddleware)

from app.routers import (
    analysis,
    auth,
    batch_upload,
    brands,
    categories,
    channel_groups,
    channels,
    city_requesters,
    comment_analysis,
    comment_collectors,
    comment_dm,
    comment_inbox,
    comment_kinds,
    comment_private_reply,
    comment_reels,
    comment_replies,
    comment_reply_metrics,
    comment_translate,
    commenters,
    competitor_feed,
    content_intelligence,
    daily_digest,
    discovery,
    errors,
    facebook,
    fallback_video,
    followers,
    growth,
    instagram_dm_setup,
    instagram_dms,
    instagram_insights,
    meta_webhooks,
    observability,
    pins,
    posts,
    preview_analysis,
    retention_analysis,
    scorecard,
    source_callbacks,
    storage_usage,
    story_kit,
    sync_analysis,
    system,
    threads,
    thumbnail_analysis,
    ui,
    video_properties,
    video_sources,
    videos,
    views_series,
    voted_city,
    youtube_insights,
)

app.include_router(auth.router)
app.include_router(channels.router)
app.include_router(channel_groups.router)
app.include_router(competitor_feed.router)
app.include_router(source_callbacks.router)
app.include_router(errors.router)
app.include_router(videos.router)
app.include_router(storage_usage.router)
app.include_router(daily_digest.router)
app.include_router(comment_reels.router)
app.include_router(pins.router)
app.include_router(facebook.router)
app.include_router(story_kit.api_router)
app.include_router(story_kit.page_router)
app.include_router(posts.router)
app.include_router(video_sources.router)
app.include_router(video_sources.imports_router)
app.include_router(video_sources.kinds_router)
app.include_router(batch_upload.router)
app.include_router(scorecard.router)
app.include_router(categories.router)
app.include_router(analysis.router)
app.include_router(comment_analysis.router)
app.include_router(comment_analysis.config_router)
app.include_router(comment_replies.router)
app.include_router(comment_reply_metrics.router)
app.include_router(comment_replies.config_router)
app.include_router(comment_inbox.router)
app.include_router(preview_analysis.router)
app.include_router(retention_analysis.router)
app.include_router(sync_analysis.config_router)
app.include_router(sync_analysis.trigger_router)
app.include_router(thumbnail_analysis.router)
app.include_router(discovery.router)
app.include_router(content_intelligence.router)
app.include_router(ui.router)
app.include_router(system.router)
app.include_router(observability.router)
app.include_router(growth.router)
app.include_router(instagram_insights.router)
app.include_router(instagram_dms.router)
app.include_router(comment_private_reply.router)
app.include_router(instagram_dm_setup.router)
app.include_router(youtube_insights.router)
app.include_router(threads.router)
app.include_router(views_series.router)
app.include_router(video_properties.router)
app.include_router(comment_dm.router)
app.include_router(comment_dm.config_router)
app.include_router(fallback_video.router)
app.include_router(commenters.router)
app.include_router(followers.router)
app.include_router(brands.router)
app.include_router(comment_collectors.router)
app.include_router(voted_city.router)
app.include_router(city_requesters.router)
app.include_router(comment_kinds.router)
app.include_router(comment_translate.router)
app.include_router(meta_webhooks.router)


@app.get("/health", tags=["health"])
async def health_check():
    """Simple liveness check."""
    return {"status": "ok"}


from app.docs.schema import get_api_schema


@app.get("/api/schema", tags=["schema"])
async def api_schema():
    """Full API schema with request/response examples for every endpoint."""
    return get_api_schema()
