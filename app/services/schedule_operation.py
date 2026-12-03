"""Core schedule operation: upload a video to a platform and update all DB state.

Every scheduling path goes through :func:`schedule_on_platform`, which picks
the platform's route. YouTube uploads immediately with ``publishAt``; Instagram
and Threads have no native schedule, so the video is queued for that platform's
background publisher.
"""

import re
from datetime import datetime
from typing import Any

from app.logger import get_logger
from app.timezone import now_ist, to_ist_iso

logger = get_logger(__name__)


# Instagram refuses a caption with more hashtags than this (error 2207117, "Too many hashtags
# used"), and a refused reel fails the whole publish rather than going out with fewer.
MAX_HASHTAGS = 30

_HASHTAG = re.compile(r"#\w+")


def cap_hashtags(text: str, limit: int = MAX_HASHTAGS) -> str:
    """Drop every hashtag past the first ``limit``, keeping the rest of the text as written."""
    seen = 0

    def keep(match: re.Match[str]) -> str:
        nonlocal seen
        seen += 1
        return match.group(0) if seen <= limit else ""

    capped = _HASHTAG.sub(keep, text)
    if seen <= limit:
        return text
    # Removing a tag leaves its separating space behind; tidy only the lines that lost one.
    return "\n".join(re.sub(r"[ \t]{2,}", " ", line).rstrip() for line in capped.split("\n"))


def _build_instagram_caption(video_doc: dict[str, Any]) -> str:
    """Combine title, description, and tags into a single Instagram caption.

    Instagram shows only the first line under the reel, so ``description_first``
    puts the description (e.g. a follow CTA) ahead of the title instead of after it.
    """
    title = video_doc.get("title", "").strip()

    desc = (video_doc.get("description") or "").strip()
    if desc:
        # Normalise line breaks to \n only
        desc = desc.replace("\r\n", "\n").replace("\r", "\n")

    parts: list[str] = []
    ordered = (desc, title) if video_doc.get("description_first") else (title, desc)
    for part in ordered:
        if part:
            parts.append(part)

    tags = video_doc.get("tags") or []
    if tags:
        # Create hashtags string, but check if they're already in desc
        hashtag_list = []
        for t in tags:
            tag = t.strip()
            if not tag:
                continue
            h = f"#{tag.replace(' ', '')}" if not tag.startswith("#") else tag
            if h.lower() not in desc.lower():
                hashtag_list.append(h)

        if hashtag_list:
            parts.append(" ".join(hashtag_list))

    return cap_hashtags("\n\n".join(parts))


async def _move_to_schedule_queue(
    db,
    channel_id: str,
    video_id: str,
    scheduled_at: datetime,
    platform: str = "youtube",
) -> None:
    """Remove from ready queue and insert into scheduled queue."""
    now = now_ist()

    await db.posting_queue.delete_one({"channel_id": channel_id, "video_id": video_id})

    last = await db.schedule_queue.find_one(
        {"channel_id": channel_id},
        sort=[("position", -1)],
    )
    next_pos = (last["position"] + 1) if last else 1

    await db.schedule_queue.insert_one(
        {
            "channel_id": channel_id,
            "video_id": video_id,
            "position": next_pos,
            "scheduled_at": scheduled_at,
            "platform": platform,
            "added_at": now,
        }
    )


