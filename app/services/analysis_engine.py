from __future__ import annotations

import asyncio

"""Analysis engine – orchestrates the full analysis update flow.

Two-step pipeline:
  Step 1: Per-video analysis — each new video gets an individual Gemini
          analysis with stats snapshot, stored in ``analysis_history``.
  Step 2: Channel summary  — aggregates all per-video analyses into
          collective insights (best times, category scores, content param
          analysis, best combinations), stored in ``analysis``.
"""

from datetime import datetime, timedelta
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.logger import get_logger
from app.services import automation_toggles
from app.services.gemini import GeminiService
from app.services.todo_engine import update_categories_from_analysis
from app.services.video_properties import known_dimensions, labelled, prompt_schema
from app.services.youtube import YouTubeService
from app.timezone import now_ist

logger = get_logger(__name__)

# Videos younger than this aren't analysed yet: their numbers are still moving.
# The cron's trigger count uses the same cutoff, so skipped videos can't re-fire it.
ANALYSIS_MIN_AGE_DAYS = 3


def build_actual_retention_updates(
    stats: dict[str, Any],
    ai_insight: dict[str, Any] | None,
    curve: dict[Any, float] | None,
    now: datetime,
) -> dict[str, Any]:
    """Build the ``$set`` that backfills a video's real-world retention numbers.

    Pure so the one rule that matters here is testable: the curve field is
    written only when there are points. Writing ``{}`` left the field
    present-but-empty, and a present field reads as "the curve arrived" — which
    is how videos with no curve data ended up claiming to have one.
    """
    updates: dict[str, Any] = {
        "retention.actual_avg_percentage_viewed": stats.get("avg_percentage_viewed"),
        "retention.actual_engagement_rate": stats.get("engagement_rate"),
        "retention.actual_views": stats.get("views"),
        "retention.actual_like_rate": stats.get("like_rate"),
        "retention.actual_comment_rate": stats.get("comment_rate"),
        "retention.actual_views_per_subscriber": stats.get("views_per_subscriber"),
        "retention.actual_performance_rating": (ai_insight or {}).get("performance_rating"),
        "retention.actual_stats_snapshot": stats,
        "retention.actuals_populated_at": now,
        "retention.updated_at": now,
    }
    curve_points = {str(k): value for k, value in (curve or {}).items()}
    if curve_points:
        updates["retention.actual_retention_curve"] = curve_points
    return updates


async def _stored_summary(db: AsyncIOMotorDatabase, channel_id: str) -> dict[str, Any]:
    """The channel summary already on file (what a run that skips the summary step hands back)."""
    saved = await db.analysis.find_one({"channel_id": channel_id}) or {}
    saved.pop("_id", None)
    return dict(saved)