async def enqueue_video_for_youtube(
    *,
    db,
    channel_id: str,
    video_doc: dict[str, Any],
    scheduled_at: datetime,
) -> dict[str, Any]:
    """Non-blocking: add a YouTube video to the schedule queue for the background uploader.

    Returns immediately after updating DB state. The actual R2 download
    and YouTube upload is handled by :func:`run_youtube_uploader`.

    On success:
    1. Sets status -> ``queued`` and ``scheduled_at`` on the video doc.
    2. Removes from the ready queue, inserts into the schedule queue (platform=youtube).
    """
    video_id = video_doc["video_id"]

    if not video_doc.get("r2_object_key"):
        return {
            "video_id": video_id,
            "status": "skipped",
            "reason": "no R2 key",
        }

    try:
        now = now_ist()

        await db.videos.update_one(
            {"channel_id": channel_id, "video_id": video_id},
            {
                "$set": {
                    "status": "queued",
                    "scheduled_at": scheduled_at,
                    "updated_at": now,
                },
                # A successful (re)schedule clears any prior bounce marker, so a
                # video that failed before but schedules cleanly is fresh again.
                "$unset": {"last_failure": ""},
            },
        )

        await _move_to_schedule_queue(db, channel_id, video_id, scheduled_at, platform="youtube")

        logger.success(
            "Enqueued '%s' for YouTube upload at %s",
            video_doc.get("title", video_id),
            to_ist_iso(scheduled_at),
        )

        return {
            "video_id": video_id,
            "status": "queued",
            "scheduled_at": to_ist_iso(scheduled_at),
        }

    except Exception:
        logger.exception("Failed to enqueue video %s for YouTube", video_id)
        return {"video_id": video_id, "status": "failed"}


async def schedule_single_video_instagram(
    *,
    db,
    channel_id: str,
    video_doc: dict[str, Any],
    scheduled_at: datetime,
) -> dict[str, Any]:
    """Queue an Instagram Reel for the auto-publisher at ``scheduled_at``."""
    return await _queue_for_publisher(db, channel_id, video_doc, scheduled_at, "instagram")


async def schedule_single_video_threads(
    *,
    db,
    channel_id: str,
    video_doc: dict[str, Any],
    scheduled_at: datetime,
) -> dict[str, Any]:
    """Queue a Threads video post for the Threads publisher at ``scheduled_at``."""
    return await _queue_for_publisher(db, channel_id, video_doc, scheduled_at, "threads")


# Platforms with no native schedule: a background publisher posts them when their time comes.
QUEUED_PLATFORMS = ("instagram", "threads")


async def schedule_on_platform(
    *,
    db,
    platform: str,
    channel_id: str,
    video_doc: dict[str, Any],
    scheduled_at: datetime,
) -> dict[str, Any]:
    """Schedule one video on one channel by its platform's route.

    The one place that branches on platform, so a new platform can't be sent
    down another's path by an ``else`` somewhere.
    """
    if platform == "youtube":
        return await enqueue_video_for_youtube(
            db=db, channel_id=channel_id, video_doc=video_doc, scheduled_at=scheduled_at
        )
    if platform in QUEUED_PLATFORMS:
        return await _queue_for_publisher(db, channel_id, video_doc, scheduled_at, platform)
    raise ValueError(f"Can't schedule on platform '{platform}'")


async def _queue_for_publisher(
    db,
    channel_id: str,
    video_doc: dict[str, Any],
    scheduled_at: datetime,
    platform: str,
) -> dict[str, Any]:
    """Queue a video for its platform's background publisher at ``scheduled_at``.

    This only updates DB state — the upload and publish happen when
    ``scheduled_at`` arrives. On success the video is ``queued`` with its time,
    and moves from the ready queue to the schedule queue tagged with *platform*,
    which is how each publisher finds only its own entries.
    """
    video_id = video_doc["video_id"]

    if not video_doc.get("r2_object_key"):
        return {
            "video_id": video_id,
            "status": "skipped",
            "reason": "no R2 key",
        }

    try:
        now = now_ist()

        await db.videos.update_one(
            {"channel_id": channel_id, "video_id": video_id},
            {
                "$set": {
                    "status": "queued",
                    "scheduled_at": scheduled_at,
                    "updated_at": now,
                },
                # A successful (re)schedule clears any prior bounce marker, so a
                # video that failed before but schedules cleanly is fresh again.
                "$unset": {"last_failure": ""},
            },
        )

        await _move_to_schedule_queue(db, channel_id, video_id, scheduled_at, platform=platform)

        logger.success(
            "Queued '%s' for %s publish at %s",
            video_doc.get("title", video_id),
            platform.capitalize(),
            to_ist_iso(scheduled_at),
        )

        return {
            "video_id": video_id,
            "status": "queued",
            "scheduled_at": to_ist_iso(scheduled_at),
        }

    except Exception:
        logger.exception("Failed to queue video %s for %s", video_id, platform)
        return {"video_id": video_id, "status": "failed"}