async def run_analysis(
    channel_id: str,
    db: AsyncIOMotorDatabase,
    youtube_service: YouTubeService | None,
    gemini_service: GeminiService,
    *,
    instagram_service: Any | None = None,
    platform: str = "youtube",
) -> dict[str, Any]:
    """Execute the full analysis pipeline for *channel_id*.

    Step 1 — Per-video analysis
    ---------------------------
    For each published video not yet in ``analysis_history``:
      a. Build a stats snapshot (YouTube metrics + subscriber data).
      b. Send to Gemini for individual AI analysis.
      c. Store the result in ``analysis_history`` (one doc per video).

    Step 2 — Channel summary
    ------------------------
    Aggregate all per-video analyses and send to Gemini to produce
    collective insights. Store in ``analysis`` (one doc per channel).
    Run the todo engine afterwards.
    """
    logger.info(
        "📥 Request received to analyze channel '%s'",
        channel_id,
        extra={"color": "CYAN"},
    )

    # ------------------------------------------------------------------
    # Fetch channel info (subscriber count) from YouTube
    # ------------------------------------------------------------------
    channel_doc = await db.channels.find_one({"channel_id": channel_id})
    if not channel_doc:
        return {}

    # Both write-ups are AI calls that cost money on every run, so a channel gets them only when it has
    # switched them on (automation_config.single_video_analysis / channel_analysis).
    per_video_on = automation_toggles.enabled(channel_doc, "single_video_analysis")
    summary_on = automation_toggles.enabled(channel_doc, "channel_analysis")
    if not per_video_on and not summary_on:
        logger.info("Analysis is off for channel '%s' — nothing to run", channel_id)
        return await _stored_summary(db, channel_id)

    from app.database import get_property_defs

    # The owner's video properties are the dimensions the analysis works in (content params are retired).
    property_defs = await get_property_defs(db, channel_id)
    content_schema = prompt_schema(property_defs)

    subscriber_count = 0
    if platform == "youtube" and youtube_service:
        youtube_channel_id = channel_doc.get("youtube_channel_id", "")
        try:
            channel_info = await asyncio.to_thread(youtube_service.get_channel_info, youtube_channel_id)
            subscriber_count = channel_info.get("subscriber_count", 0)
        except Exception as exc:
            logger.warning("Could not fetch subscriber count: %s", exc)
    elif platform == "instagram" and instagram_service:
        ig_user_id = channel_doc.get("instagram_user_id", "")
        try:
            ig_info = await asyncio.to_thread(instagram_service.get_account_info, ig_user_id)
            subscriber_count = ig_info.get("followers_count", 0)
        except Exception as exc:
            logger.warning("Could not fetch Instagram followers count: %s", exc)

    # ------------------------------------------------------------------
    # Step 1: Per-video analysis
    # ------------------------------------------------------------------
    done_videos = await db.videos.find(
        {
            "channel_id": channel_id,
            "status": "published",
        }
    ).to_list(length=None)

    already_analysed_ids: set[str] = set()
    async for v_doc in db.videos.find({"channel_id": channel_id, "performance": {"$ne": None}}, {"video_id": 1}):
        already_analysed_ids.add(v_doc["video_id"])

    new_videos = [v for v in done_videos if v["video_id"] not in already_analysed_ids]

    logger.info(
        "📊 Found %d published videos, %d already analysed, %d new to analyse.",
        len(done_videos),
        len(already_analysed_ids),
        len(new_videos),
        extra={"color": "BLUE"},
    )

    # Exclude videos less than 3 days old.
    from app.timezone import UTC

    three_days_ago = now_ist() - timedelta(days=ANALYSIS_MIN_AGE_DAYS)

    filtered_videos = []
    for v in new_videos:
        v_created_at = v.get("created_at")
        if not v_created_at:
            filtered_videos.append(v)
            continue
        if v_created_at.tzinfo is None:
            v_created_at = v_created_at.replace(tzinfo=UTC)
        if v_created_at <= three_days_ago:
            filtered_videos.append(v)

    new_videos = filtered_videos
    if not per_video_on:
        new_videos = []

    skipped = len(done_videos) - len(already_analysed_ids) - len(new_videos)
    if skipped > 0:
        logger.warning("⏳ 3-Day Filter: Skipped %d recent videos.", skipped)

    # Fetch platform-specific stats for new videos
    yt_stats: dict[str, Any] = {}
    ig_insights: dict[str, dict] = {}

    if platform == "youtube" and youtube_service:
        yt_ids = [v["youtube_video_id"] for v in new_videos if v.get("youtube_video_id")]
        if yt_ids:
            logger.info(
                "📡 Fetching YouTube stats for %d videos...",
                len(yt_ids),
                extra={"color": "CYAN"},
            )
            yt_stats = await asyncio.to_thread(youtube_service.get_video_stats, yt_ids)
    elif platform == "instagram" and instagram_service:
        ig_ids = [v["instagram_media_id"] for v in new_videos if v.get("instagram_media_id")]
        if ig_ids:
            logger.info(
                "📡 Fetching Instagram insights for %d reels...",
                len(ig_ids),
                extra={"color": "CYAN"},
            )
            ig_insights = await asyncio.to_thread(instagram_service.get_reel_insights, ig_ids)

    per_video_count = 0
    for v in new_videos:
        stats: dict[str, Any] = {}

        if platform == "youtube":
            yt_id = v.get("youtube_video_id")
            if yt_id and yt_id in yt_stats:
                stats = dict(yt_stats[yt_id])
            else:
                meta = v.get("metadata") or {}
                stats = {
                    k: meta[k]
                    for k in (
                        "views",
                        "likes",
                        "comments",
                        "duration_seconds",
                        "engagement_rate",
                        "like_rate",
                        "comment_rate",
                        "avg_percentage_viewed",
                        "avg_view_duration_seconds",
                        "estimated_minutes_watched",
                        "subscribers_gained",
                        "shares",
                        "impressions",
                        "ctr",
                        "engaged_views",
                        "youtube_privacy_status",
                    )
                    if meta.get(k) is not None
                }
        else:
            ig_id = v.get("instagram_media_id")
            meta = v.get("metadata") or {}
            reel_insight = ig_insights.get(ig_id, {}) if ig_id else {}
            stats = {
                "views": reel_insight.get("views") or meta.get("views", 0),
                "likes": meta.get("likes", 0),
                "comments": meta.get("comments", 0),
                "shares": reel_insight.get("shares") or meta.get("shares", 0),
                "saves": reel_insight.get("saved") or meta.get("saves", 0),
                "reach": reel_insight.get("reach") or meta.get("reach", 0),
                "engagement_rate": meta.get("engagement_rate"),
                # What viewers actually did: how many swiped away, how long they stayed.
                **{
                    key: meta[key]
                    for key in ("skip_rate", "avg_view_duration_seconds", "total_watch_time_seconds")
                    if meta.get(key) is not None
                },
            }

        stats["subscriber_count_at_analysis"] = subscriber_count
        views = stats.get("views", 0) or 0
        stats["views_per_subscriber"] = round(views / subscriber_count, 4) if subscriber_count > 0 else 0

        curve = {}
        if platform == "youtube" and youtube_service and v.get("youtube_video_id"):
            curve = await asyncio.to_thread(youtube_service.get_audience_retention_curve, v["youtube_video_id"])

        video_data_for_gemini = {
            "title": v.get("title", ""),
            "category": v.get("category", ""),
            "content_params": labelled(property_defs, v.get("properties")),
            "stats": stats,
            "audience_retention_curve": curve,
        }

        # Call Gemini for per-video analysis
        try:
            ai_insight = await gemini_service.analyze_single_video(video_data_for_gemini, platform=platform)
        except Exception as exc:
            logger.warning("Gemini per-video analysis failed for '%s': %s", v.get("title", v["video_id"]), exc)
            ai_insight = {
                "performance_rating": 0,
                "what_worked": "Analysis failed",
                "what_didnt": str(exc),
                "key_learnings": [],
            }

        per_video_count += 1
        logger.info(
            '🔍 Analyzed [%d/%d] — "%s" (rating: %s)',
            per_video_count,
            len(new_videos),
            v.get("title", "Untitled")[:50],
            ai_insight.get("performance_rating", "?"),
            extra={"color": "MAGENTA"},
        )

        # Upsert into videos.performance (one sub-doc per video, idempotent)
        performance_data = {
            "title": v.get("title", ""),
            "category": v.get("category", ""),
            "content_params": labelled(property_defs, v.get("properties")),
            "published_at": v.get("published_at"),
            "stats_snapshot": stats,
            "ai_insight": ai_insight,
            "status": "completed",
            "analyzed_at": now_ist(),
        }
        if platform == "youtube" and v.get("youtube_video_id"):
            performance_data["youtube_video_id"] = v["youtube_video_id"]
        elif platform == "instagram" and v.get("instagram_media_id"):
            performance_data["instagram_media_id"] = v["instagram_media_id"]

        perf_update: dict[str, Any] = {"performance": performance_data}
        if platform == "youtube" and stats.get("youtube_privacy_status") is not None:
            perf_update["metadata.youtube_privacy_status"] = stats["youtube_privacy_status"]

        await db.videos.update_one(
            {"channel_id": channel_id, "video_id": v["video_id"]},
            {"$set": perf_update},
        )

        # Backfill actual metrics into videos.retention (if a prediction exists)
        if v.get("retention") and not v["retention"].get("actuals_populated_at"):
            await db.videos.update_one(
                {"channel_id": channel_id, "video_id": v["video_id"]},
                {"$set": build_actual_retention_updates(stats, ai_insight, curve, now_ist())},
            )
            logger.info(
                "Backfilled actual metrics into retention for '%s'",
                v.get("title", v["video_id"])[:50],
            )

    if per_video_count:
        logger.success(f"✅ Completed per-video analysis for {per_video_count} videos.")

    if not summary_on:
        return await _stored_summary(db, channel_id)

    # ------------------------------------------------------------------
    # Step 2: Channel summary
    # ------------------------------------------------------------------
    all_per_video = await db.videos.find({"channel_id": channel_id, "performance": {"$ne": None}}).to_list(length=None)

    if not all_per_video:
        return {}

    # Build aggregated data for the channel summary prompt
    video_summaries: list[dict[str, Any]] = []
    all_analysed_ids: list[str] = []

    for pv in all_per_video:
        perf = pv.get("performance") or {}
        all_analysed_ids.append(pv["video_id"])
        video_summaries.append(
            {
                "title": pv.get("title") or perf.get("title", ""),
                "category": pv.get("category") or perf.get("category", ""),
                # Read fresh from the video's tags, so a retag since the last run counts.
                "content_params": labelled(property_defs, pv.get("properties")),
                "stats": perf.get("stats_snapshot", {}),
                "ai_insight": perf.get("ai_insight", {}),
            }
        )

    logger.info(
        "🧠 Running channel summary across %d per-video analyses...",
        len(video_summaries),
        extra={"color": "MAGENTA"},
    )

    # Fetch existing analysis for incremental refinement
    existing_analysis = await db.analysis.find_one({"channel_id": channel_id})

    # Fold in only what the stored summary hasn't seen. Re-reading every analysed
    # video each run cost one AI call per five videos (22 for a 109-video channel)
    # to refine a summary that already contained them.
    already_summarised = set(existing_analysis.get("analysis_done_video_ids") or []) if existing_analysis else set()
    pending = [s for s, vid in zip(video_summaries, all_analysed_ids, strict=True) if vid not in already_summarised]
    if not pending:
        logger.info("🧠 Channel summary already covers every analysed video — no AI call needed.")

    BATCH_SIZE = 5
    running_analysis = (
        {
            "best_posting_times": existing_analysis.get("best_posting_times", []),
            "category_analysis": existing_analysis.get("category_analysis", []),
            "content_param_analysis": existing_analysis.get("content_param_analysis", []),
            "best_combinations": existing_analysis.get("best_combinations", []),
        }
        if existing_analysis
        else None
    )

    for i in range(0, len(pending), BATCH_SIZE):
        batch = pending[i : i + BATCH_SIZE]

        logger.info(
            "🧠 Channel Summary Batch (%d/%d)...",
            (i // BATCH_SIZE) + 1,
            (len(pending) + BATCH_SIZE - 1) // BATCH_SIZE,
            extra={"color": "MAGENTA"},
        )

        running_analysis = await gemini_service.analyze_videos(
            batch,
            running_analysis,
            content_schema=content_schema or None,
            platform=platform,
        )

    updated = known_dimensions(running_analysis or {}, property_defs)
    version = (existing_analysis.get("version", 0) + 1) if existing_analysis else 1

    analysis_doc = {
        "channel_id": channel_id,
        "subscriber_count": subscriber_count,
        "best_posting_times": updated.get("best_posting_times", []),
        "category_analysis": updated.get("category_analysis", []),
        "content_param_analysis": updated.get("content_param_analysis", []),
        "best_combinations": updated.get("best_combinations", []),
        "analysis_done_video_ids": all_analysed_ids,
        "version": version,
        "updated_at": now_ist(),
    }

    if existing_analysis:
        await db.analysis.update_one(
            {"channel_id": channel_id},
            {"$set": analysis_doc},
        )
    else:
        analysis_doc["created_at"] = now_ist()
        await db.analysis.insert_one(analysis_doc)

    logger.success(f"💾 Updated channel summary v{version} (subscriber_count={subscriber_count})")

    # Run category updates and archive underperformers
    await update_categories_from_analysis(
        channel_id=channel_id,
        analysis=analysis_doc,
        db=db,
        analysed_videos=new_videos,
    )

    # ------------------------------------------------------------------
    # Step 3: Update content param value scores & video counts
    # ------------------------------------------------------------------
    await _update_content_param_scores(channel_id, db)

    # Return
    saved = await db.analysis.find_one({"channel_id": channel_id})
    if saved:
        saved.pop("_id", None)
        from typing import cast

        return cast(dict[str, Any], saved)

    analysis_doc.pop("_id", None)
    from typing import cast

    return cast(dict[str, Any], analysis_doc)


async def _update_content_param_scores(
    channel_id: str,
    db: AsyncIOMotorDatabase,
) -> None:
    """Recompute score and video_count for every tracked value in the
    ``content_params`` collection using data from ``analysis_history``.

    Only params with a non-empty ``values`` list are processed (free-form
    params are skipped).  If an analysed video uses a value that isn't
    already tracked, the value is auto-added with its computed score.
    """
    param_docs = await db.content_params.find({"channel_id": channel_id, "values.0": {"$exists": True}}).to_list(
        length=None
    )

    if not param_docs:
        return

    all_history = await db.videos.find(
        {"channel_id": channel_id, "performance": {"$ne": None}},
        {
            "content_params": 1,
            "performance.content_params": 1,
            "performance.ai_insight.performance_rating": 1,
        },
    ).to_list(length=None)

    for pdoc in param_docs:
        param_name = pdoc["name"]
        value_stats: dict[str, dict] = {}

        for entry in all_history:
            perf = entry.get("performance") or {}
            cp = entry.get("content_params") or perf.get("content_params") or {}
            vid_value = cp.get(param_name)
            if vid_value is None:
                continue

            if vid_value not in value_stats:
                value_stats[vid_value] = {"total_rating": 0.0, "count": 0}
            rating = (perf.get("ai_insight") or {}).get("performance_rating", 0)
            value_stats[vid_value]["total_rating"] += rating
            value_stats[vid_value]["count"] += 1

        existing_value_names = {v["value"] for v in pdoc["values"]}

        updated_values = []
        for v_entry in pdoc["values"]:
            val = v_entry["value"]
            stats = value_stats.get(val)
            if stats and stats["count"] > 0:
                updated_values.append(
                    {
                        "value": val,
                        "score": round(stats["total_rating"] / stats["count"], 1),
                        "video_count": stats["count"],
                    }
                )
            else:
                updated_values.append(
                    {
                        "value": val,
                        "score": 0,
                        "video_count": 0,
                    }
                )

        for val, stats in value_stats.items():
            if val not in existing_value_names and stats["count"] > 0:
                updated_values.append(
                    {
                        "value": val,
                        "score": round(stats["total_rating"] / stats["count"], 1),
                        "video_count": stats["count"],
                    }
                )

        await db.content_params.update_one(
            {"_id": pdoc["_id"]},
            {"$set": {"values": updated_values, "updated_at": now_ist()}},
        )

    logger.info("📊 Updated content param scores for %d param(s)", len(param_docs))
