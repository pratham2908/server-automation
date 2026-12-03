import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime
from typing import Any

import requests
from dateutil.parser import isoparse
from googleapiclient.errors import HttpError
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.database import (
    get_channel_platform,
    update_channel_task_status,
)
from app.exceptions import ChannelNotConnectedError
from app.logger import get_logger
from app.services.auto_sync_schedule import needs_reel_insights
from app.services.channel_quality import channel_quality_sums
from app.services.channel_view_snapshots import record_channel_totals
from app.services.downloader import (
    download_instagram_media_to_r2,
    download_youtube_video_to_r2,
)
from app.services.error_reporting import create_monitored_task, report_error
from app.services.first_comment import pending_fields, platform_id_field, validate_comment, validate_comments
from app.services.insight_glitch import regressed_reels
from app.services.instagram import InstagramService
from app.services.instagram_audience_sync import refresh_audience, refresh_stories
from app.services.instagram_follow_sync import refresh_follow_estimates
from app.services.instagram_reel_hourly import HOURLY_METRICS
from app.services.instagram_reel_metrics import reel_metadata
from app.services.instagram_reel_snapshot import MEASURED_ONLY, graduation_fields, snapshot_values
from app.services.r2 import R2Service
from app.services.reel_collaborators import collaborator_fields
from app.services.reel_duration_sync import refresh_reel_durations
from app.services.reel_location import location_fields
from app.services.retention_analysis import promote_processing_to_ready, run_retention_analysis
from app.services.schedule_operation import (
    schedule_on_platform,
)
from app.services.scheduler import compute_schedule_slots
from app.services.threads import ThreadsServiceManager
from app.services.threads_sync import sync_threads_channel
from app.services.todo_engine import recompute_category
from app.services.trial_graduation import TrialCheck, edit_running_check, trial_fields
from app.services.view_series import channel_totals
from app.services.youtube import YouTubeService
from app.services.youtube_analytics_sync import refresh_youtube_analytics
from app.services.youtube_schedule import check_snippet_limits, error_reason, merged_tags, publish_at_for
from app.services.youtube_snapshots import record_youtube_snapshots
from app.timezone import IST, now_ist, parse_ist, to_ist_iso

logger = get_logger(__name__)

# A channel's "what is new on the platform" check costs a live Instagram/YouTube call and only changes
# when someone posts or syncs, so a recent answer is reused instead of asking again.
SYNC_STATUS_TTL_SECONDS = 120
_sync_status_cache: dict[str, tuple[float, dict]] = {}

# Long enough to watch and scrub a short; short enough that a copied link soon dies.
PLAYBACK_URL_TTL_SECONDS = 3600


class VideoService:
    def __init__(
        self,
        db: AsyncIOMotorDatabase,
        r2_service: R2Service | None = None,
        gemini_service: Any = None,
        youtube_manager: Any = None,
        instagram_manager: Any = None,
    ):
        self.db = db
        self.r2 = r2_service
        self.gemini = gemini_service
        self.youtube_manager = youtube_manager
        self.instagram_manager = instagram_manager

    # --- Helper methods ---
    async def _r2_refcount(self, r2_key: str) -> int:
        """Count how many video records share this R2 key."""
        return await self.db.videos.count_documents({"r2_object_key": r2_key})

    async def _safe_delete_r2(self, r2_key: str) -> None:
        """Delete from R2 only if no other video record references the same key."""
        if not self.r2 or not r2_key:
            return
        if await self._r2_refcount(r2_key) <= 1:
            try:
                self.r2.delete_video(r2_key)
            except Exception as exc:
                # Not fatal, but the object is now orphaned in R2 and still billable.
                logger.warning("Failed to delete R2 object '%s': %s", r2_key, exc)

    async def _get_youtube_service(self, channel_id: str):
        if not self.youtube_manager:
            return None
        return await self.youtube_manager.get_service(channel_id)

    async def _get_instagram_service(self, channel_id: str):
        if not self.instagram_manager:
            return None
        return await self.instagram_manager.get_service(channel_id)

    def _fetch_youtube_video_ids(self, yt, youtube_channel_id: str) -> list[str]:
        uploads_playlist_id = "UU" + youtube_channel_id[2:]
        video_ids: list[str] = []
        next_page = None
        while True:
            request = yt._youtube.playlistItems().list(
                part="contentDetails",
                playlistId=uploads_playlist_id,
                maxResults=50,
                pageToken=next_page,
            )
            response = request.execute()
            for item in response.get("items", []):
                video_ids.append(item["contentDetails"]["videoId"])
            next_page = response.get("nextPageToken")
            if not next_page:
                break
        return video_ids

    def _check_youtube_live_status(self, yt, youtube_video_ids: list[str]) -> dict[str, dict]:
        result: dict[str, dict] = {}
        now = now_ist()
        for i in range(0, len(youtube_video_ids), 50):
            batch = youtube_video_ids[i : i + 50]
            resp = yt._youtube.videos().list(part="status,snippet", id=",".join(batch)).execute()
            for item in resp.get("items", []):
                vid_id = item["id"]
                privacy = item.get("status", {}).get("privacyStatus", "")
                published_at_str = item.get("snippet", {}).get("publishedAt")
                is_live = privacy == "public"
                published_at_dt = None
                if published_at_str:
                    try:
                        published_at_dt = isoparse(published_at_str).astimezone(IST)
                        if published_at_dt > now:
                            is_live = False
                    except Exception as exc:
                        # Leaves published_at unset and is_live at its default, so a
                        # scheduled video can read as already live.
                        logger.warning(
                            "Could not parse publishedAt '%s' for video %s: %s",
                            published_at_str,
                            vid_id,
                            exc,
                        )
                result[vid_id] = {"live": is_live, "published_at": published_at_dt}
        return result

    @staticmethod
    def cached_sync_status(channel_id: str) -> dict:
        """The last sync status computed for the channel, without any platform call."""
        hit = _sync_status_cache.get(channel_id)
        return hit[1] if hit else {"available": False, "reason": "Not checked yet"}

    async def get_sync_status(self, channel_id: str, *, max_age: float = SYNC_STATUS_TTL_SECONDS) -> dict:
        hit = _sync_status_cache.get(channel_id)
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
        status = await self._compute_sync_status(channel_id)
        # A failed check is not kept, so the next request retries instead of replaying the failure.
        if status.get("available"):
            _sync_status_cache[channel_id] = (time.monotonic(), status)
        return status

    async def _compute_sync_status(self, channel_id: str) -> dict:
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            return {"available": False, "reason": "Channel not found"}
        platform = get_channel_platform(channel)
        if platform == "instagram":
            return await self._get_instagram_sync_status(channel_id, channel)
        if not channel.get("youtube_channel_id"):
            return {"available": False, "reason": "No YouTube channel linked"}
        yt = await self._get_youtube_service(channel_id)
        if not yt:
            return {"available": False, "reason": "No YouTube token"}
        try:
            yt_video_ids = set(
                await asyncio.to_thread(self._fetch_youtube_video_ids, yt, channel["youtube_channel_id"])
            )
        except Exception:
            return {"available": False, "reason": "Failed to reach YouTube API"}
        db_yt_ids = {
            doc["youtube_video_id"]
            async for doc in self.db.videos.find(
                {"channel_id": channel_id, "youtube_video_id": {"$ne": None}},
                {"youtube_video_id": 1},
            )
        }
        new_vids = yt_video_ids - db_yt_ids
        metadata_ref = yt_video_ids & db_yt_ids
        scheduled_docs = await self.db.videos.find(
            {"channel_id": channel_id, "status": "scheduled", "youtube_video_id": {"$ne": None}},
            {"youtube_video_id": 1},
        ).to_list(length=None)
        pending_reconciliation = 0
        if scheduled_docs:
            try:
                live_status = await asyncio.to_thread(
                    self._check_youtube_live_status, yt, [d["youtube_video_id"] for d in scheduled_docs]
                )
                pending_reconciliation = sum(1 for info in live_status.values() if info["live"])
            except Exception as exc:
                # pending_reconciliation stays 0, so the UI reports "nothing to
                # reconcile" when the truth is simply unknown.
                logger.warning(
                    "Live-status check failed for channel '%s'; reporting 0 pending: %s",
                    channel_id,
                    exc,
                )
        return {
            "available": True,
            "youtube_total": len(yt_video_ids),
            "in_database": len(db_yt_ids),
            "new_videos_to_import": len(new_vids),
            "pending_reconciliation": pending_reconciliation,
            "metadata_to_refresh": len(metadata_ref),
        }

    async def _get_instagram_sync_status(self, channel_id: str, channel: dict) -> dict:
        ig_svc = await self._get_instagram_service(channel_id)
        if not ig_svc:
            return {"available": False, "reason": "No Instagram token"}
        ig_user_id = channel.get("instagram_user_id")
        if not ig_user_id:
            return {"available": False, "reason": "No instagram_user_id"}
        try:
            reels = await asyncio.to_thread(ig_svc.get_reels, ig_user_id)
            ig_media_ids = {r["id"] for r in reels}
        except Exception:
            return {"available": False, "reason": "Failed to reach Instagram API"}
        db_ig_ids = {
            doc["instagram_media_id"]
            async for doc in self.db.videos.find(
                {"channel_id": channel_id, "instagram_media_id": {"$ne": None}},
                {"instagram_media_id": 1},
            )
        }
        return {
            "available": True,
            "instagram_total": len(ig_media_ids),
            "in_database": len(db_ig_ids),
            "new_reels_to_import": len(ig_media_ids - db_ig_ids),
            "metadata_to_refresh": len(ig_media_ids & db_ig_ids),
        }

    # --- Core Business Logic ---

    async def list_videos(
        self,
        channel_id: str,
        status_filter: str | None = None,
        verification_status: str | None = None,
        suggest_n: int | None = None,
        include_sync_status: bool = False,
    ) -> dict[str, Any]:
        query: dict = {"channel_id": channel_id}
        if status_filter == "archived":
            query["status"] = "archived"
        elif status_filter and status_filter != "all":
            query["status"] = status_filter
        else:
            # Archived videos are soft-deleted tombstones — kept out of the
            # default and "all" views; fetch them with status_filter="archived".
            query["status"] = {"$ne": "archived"}
        if verification_status:
            if verification_status == "missing":
                query["verification_status"] = None
            else:
                query["verification_status"] = verification_status
        if suggest_n and suggest_n > 0:
            await self.db.videos.update_many(
                {"channel_id": channel_id, "suggested": True},
                {"$set": {"suggested": False, "updated_at": now_ist()}},
            )
            categories = (
                await self.db.categories.find({"channel_id": channel_id, "status": "active"})
                .sort("score", -1)
                .to_list(length=None)
            )
            cat_order = {c["name"]: idx for idx, c in enumerate(categories)}
            todo_videos = await self.db.videos.find({"channel_id": channel_id, "status": "todo"}).to_list(length=None)
            todo_videos.sort(key=lambda v: cat_order.get(v.get("category", ""), 9999))
            for v in todo_videos[:suggest_n]:
                await self.db.videos.update_one(
                    {"_id": v["_id"]}, {"$set": {"suggested": True, "updated_at": now_ist()}}
                )
        projection = {"retention": 0, "performance": 0}
        videos = await self.db.videos.find(query, projection).to_list(length=None)
        for v in videos:
            v.pop("_id", None)
            for key in ("scheduled_at", "published_at", "created_at", "updated_at"):
                if v.get(key) is not None:
                    v[key] = to_ist_iso(v[key])
        # Only the Videos tab shows this, and computing it is a live Instagram/YouTube call, so every
        # other caller gets the last known value instead of waiting on the platform.
        sync_status = (
            await self.get_sync_status(channel_id) if include_sync_status else self.cached_sync_status(channel_id)
        )
        return {"videos": videos, "sync_status": sync_status}

    async def update_video_status(self, channel_id: str, video_id: str, new_status: str) -> dict[str, Any]:
        transitions = {
            "todo": {"published", "ready", "processing"},
            "processing": {"ready", "queued", "todo"},
            "ready": {"todo", "published", "queued"},
            "queued": {"todo", "ready"},
            "scheduled": {"todo", "published"},
            "published": set(),
        }

        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError(f"Video {video_id} not found")

        old_status = video.get("status")
        if new_status not in transitions.get(old_status, set()):
            raise ValueError(f"Invalid transition {old_status}->{new_status}")

        update_fields: dict[str, Any] = {"status": new_status, "updated_at": now_ist()}
        if old_status == "ready":
            if video.get("r2_object_key"):
                await self._safe_delete_r2(video["r2_object_key"])
            await self.db.posting_queue.delete_one({"channel_id": channel_id, "video_id": video_id})
            update_fields["r2_object_key"] = None
        if old_status in ("queued", "scheduled"):
            await self.db.schedule_queue.delete_one({"channel_id": channel_id, "video_id": video_id})
            update_fields["scheduled_at"] = None
            if old_status == "queued" and new_status == "ready":
                last = await self.db.posting_queue.find_one({"channel_id": channel_id}, sort=[("position", -1)])
                await self.db.posting_queue.insert_one(
                    {
                        "channel_id": channel_id,
                        "video_id": video_id,
                        "position": (last["position"] + 1) if last else 1,
                        "added_at": now_ist(),
                    }
                )
        if new_status == "published":
            update_fields["published_at"] = now_ist()
        # A bounce marker only describes the current ready state; any manual move
        # off it (or onto a fresh ready) makes the marker stale, so drop it.
        await self.db.videos.update_one(
            {"_id": video["_id"]},
            {"$set": update_fields, "$unset": {"last_failure": ""}},
        )
        if video.get("category") and (new_status == "published" or old_status == "published"):
            await recompute_category(channel_id, video["category"], self.db)
        return {"ok": True, "video_id": video_id, "status": new_status}

    async def dismiss_failure(self, channel_id: str, video_id: str) -> dict[str, Any]:
        """Clear a video's ``last_failure`` marker without changing its status.

        Acknowledges a bounced-back video: it stays ``ready`` and moves out of the
        "needs attention" group. Idempotent — a video with no marker still returns ok.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError(f"Video {video_id} not found")
        await self.db.videos.update_one(
            {"channel_id": channel_id, "video_id": video_id},
            {"$set": {"updated_at": now_ist()}, "$unset": {"last_failure": ""}},
        )
        return {"ok": True, "video_id": video_id}

    async def verify_params(
        self,
        channel_id: str,
        video_id: str,
        content_params: dict[str, str | int | float | bool | None] | None,
        category: str | None,
    ) -> None:
        """Save the owner's corrected params and category, and mark the video verified.

        This used to set only the status: the corrections the Verify window sent were
        dropped, so a fixed value quietly reverted to the AI's guess.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id}, {"category": 1})
        if not video:
            raise ValueError("Video not found")
        fields: dict[str, Any] = {"verification_status": "verified", "updated_at": now_ist()}
        if content_params is not None:
            fields["content_params"] = content_params
        old_category = video.get("category")
        new_category = category if category and category != old_category else None
        if new_category:
            fields["category"] = new_category
        await self.db.videos.update_one({"channel_id": channel_id, "video_id": video_id}, {"$set": fields})
        if new_category:
            await self.db.analysis_history.update_many(
                {"channel_id": channel_id, "video_id": video_id}, {"$set": {"category": new_category}}
            )
            # Both categories' aggregates count this video; each must be recounted.
            if old_category:
                await recompute_category(channel_id, old_category, self.db)
            await recompute_category(channel_id, new_category, self.db)

    async def change_video_category(
        self, channel_id: str, video_id: str, old_cat_id: str, new_cat_id: str
    ) -> dict[str, Any]:

        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        old_cat = await self.db.categories.find_one({"id": old_cat_id, "channel_id": channel_id})
        new_cat = await self.db.categories.find_one({"id": new_cat_id, "channel_id": channel_id})
        if not old_cat or not new_cat:
            raise ValueError("Category not found")
        old_name, new_name = old_cat["name"], new_cat["name"]
        await self.db.videos.update_one(
            {"channel_id": channel_id, "video_id": video_id},
            {"$set": {"category": new_name, "updated_at": now_ist()}},
        )
        await self.db.analysis_history.update_many(
            {"channel_id": channel_id, "video_id": video_id}, {"$set": {"category": new_name}}
        )
        await recompute_category(channel_id, old_name, self.db)
        await recompute_category(channel_id, new_name, self.db)
        return {
            "ok": True,
            "video_id": video_id,
            "old_category": old_name,
            "new_category": new_name,
        }

    async def delete_video(self, channel_id: str, video_id: str, delete_on_platform: bool = False) -> dict[str, Any]:
        """Remove a video from our library, and optionally from the live platform.

        By default (``delete_on_platform=False``) this removes only our copy — the
        R2 file, the ``videos`` record, and any posting/schedule-queue entries —
        exactly as it always has. The live YouTube/Instagram post is untouched.

        With ``delete_on_platform=True`` the published post is also deleted on the
        platform *first* — YouTube via the Data API, Instagram via the Graph API
        (Facebook-Login channels only; it needs ``instagram_manage_contents``).
        Only if that succeeds do we remove our copy, so a transient failure leaves
        the record (and its platform id) intact for a retry. A video that was never
        published, or an Instagram-Login channel that cannot delete, has nothing we
        can remove there — the local delete still proceeds and ``platform_error``
        explains why the live post (if any) remains.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")

        platform_deleted = False
        platform_error: str | None = None

        if delete_on_platform:
            channel = await self.db.channels.find_one({"channel_id": channel_id})
            platform = get_channel_platform(channel or {})
            youtube_video_id = video.get("youtube_video_id")

            if platform == "instagram":
                instagram_media_id = video.get("instagram_media_id")
                if not instagram_media_id:
                    platform_error = "Video is not published on Instagram — nothing to delete there"
                else:
                    ig = await self._get_instagram_service(channel_id)
                    if not ig:
                        raise RuntimeError("Cannot delete on Instagram: channel has no valid Instagram token")
                    try:
                        await asyncio.to_thread(ig.delete_media, instagram_media_id)
                        platform_deleted = True
                    except ValueError as exc:
                        # A permanent limitation (e.g. the Instagram-Login path cannot
                        # delete), not a transient failure — proceed with the local
                        # delete and report why the live post remains.
                        platform_error = str(exc)
                    except Exception as exc:
                        # Transient/permission failure — keep our record for a retry
                        # (e.g. after re-auth granting instagram_manage_contents).
                        logger.exception("Platform delete failed for Instagram media %s", instagram_media_id)
                        raise RuntimeError(f"Failed to delete media on Instagram: {exc}") from exc
            elif platform == "threads":
                threads_media_id = video.get("threads_media_id")
                if not threads_media_id:
                    platform_error = "Video is not published on Threads — nothing to delete there"
                else:
                    th = await ThreadsServiceManager(self.db).get_service(channel_id)
                    if not th:
                        raise RuntimeError("Cannot delete on Threads: channel has no Threads token")
                    try:
                        await asyncio.to_thread(th.delete_post, threads_media_id)
                        platform_deleted = True
                    except Exception as exc:
                        # Keep our record (and its Threads id) so the delete can be retried.
                        logger.exception("Platform delete failed for Threads post %s", threads_media_id)
                        raise RuntimeError(f"Failed to delete post on Threads: {exc}") from exc
            elif not youtube_video_id:
                platform_error = "Video is not published on YouTube — nothing to delete there"
            else:
                yt = await self._get_youtube_service(channel_id)
                if not yt:
                    # No token means we cannot act on the platform. Abort rather
                    # than delete our copy and silently orphan the live video.
                    raise RuntimeError("Cannot delete on YouTube: channel has no valid YouTube token")
                try:
                    await asyncio.to_thread(yt.delete_video, youtube_video_id)
                    platform_deleted = True
                except Exception as exc:
                    # Keep our record (and youtube_video_id) so the user can retry.
                    logger.exception("Platform delete failed for YouTube video %s", youtube_video_id)
                    raise RuntimeError(f"Failed to delete video on YouTube: {exc}") from exc

        if video.get("r2_object_key"):
            await self._safe_delete_r2(video["r2_object_key"])
        await self.db.posting_queue.delete_one({"channel_id": channel_id, "video_id": video_id})
        await self.db.schedule_queue.delete_one({"channel_id": channel_id, "video_id": video_id})
        # Soft delete: keep the record as an "archived" tombstone rather than
        # dropping it, so deletion history survives and — crucially — sync still
        # de-dupes by the retained platform id (a locally-removed but still-live
        # video is not re-imported as new). The R2 file is purged above, so
        # r2_object_key is cleared to reflect that the uploaded copy is gone.
        await self.db.videos.update_one(
            {"_id": video["_id"]},
            {
                "$set": {
                    "status": "archived",
                    "archived_at": now_ist(),
                    "archived_from_status": video.get("status"),
                    "platform_deleted": platform_deleted,
                    "platform_delete_error": platform_error,
                    "r2_object_key": None,
                    "updated_at": now_ist(),
                }
            },
        )
        return {
            "ok": True,
            "video_id": video_id,
            "deleted": True,
            "archived": True,
            "platform_deleted": platform_deleted,
            "platform_error": platform_error,
        }

    async def playback_url(self, channel_id: str, video_id: str) -> str:
        """A short-lived link to play the video's stored file in the browser.

        Raises ``ValueError`` for an unknown video and ``FileNotFoundError`` when
        there is no stored file — published videos usually lose theirs to the
        storage purge, and those play on the platform instead.
        """
        doc = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id}, {"r2_object_key": 1})
        if not doc:
            raise ValueError(f"Video '{video_id}' not found")
        key = doc.get("r2_object_key")
        if not key or self.r2 is None:
            raise FileNotFoundError("This video has no stored file to play")
        r2 = self.r2
        # Checked rather than presigned blind: a purged file would otherwise give
        # the browser a link that 404s inside the player with no explanation.
        if not await asyncio.to_thread(r2.file_exists, key):
            raise FileNotFoundError("This video's stored file has been removed (usually after publishing)")
        return await asyncio.to_thread(r2.generate_presigned_url, key, PLAYBACK_URL_TTL_SECONDS, "video/mp4")

    async def restore_video(self, channel_id: str, video_id: str) -> dict[str, Any]:
        """Restore an archived (soft-deleted) video to its pre-deletion status.

        The R2 file was purged when the video was archived, so a restored video
        that relied on that uploaded copy will need a re-download before it can
        be reposted. If the delete was local-only, the live platform post is
        untouched and the restored record simply points at it again.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        if video.get("status") != "archived":
            raise ValueError("Video is not archived")
        restored_status = video.get("archived_from_status") or "published"
        await self.db.videos.update_one(
            {"_id": video["_id"]},
            {
                "$set": {"status": restored_status, "updated_at": now_ist()},
                "$unset": {
                    "archived_at": "",
                    "archived_from_status": "",
                    "platform_deleted": "",
                    "platform_delete_error": "",
                },
            },
        )
        return {"ok": True, "video_id": video_id, "restored": True, "status": restored_status}

    async def upload_video(self, channel_id: str, video_id: str, file: Any) -> dict[str, Any]:
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        if video.get("status") != "todo":
            raise ValueError("Video must be in 'todo' status")
        key = f"{channel_id}/{video_id}.mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as tmp:
            await asyncio.to_thread(shutil.copyfileobj, file.file, tmp)
            tpath = tmp.name
        with open(tpath, "rb") as f:
            assert self.r2 is not None
            self.r2.upload_video(f, key)
        now = now_ist()
        await self.db.videos.update_one(
            {"_id": video["_id"]},
            {"$set": {"status": "ready", "r2_object_key": key, "updated_at": now}},
        )
        last = await self.db.posting_queue.find_one({"channel_id": channel_id}, sort=[("position", -1)])
        await self.db.posting_queue.insert_one(
            {
                "channel_id": channel_id,
                "video_id": video_id,
                "position": (last["position"] + 1) if last else 1,
                "added_at": now,
            }
        )
        self.trigger_retention_analysis(channel_id, video_id, local_video_path=tpath)
        return {"ok": True}

    async def repost_video(self, channel_id: str, video_id: str, data: dict[str, Any]) -> dict[str, Any]:
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        platform = get_channel_platform(channel or {})
        new_id = str(uuid.uuid4())
        tid = data.get("target_channel_id") or channel_id

        # Reposts should not be 'todo' (which represents ideas).
        # They start as 'ready' (or 'queued' if we know they are going to be scheduled).
        now = now_ist()
        sch_at = data.get("scheduled_at")
        # We start as 'processing' regardless of schedule.
        # The background download task will promote it to 'ready' or 'queued' once the file is in R2.
        initial_status = "processing"

        # Increment repost_count on the original and capture repost_index for the new video
        await self.db.videos.update_one(
            {"video_id": video_id},
            {"$inc": {"repost_count": 1}, "$set": {"updated_at": now}},
        )
        updated_original = await self.db.videos.find_one({"video_id": video_id})
        repost_index = (updated_original or {}).get("repost_count", 1)

        if platform == "instagram":
            src_ig = video.get("instagram_media_id")
            src_r2 = video.get("r2_object_key")
            if not src_ig and not src_r2:
                raise ValueError(
                    "Cannot repost this reel: it has no Instagram media id and no stored video file. "
                    "Sync the channel or ensure the video was uploaded through this app."
                )
            doc = {
                "channel_id": tid,
                "video_id": new_id,
                "title": data["title"],
                "description": data.get("description", ""),
                "tags": data.get("tags", []),
                "category": video.get("category") or "Uncategorized",
                "status": initial_status,
                "youtube_video_id": None,
                "instagram_media_id": src_ig,
                "thumbnail_url": video.get("thumbnail_url"),
                "scheduled_at": sch_at,
                "is_repost": True,
                "original_video_id": video_id,
                "repost_index": repost_index,
                "repost_count": 0,
                "created_at": now,
                "updated_at": now,
            }
            await self.db.videos.insert_one(doc)
            if data.get("instant"):
                assert self.r2 is not None
                if src_r2:
                    key = src_r2  # reuse same R2 object — no copy needed
                else:
                    ig = await self._get_instagram_service(channel_id)
                    if not ig:
                        raise ValueError("No Instagram token")
                    assert src_ig is not None
                    media_url = await asyncio.to_thread(ig.get_reel_media_url, src_ig)
                    key = await download_instagram_media_to_r2(tid, media_url, self.r2)

                await self.db.videos.update_one(
                    {"video_id": new_id},
                    {
                        "$set": {
                            "r2_object_key": key,
                            "status": "queued" if (sch_at and sch_at > now_ist()) else "ready",
                            "updated_at": now_ist(),
                        }
                    },
                )

                # Add to appropriate queue since it's instant
                if sch_at and sch_at > now_ist():
                    last = await self.db.schedule_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                    await self.db.schedule_queue.insert_one(
                        {
                            "channel_id": tid,
                            "video_id": new_id,
                            "position": (last["position"] + 1) if last else 1,
                            "scheduled_at": sch_at,
                            "added_at": now,
                        }
                    )
                else:
                    last = await self.db.posting_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                    await self.db.posting_queue.insert_one(
                        {
                            "channel_id": tid,
                            "video_id": new_id,
                            "position": (last["position"] + 1) if last else 1,
                            "added_at": now,
                        }
                    )
            else:
                self.trigger_repost_download(
                    channel_id,
                    new_id,
                    target_channel_id=tid,
                    instagram_media_id=None if src_r2 else src_ig,
                    source_r2_key=src_r2 if src_r2 else None,
                )
            return {"ok": True, "new_video_id": new_id}

        if not video.get("youtube_video_id") and not video.get("r2_object_key"):
            raise ValueError("Original YouTube video not found and no R2 file available to repost")

        doc = {
            "channel_id": tid,
            "video_id": new_id,
            "title": data.get("title") or (video.get("title") or ""),
            "description": data.get("description", ""),
            "tags": data.get("tags", []),
            "category": video.get("category") or "Uncategorized",
            "status": initial_status,
            "youtube_video_id": video.get("youtube_video_id"),
            "thumbnail_url": video.get("thumbnail_url"),
            "scheduled_at": sch_at,
            "is_repost": True,
            "original_video_id": video_id,
            "repost_index": repost_index,
            "repost_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        await self.db.videos.insert_one(doc)
        if data.get("instant"):
            assert self.r2 is not None
            src_r2 = video.get("r2_object_key")
            if src_r2:
                key = src_r2  # reuse same R2 object — no copy needed
            else:
                key = await download_youtube_video_to_r2(video["youtube_video_id"], tid, self.r2)

            await self.db.videos.update_one(
                {"video_id": new_id},
                {
                    "$set": {
                        "r2_object_key": key,
                        "status": "queued" if (sch_at and sch_at > now_ist()) else "ready",
                        "updated_at": now_ist(),
                    }
                },
            )

            # Add to appropriate queue since it's instant
            if sch_at and sch_at > now_ist():
                last = await self.db.schedule_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                await self.db.schedule_queue.insert_one(
                    {
                        "channel_id": tid,
                        "video_id": new_id,
                        "position": (last["position"] + 1) if last else 1,
                        "scheduled_at": sch_at,
                        "added_at": now,
                    }
                )
            else:
                last = await self.db.posting_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                await self.db.posting_queue.insert_one(
                    {
                        "channel_id": tid,
                        "video_id": new_id,
                        "position": (last["position"] + 1) if last else 1,
                        "added_at": now,
                    }
                )
        else:
            src_r2 = video.get("r2_object_key")
            self.trigger_repost_download(
                channel_id,
                new_id,
                target_channel_id=tid,
                youtube_video_id=None if src_r2 else video["youtube_video_id"],
                source_r2_key=src_r2 if src_r2 else None,
            )
        return {"ok": True, "new_video_id": new_id}

    async def mark_repost_status(
        self,
        channel_id: str,
        video_id: str,
        is_repost: bool,
        original_video_id: str | None,
    ) -> dict:
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")

        now = now_ist()

        if is_repost:
            if not original_video_id:
                raise ValueError("original_video_id is required when marking as repost")
            original = await self.db.videos.find_one({"video_id": original_video_id})
            if not original:
                raise ValueError("Original video not found")

            # Un-link from any previous original first
            prev_original_id = video.get("original_video_id")
            if prev_original_id and prev_original_id != original_video_id:
                await self.db.videos.update_one(
                    {"video_id": prev_original_id},
                    {"$inc": {"repost_count": -1}, "$set": {"updated_at": now}},
                )

            # Increment repost_count on new original
            if not video.get("is_repost") or prev_original_id != original_video_id:
                await self.db.videos.update_one(
                    {"video_id": original_video_id},
                    {"$inc": {"repost_count": 1}, "$set": {"updated_at": now}},
                )
            updated_original = await self.db.videos.find_one({"video_id": original_video_id})
            repost_index = (updated_original or {}).get("repost_count", 1)

            await self.db.videos.update_one(
                {"video_id": video_id},
                {
                    "$set": {
                        "is_repost": True,
                        "original_video_id": original_video_id,
                        "repost_index": repost_index,
                        "updated_at": now,
                    }
                },
            )
        else:
            # Un-mark as repost — decrement original's repost_count
            prev_original_id = video.get("original_video_id")
            if prev_original_id:
                await self.db.videos.update_one(
                    {"video_id": prev_original_id},
                    {"$inc": {"repost_count": -1}, "$set": {"updated_at": now}},
                )
            await self.db.videos.update_one(
                {"video_id": video_id},
                {
                    "$set": {
                        "is_repost": False,
                        "original_video_id": None,
                        "repost_index": None,
                        "updated_at": now,
                    }
                },
            )

        return {"ok": True}

    def trigger_retention_analysis(self, channel_id: str, video_id: str, local_video_path: str | None = None) -> None:

        if self.r2 and self.gemini:
            create_monitored_task(
                run_retention_analysis(
                    channel_id,
                    video_id,
                    self.db,
                    self.r2,
                    self.gemini,
                    local_video_path=local_video_path,
                ),
                feature="Retention analysis (scheduled from VideoService)",
                context={"channel_id": channel_id, "video_id": video_id},
            )
        else:
            # Uploads are created "processing" and only become postable once
            # analysis writes their packaging. If it cannot run, the video would
            # sit stranded — never silently: surface it so it can be re-triggered.
            logger.warning(
                "Retention analysis skipped for video %s (r2/gemini unavailable) — it will remain 'processing'",
                video_id,
            )

    def trigger_repost_download(
        self,
        channel_id: str,
        new_video_id: str,
        target_channel_id: str | None = None,
        *,
        youtube_video_id: str | None = None,
        instagram_media_id: str | None = None,
        source_r2_key: str | None = None,
    ) -> None:

        if self.r2:

            async def _job():
                try:
                    tid = target_channel_id or channel_id
                    assert self.r2 is not None
                    if youtube_video_id:
                        key = await download_youtube_video_to_r2(youtube_video_id, tid, self.r2)
                    elif source_r2_key:
                        key = source_r2_key  # reuse same R2 object — no copy needed
                    elif instagram_media_id:
                        ig = await self._get_instagram_service(channel_id)
                        if not ig:
                            raise RuntimeError("No Instagram token")
                        media_url = await asyncio.to_thread(ig.get_reel_media_url, instagram_media_id)
                        key = await download_instagram_media_to_r2(tid, media_url, self.r2)
                    else:
                        raise RuntimeError(
                            "Repost download requires youtube_video_id, instagram_media_id, or source_r2_key"
                        )
                    video = await self.db.videos.find_one({"channel_id": tid, "video_id": new_video_id})
                    if not video:
                        return
                    now = now_ist()
                    # Determine final status based on whether it's scheduled
                    sch_at = video.get("scheduled_at")
                    if sch_at and sch_at.tzinfo is None:
                        from app.timezone import UTC

                        sch_at = sch_at.replace(tzinfo=UTC)
                    final_status = "queued" if (sch_at and sch_at > now) else "ready"

                    upd = {"r2_object_key": key, "updated_at": now, "status": final_status}

                    if final_status == "queued":
                        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
                        last = await self.db.schedule_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                        await self.db.schedule_queue.insert_one(
                            {
                                "channel_id": tid,
                                "video_id": new_video_id,
                                "position": (last["position"] + 1) if last else 1,
                                "scheduled_at": sch_at,
                                "added_at": now,
                            }
                        )
                    else:
                        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
                        last = await self.db.posting_queue.find_one({"channel_id": tid}, sort=[("position", -1)])
                        await self.db.posting_queue.insert_one(
                            {
                                "channel_id": tid,
                                "video_id": new_video_id,
                                "position": (last["position"] + 1) if last else 1,
                                "added_at": now,
                            }
                        )

                except Exception as e:
                    tid = target_channel_id or channel_id
                    # Reset status on failure so it's not stuck in 'processing'
                    try:
                        await self.db.videos.update_one(
                            {"channel_id": tid, "video_id": new_video_id},
                            {"$set": {"status": "ready", "updated_at": now_ist()}},
                        )
                    except Exception as exc:
                        # The video stays in its previous status indefinitely with no
                        # other signal that the transition failed.
                        logger.error(
                            "Failed to mark repost '%s' ready on channel '%s': %s",
                            new_video_id,
                            tid,
                            exc,
                        )

                    ctx: dict[str, Any] = {
                        "channel_id": channel_id,
                        "new_video_id": new_video_id,
                        "target_channel_id": tid,
                    }
                    if youtube_video_id:
                        ctx["youtube_video_id"] = youtube_video_id
                    if instagram_media_id:
                        ctx["instagram_media_id"] = instagram_media_id
                    if source_r2_key:
                        ctx["source_r2_key"] = source_r2_key
                    await report_error(
                        feature="Repost download → R2",
                        message=f"Repost download failed: {e!s}",
                        exception=e,
                        context=ctx,
                    )

            create_monitored_task(_job(), feature="Repost download job", context={"new_video_id": new_video_id})

    def _store_custom_thumbnail(self, channel_id: str, video_id: str, thumbnail: Any) -> tuple[str, str] | None:
        """Put an uploader-supplied thumbnail in R2. Returns ``(key, url)``.

        Kept under a distinct ``-custom`` key so it cannot be clobbered by the
        frame the analysis extracts, which writes ``{video_id}.jpg``.

        The key is returned as well as the URL because the URL is presigned and
        expires: anything that needs the image later — Instagram fetching it as a
        reel cover, weeks after upload — has to mint a fresh one rather than
        reuse this.

        A thumbnail is a nicety, so a failure here is logged and swallowed rather
        than failing an upload whose video landed fine — the caller gets None and
        the video simply has no custom thumbnail.
        """
        if thumbnail is None or self.r2 is None:
            return None
        try:
            key = f"{channel_id}/thumbnails/{video_id}-custom.jpg"
            self.r2.upload_video(thumbnail, key)
            # 7 days is the SigV4 maximum, and what the analysis path uses.
            return key, str(self.r2.generate_presigned_url(key, expires_in=604800))
        except Exception as exc:
            logger.error("Could not store the custom thumbnail for %s: %s", video_id, exc)
            return None

    async def create_video(
        self,
        channel_id: str,
        file: Any,
        title: str,
        description: str = "",
        tags: str = "",
        category: str | None = None,
        content_params: str | None = None,
        scheduled_at: str | None = None,
        analyze: bool = True,
        thumbnail: Any | None = None,
        description_first: bool = False,
    ) -> dict[str, Any]:
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            raise ValueError("Channel not found")
        params = json.loads(content_params) if content_params else None
        platform = get_channel_platform(channel)
        parsed_tags = [t.strip() for t in tags.split(",")] if tags else []
        sch_at = parse_ist(scheduled_at) if scheduled_at else None
        vid_id = str(uuid.uuid4())
        key = f"{channel_id}/{vid_id}.mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as tmp:
            await asyncio.to_thread(shutil.copyfileobj, file, tmp)
            tpath = tmp.name
        with open(tpath, "rb") as f:
            assert self.r2 is not None
            self.r2.upload_video(f, key)
        now = now_ist()
        # AI packaging is the source of truth for a video's metadata, so a fresh
        # upload is not postable until analysis completes: it starts "processing"
        # and promote_processing_to_ready flips it to "ready" (or its Instagram
        # schedule) afterward. No posting/schedule-queue entry is made here — a
        # processing video is not postable; promotion enqueues it when it is.
        doc = {
            "channel_id": channel_id,
            "video_id": vid_id,
            "title": title,
            "description": description,
            "description_first": description_first,
            "tags": parsed_tags,
            "category": category or "Uncategorized",
            "status": "processing",
            "r2_object_key": key,
            "content_params": params,
            "verification_status": "verified" if (category and params) else "unverified",
            # An Instagram upload-time schedule is kept as the intent; promotion honours it.
            "scheduled_at": sch_at if (sch_at and platform == "instagram") else None,
            "packaging_status": "pending" if analyze else "skipped",
            "created_at": now,
            "updated_at": now,
        }
        custom_thumb = self._store_custom_thumbnail(channel_id, vid_id, thumbnail)
        if custom_thumb:
            doc["thumbnail_r2_key"], doc["thumbnail_url"] = custom_thumb
            # Read by the analysis, which then leaves its own extracted frame
            # alone — an uploader who supplied a thumbnail has already decided.
            doc["custom_thumbnail"] = True
        await self.db.videos.insert_one(doc)
        if analyze:
            self.trigger_retention_analysis(channel_id, vid_id, local_video_path=tpath)
        else:
            # Nothing is going to write this video's metadata, so there is nothing
            # to wait for — release it the same way a completed analysis does, so
            # it lands on the posting queue and honours an upload-time Instagram
            # schedule rather than sitting in "processing" forever.
            from app.services.retention_analysis import promote_processing_to_ready

            await promote_processing_to_ready(self.db, channel_id, vid_id)
            promoted = await self.db.videos.find_one({"channel_id": channel_id, "video_id": vid_id})
            if promoted:
                doc = promoted
            # The analysis path deletes this on its way out; with no analysis
            # running, nobody else will.
            if os.path.exists(tpath):
                os.unlink(tpath)
        doc.pop("_id", None)
        return {"ok": True, "video": doc}

    async def expand_channels(
        self,
        channel_id: str,
        video_id: str,
        new_channel_ids: list[str],
        scheduled_at: str | None = None,
    ) -> dict[str, Any]:
        """After a video has been uploaded and analysed, expand it to more channels.

        Creates a new video record per channel (sharing the same R2 key) and
        generates platform-appropriate packaging using the already-computed
        retention analysis result — no re-upload, one text-only Gemini call
        per channel.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")

        r2_key = video.get("r2_object_key")
        if not r2_key:
            raise ValueError("Video has no R2 file — cannot expand to other channels")

        analysis_result = (video.get("retention") or {}).get("analysis") or {}
        thumb_url = (video.get("ai_packaging") or {}).get("thumbnail_url")

        now = now_ist()

        # Ensure primary video has a group_id so all records are linkable
        group_id = video.get("multi_channel_group_id") or str(uuid.uuid4())
        if not video.get("multi_channel_group_id"):
            await self.db.videos.update_one(
                {"video_id": video_id},
                {"$set": {"multi_channel_group_id": group_id, "updated_at": now}},
            )

        sch_at: datetime | None = None
        if scheduled_at:
            try:
                sch_at = parse_ist(scheduled_at)
            except Exception as exc:
                # sch_at stays None, so the caller asked for a scheduled video and
                # silently gets an unscheduled one that never publishes.
                logger.error(
                    "Invalid scheduled_at '%s' — video will NOT be scheduled: %s",
                    scheduled_at,
                    exc,
                )

        channel_videos: list[dict] = []

        for cid in new_channel_ids:
            ch = await self.db.channels.find_one({"channel_id": cid})
            if not ch:
                continue

            platform = get_channel_platform(ch)
            new_vid_id = str(uuid.uuid4())

            # Created "processing" — packaged just below, then promoted. Not postable
            # (and not queued) until its packaging is written.
            doc: dict[str, Any] = {
                "channel_id": cid,
                "video_id": new_vid_id,
                "title": video.get("title", ""),
                "description": video.get("description", ""),
                "tags": video.get("tags", []),
                "category": video.get("category", "Uncategorized"),
                "status": "processing",
                "r2_object_key": r2_key,
                "multi_channel_group_id": group_id,
                "packaging_status": "analyzing",
                # An Instagram upload-time schedule is kept as the intent; promotion honours it.
                "scheduled_at": sch_at if (sch_at and platform == "instagram") else None,
                "created_at": now,
                "updated_at": now,
            }
            await self.db.videos.insert_one(doc)

            # Generate platform-specific packaging using existing analysis
            packaging: dict | None = None
            if self.gemini and analysis_result:
                try:
                    packaging = await self.gemini.generate_platform_packaging(
                        analysis_result=analysis_result,
                        platform=platform,
                        channel_name=ch.get("name", ""),
                        default_description=ch.get("default_description", ""),
                        default_tags=ch.get("default_tags") or [],
                    )
                    if thumb_url:
                        packaging["thumbnail_url"] = thumb_url
                except Exception:
                    packaging = None

            pkg_status = "completed" if packaging else "failed"
            pkg_updates: dict[str, Any] = {"packaging_status": pkg_status, "updated_at": now}
            if packaging:
                pkg_updates["ai_packaging"] = packaging
                titles = packaging.get("suggested_titles")
                if titles and isinstance(titles, list) and titles:
                    pkg_updates["title"] = titles[0]
                desc = packaging.get("suggested_description")
                if desc:
                    pkg_updates["description"] = desc
                raw_tags = packaging.get("suggested_tags")
                if raw_tags:
                    pkg_updates["tags"] = (
                        raw_tags
                        if isinstance(raw_tags, list)
                        else [t.strip() for t in raw_tags.split(",") if t.strip()]
                    )

            await self.db.videos.update_one({"video_id": new_vid_id}, {"$set": pkg_updates})
            # Packaging done — promote to "ready" (or its Instagram schedule). A
            # channel whose packaging failed stays "processing" (guarded inside).
            await promote_processing_to_ready(self.db, cid, new_vid_id)

            channel_videos.append(
                {
                    "channel_id": cid,
                    "video_id": new_vid_id,
                    "packaging_status": pkg_status,
                    "ai_packaging": packaging,
                    "title": pkg_updates.get("title", doc["title"]),
                    "description": pkg_updates.get("description", doc["description"]),
                    "tags": pkg_updates.get("tags", doc["tags"]),
                }
            )

        return {"ok": True, "group_id": group_id, "channel_videos": channel_videos}

    async def create_multi_channel_video(
        self,
        primary_channel_id: str,
        file: Any,
        channels: list[dict],
        analyze: bool = True,
        thumbnail: Any | None = None,
    ) -> dict[str, Any]:
        """Upload a video file once and create records for every target channel.

        All records share the same R2 object key.  AI packaging (retention
        analysis) runs once on the primary channel's record; after it
        completes the service propagates platform-appropriate packaging to
        every sibling record.

        Parameters
        ----------
        primary_channel_id:
            The channel the file is uploaded under.  Also used as the R2
            prefix for the object key.
        file:
            File-like object (from the multipart upload).
        channels:
            List of per-channel configs::

                [
                  {
                    "channel_id": "...",
                    "title": "...",
                    "description": "...",
                    "tags": [...],          # list[str]
                    "category": "...",
                    "content_params": {...},
                    "scheduled_at": "...",  # ISO string or None
                  },
                  ...
                ]

        Returns
        -------
        {"ok": True, "group_id": ..., "primary_video_id": ...,
         "channel_videos": [{"channel_id": ..., "video_id": ...}, ...]}
        """
        if not channels:
            raise ValueError("At least one channel config is required")
        assert self.r2 is not None

        group_id = str(uuid.uuid4())
        primary_vid_id = str(uuid.uuid4())
        r2_key = f"{primary_channel_id}/{primary_vid_id}.mp4"

        # ── 1. Upload file to R2 once ────────────────────────────────────
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as tmp:
            await asyncio.to_thread(shutil.copyfileobj, file, tmp)
            tpath = tmp.name
        with open(tpath, "rb") as f:
            self.r2.upload_video(f, r2_key)

        # Stored once under the primary's id; every sibling points at the same object.
        custom_thumb = self._store_custom_thumbnail(primary_channel_id, primary_vid_id, thumbnail)

        now = now_ist()
        channel_videos: list[dict] = []
        primary_doc: dict | None = None

        # ── 2. Create a video record for every target channel ────────────
        for ch_cfg in channels:
            cid = ch_cfg["channel_id"]
            channel = await self.db.channels.find_one({"channel_id": cid})
            if not channel:
                continue

            is_primary = cid == primary_channel_id
            vid_id = primary_vid_id if is_primary else str(uuid.uuid4())
            platform = get_channel_platform(channel)

            raw_tags = ch_cfg.get("tags") or []
            parsed_tags = (
                [t.strip() for t in raw_tags.split(",") if t.strip()] if isinstance(raw_tags, str) else list(raw_tags)
            )

            sch_at: datetime | None = None
            if ch_cfg.get("scheduled_at"):
                try:
                    sch_at = parse_ist(ch_cfg["scheduled_at"])
                except Exception as exc:
                    # As above: the video lands unscheduled with no error surfaced.
                    logger.error(
                        "Invalid scheduled_at '%s' for channel '%s' — video will NOT be scheduled: %s",
                        ch_cfg.get("scheduled_at"),
                        ch_cfg.get("channel_id", "?"),
                        exc,
                    )

            # Created "processing", not postable until AI packaging is written.
            # run_retention_analysis packages every sibling and promotes each to
            # "ready" (or its Instagram schedule); no queue entry is made here.
            doc = {
                "channel_id": cid,
                "video_id": vid_id,
                "title": ch_cfg.get("title", ""),
                "description": ch_cfg.get("description", ""),
                "tags": parsed_tags,
                "category": ch_cfg.get("category") or "Uncategorized",
                "status": "processing",
                "r2_object_key": r2_key,  # shared across all channel records
                "content_params": ch_cfg.get("content_params"),
                "verification_status": (
                    "verified" if (ch_cfg.get("category") and ch_cfg.get("content_params")) else "unverified"
                ),
                # An Instagram upload-time schedule is kept as the intent; promotion honours it.
                "scheduled_at": sch_at if (sch_at and platform == "instagram") else None,
                "packaging_status": "pending" if analyze else "skipped",
                "multi_channel_group_id": group_id,
                "created_at": now,
                "updated_at": now,
            }
            if custom_thumb:
                # One image, one R2 object, referenced by every sibling — the
                # file is identical and copying it per channel buys nothing.
                doc["thumbnail_r2_key"], doc["thumbnail_url"] = custom_thumb
                doc["custom_thumbnail"] = True
            await self.db.videos.insert_one(doc)
            channel_videos.append({"channel_id": cid, "video_id": vid_id})

            if is_primary:
                primary_doc = dict(doc)

        if not primary_doc:
            raise ValueError("Primary channel config missing from channels list")

        # ── 3. Trigger retention analysis once on the primary record ────
        #    retention_analysis.py will propagate packaging to siblings via
        #    multi_channel_group_id after the Gemini call completes.
        if analyze:
            self.trigger_retention_analysis(primary_channel_id, primary_vid_id, local_video_path=tpath)
        else:
            # No analysis means no sibling propagation either, so every record
            # has to be released on its own — each keeps the metadata it was
            # created with.
            from app.services.retention_analysis import promote_processing_to_ready

            for cv in channel_videos:
                await promote_processing_to_ready(self.db, cv["channel_id"], cv["video_id"])
            if os.path.exists(tpath):
                os.unlink(tpath)

        return {
            "ok": True,
            "group_id": group_id,
            "primary_video_id": primary_vid_id,
            "channel_videos": channel_videos,
        }

    async def schedule_video(
        self,
        channel_id: str,
        video_id: str,
        scheduled_at: datetime | None = None,
        first_comment: str | list[str] | None = None,
        trial_graduation: str | None = None,
        trial_check: TrialCheck | None = None,
        location_id: str | None = None,
        location_name: str | None = None,
        collaborators: list[str] | None = None,
    ) -> dict[str, Any]:

        settings = get_settings()
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            raise ValueError("Channel not found")
        platform = get_channel_platform(channel)
        comments = validate_comments(first_comment, platform)
        place = {
            **location_fields(location_id, location_name, platform),
            **collaborator_fields(collaborators, platform, str(channel.get("instagram_username") or "")),
        }
        if any(place.values()) and video_id.lower() == "all":
            # The same place (or co-author) on a whole queue is far more likely a mistake than an intention.
            raise ValueError("A location or collaborators can only be set when scheduling a single video")
        if comments and video_id.lower() == "all":
            # One comment across a whole queue is far more likely to be a
            # mistake than an intention, and it would be tedious to undo.
            raise ValueError("A first comment can only be set when scheduling a single video")
        if video_id.lower() == "all":
            entries = (
                await self.db.posting_queue.find({"channel_id": channel_id}).sort("position", 1).to_list(length=None)
            )
            vids = []
            for e in entries:
                v = await self.db.videos.find_one({"channel_id": channel_id, "video_id": e["video_id"]})
                # A reel's reserved fallback only goes out if that reel misses its bar.
                if v and v.get("status") == "ready" and not v.get("fallback_for"):
                    vids.append(v)
        else:
            v = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
            if not v or v.get("status") != "ready":
                raise ValueError("Video not ready")
            vids = [v]
        if not vids:
            raise ValueError("No videos to schedule")
        if scheduled_at and video_id.lower() != "all":
            slots = [scheduled_at]
        else:
            analysis = await self.db.analysis.find_one({"channel_id": channel_id})
            if not analysis:
                raise ValueError("No analysis found")
            existing = await self.db.schedule_queue.find({"channel_id": channel_id}).to_list(length=None)
            slots = compute_schedule_slots(
                analysis["best_posting_times"],
                [e.get("scheduled_at") for e in existing],
                len(vids),
                settings.TIMEZONE,
            )
        if len(slots) < len(vids):
            raise ValueError("Not enough slots")
        res = []
        for v_doc, slot in zip(vids, slots, strict=False):
            if comments:
                fields = pending_fields(comments)
                await self.db.videos.update_one({"_id": v_doc["_id"]}, {"$set": fields})
                # The workers read the doc handed to them, not a re-fetch.
                v_doc.update(fields)
            trial = {**trial_fields(trial_graduation, trial_check, v_doc.get("trial_graduation"), platform), **place}
            if trial:
                await self.db.videos.update_one({"_id": v_doc["_id"]}, {"$set": trial})
                v_doc.update(trial)
            r = await schedule_on_platform(
                db=self.db, platform=platform, channel_id=channel_id, video_doc=v_doc, scheduled_at=slot
            )
            res.append(r)
        return {"ok": True, "videos": res}

    async def set_video_privacy(self, channel_id: str, video_id: str, privacy_status: str) -> dict[str, Any]:
        """Change a published YouTube video's visibility.

        ``unlisted`` is the reversible way to retire a video: it leaves the
        channel page, search and recommendations while keeping its views, likes
        and comments, and nothing is destroyed — unlike a platform delete, which
        also takes the R2 master with it.

        Our own ``status`` is left alone. An unlisted video is still published;
        what changed is who can find it, and ``metadata.youtube_privacy_status``
        records that so the dashboard and the next sync agree.
        """
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            raise ValueError("Channel not found")
        if get_channel_platform(channel) != "youtube":
            raise ValueError("Visibility can only be changed on YouTube channels")

        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        youtube_video_id = video.get("youtube_video_id")
        if not youtube_video_id:
            raise ValueError("Video is not published on YouTube, so it has no visibility to change")

        yt = await self._get_youtube_service(channel_id)
        if not yt:
            raise ChannelNotConnectedError(f"Channel '{channel_id}' has no valid YouTube token")

        applied = await asyncio.to_thread(yt.set_video_privacy, youtube_video_id, privacy_status)

        await self.db.videos.update_one(
            {"_id": video["_id"]},
            {"$set": {"metadata.youtube_privacy_status": applied, "updated_at": now_ist()}},
        )
        return {
            "ok": True,
            "video_id": video_id,
            "youtube_video_id": youtube_video_id,
            "privacy_status": applied,
        }

    async def post_video_comment(self, channel_id: str, video_id: str, message: str) -> dict[str, Any]:
        """Post a comment from the channel's own account on one of its videos.

        Works on anything already live on the platform, whether or not it was
        scheduled with a first comment — this is the manual equivalent.

        Neither platform can pin a comment through its API, so an early comment
        is as close as this gets.
        """
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            raise ValueError("Channel not found")
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")

        platform = get_channel_platform(channel)
        comment = validate_comment(message, platform)
        if not comment:
            raise ValueError("Comment is empty")

        id_field = platform_id_field(platform)
        platform_video_id = video.get(id_field) if id_field else None
        if not platform_video_id:
            raise ValueError(f"This video is not live on {platform} yet, so it cannot be commented on")

        if platform == "youtube":
            service = await self._get_youtube_service(channel_id)
        else:
            service = await self._get_instagram_service(channel_id)
        if not service:
            raise ChannelNotConnectedError(f"Channel '{channel_id}' is not connected to {platform}")

        # Both platform clients are blocking, so they go off the event loop.
        comment_id = await asyncio.to_thread(service.post_comment, platform_video_id, comment)
        logger.success("Posted a comment on %s video '%s' (comment_id=%s)", platform, video_id, comment_id)
        return {"ok": True, "video_id": video_id, "platform": platform, "comment_id": comment_id}

    async def reschedule_video(
        self,
        channel_id: str,
        video_id: str,
        new_time: datetime | None = None,
        first_comment: str | list[str] | None = None,
        trial_graduation: str | None = None,
        trial_check: TrialCheck | None = None,
        location_id: str | None = None,
        location_name: str | None = None,
        collaborators: list[str] | None = None,
    ) -> dict[str, Any]:
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        platform = get_channel_platform(channel) if channel else "youtube"
        comments = validate_comments(first_comment, platform)
        trial = {
            **trial_fields(trial_graduation, trial_check, video.get("trial_graduation"), platform),
            **location_fields(location_id, location_name, platform),
            **collaborator_fields(collaborators, platform, str((channel or {}).get("instagram_username") or "")),
        }
        if video.get("status") == "scheduled":
            return await self._reschedule_on_youtube(channel_id, video, platform, new_time, first_comment, comments)
        if video.get("status") != "queued":
            raise ValueError("Only a queued or scheduled video can be rescheduled")
        now = now_ist()
        upd: dict[str, Any] = {"scheduled_at": new_time, "updated_at": now}
        # Only touched when the caller says something about it: a reschedule that
        # omits the field must not silently wipe a comment set when scheduling.
        if first_comment is not None:
            upd.update(pending_fields(comments))
        upd.update(trial)
        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
        await self.db.schedule_queue.update_one(
            {"channel_id": channel_id, "video_id": video_id}, {"$set": {"scheduled_at": new_time}}
        )
        return {"ok": True, "scheduled_at": to_ist_iso(new_time) if new_time else None}

    async def update_trial_check(self, channel_id: str, video_id: str, check: TrialCheck) -> dict[str, Any]:
        """Change the graduate check of a manual trial reel that is already live and still being checked."""
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        if video.get("status") != "published":
            raise ValueError("Only a published reel's running check can be edited here; reschedule it instead")
        fields = edit_running_check(video, check, now_ist())
        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": {**fields, "updated_at": now_ist()}})
        return {
            "ok": True,
            "trial_check": fields["trial_check"],
            "next_check_at": to_ist_iso(fields["trial_check_due_at"]),
        }

    async def _reschedule_on_youtube(
        self,
        channel_id: str,
        video: dict[str, Any],
        platform: str,
        new_time: datetime | None,
        first_comment: str | list[str] | None,
        comments: list[str],
    ) -> dict[str, Any]:
        """Change the publish time of a video already uploaded to YouTube and waiting, private, to go live.

        YouTube holds the schedule (``publishAt``), so it is changed there first and our record only
        follows once YouTube has accepted it: if the call fails, our ``scheduled_at`` still matches
        what YouTube will actually do.
        """
        if platform != "youtube":
            raise ValueError(
                "Only YouTube videos can be rescheduled once scheduled; Instagram posts are held in our queue"
            )
        if new_time is None:
            raise ValueError("Choose the new publish time")
        youtube_video_id = video.get("youtube_video_id")
        if not youtube_video_id:
            raise ValueError("This video has not been uploaded to YouTube yet")
        publish_at = publish_at_for(new_time, now_ist())

        yt = await self._get_youtube_service(channel_id)
        if not yt:
            raise ChannelNotConnectedError(f"Channel '{channel_id}' has no valid YouTube token")
        try:
            applied = await asyncio.to_thread(yt.reschedule_video, youtube_video_id, publish_at)
        except HttpError as exc:
            # Google's own reason ("publishAt must be in the future", quota, a revoked grant) is what
            # lets the person fix it; a bare 400 would not.
            raise ValueError(f"YouTube refused the new time: {error_reason(exc)}") from exc

        upd: dict[str, Any] = {"scheduled_at": new_time, "updated_at": now_ist()}
        if first_comment is not None:
            upd.update(pending_fields(comments))
        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
        return {
            "ok": True,
            "scheduled_at": to_ist_iso(new_time),
            "youtube_publish_at": applied,
        }

    async def update_pending_video(
        self,
        channel_id: str,
        video_id: str,
        *,
        scheduled_at: datetime | None = None,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        tag_mode: str | None = "replace",
        category: str | None = None,
        thumbnail_url: str | None = None,
        first_comment: str | list[str] | None = None,
        trial_graduation: str | None = None,
        trial_check: TrialCheck | None = None,
        location_id: str | None = None,
        location_name: str | None = None,
        collaborators: list[str] | None = None,
        description_first: bool | None = None,
    ) -> dict[str, Any]:
        """Change any of a queued or scheduled video's details in one call; whatever is left out stays as it is.

        A queued video is held in our own queue, so this only touches our records. A scheduled YouTube
        video has already been uploaded and YouTube holds its time, title, description and tags, so those
        are changed there first, in one call, and our record follows only once YouTube has accepted them:
        if YouTube refuses, nothing here has moved and what we show still matches what will go live.
        """
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        status = video.get("status")
        if status not in ("queued", "scheduled"):
            raise ValueError("Only a queued or scheduled video can be updated here")
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        platform = get_channel_platform(channel) if channel else "youtube"

        new_tags = merged_tags(video.get("tags"), tags, tag_mode) if tags is not None else None
        check_snippet_limits(title, description, new_tags)
        comments = validate_comments(first_comment, platform)
        upd: dict[str, Any] = {
            **trial_fields(trial_graduation, trial_check, video.get("trial_graduation"), platform),
            **location_fields(location_id, location_name, platform),
            **collaborator_fields(collaborators, platform, str((channel or {}).get("instagram_username") or "")),
        }
        for key, value in (
            ("title", title),
            ("description", description),
            ("category", category),
            ("thumbnail_url", thumbnail_url),
            ("description_first", description_first),
        ):
            if value is not None:
                upd[key] = value
        if new_tags is not None:
            upd["tags"] = new_tags
        if first_comment is not None:
            upd.update(pending_fields(comments))
        if scheduled_at is not None:
            upd["scheduled_at"] = scheduled_at
        if not upd:
            raise ValueError("Nothing to update: send at least one field to change")

        result: dict[str, Any] = {"ok": True}
        if status == "scheduled":
            result.update(
                await self._update_on_youtube(channel_id, video, platform, scheduled_at, title, description, new_tags)
            )
        upd["updated_at"] = now_ist()
        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
        if status == "queued" and scheduled_at is not None:
            await self.db.schedule_queue.update_one(
                {"channel_id": channel_id, "video_id": video_id}, {"$set": {"scheduled_at": scheduled_at}}
            )
        result["scheduled_at"] = to_ist_iso(upd.get("scheduled_at") or video.get("scheduled_at"))
        return result

    async def _update_on_youtube(
        self,
        channel_id: str,
        video: dict[str, Any],
        platform: str,
        scheduled_at: datetime | None,
        title: str | None,
        description: str | None,
        tags: list[str] | None,
    ) -> dict[str, Any]:
        """Push a scheduled video's time and snippet fields to YouTube; returns what YouTube now holds."""
        if platform != "youtube":
            raise ValueError("Only YouTube videos can be updated once scheduled; Instagram posts are held in our queue")
        youtube_video_id = video.get("youtube_video_id")
        if not youtube_video_id:
            raise ValueError("This video has not been uploaded to YouTube yet")
        publish_at = publish_at_for(scheduled_at, now_ist()) if scheduled_at is not None else None
        if publish_at is None and title is None and description is None and tags is None:
            return {}  # only our own fields (category, comment) changed; YouTube holds none of them
        yt = await self._get_youtube_service(channel_id)
        if not yt:
            raise ChannelNotConnectedError(f"Channel '{channel_id}' has no valid YouTube token")
        try:
            applied = await asyncio.to_thread(
                yt.update_scheduled_video,
                youtube_video_id,
                publish_at=publish_at,
                title=title,
                description=description,
                tags=tags,
            )
        except HttpError as exc:
            raise ValueError(f"YouTube refused the change: {error_reason(exc)}") from exc
        return {"youtube_publish_at": applied["publish_at"]} if publish_at is not None else {}

    async def update_video_metadata(self, channel_id: str, video_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
        video = await self.db.videos.find_one({"channel_id": channel_id, "video_id": video_id})
        if not video:
            raise ValueError("Video not found")
        upd: dict = {"updated_at": now_ist()}
        for key in ("title", "description", "category", "thumbnail_url"):
            if metadata.get(key) is not None:
                upd[key] = metadata[key]
        if metadata.get("tags") is not None:
            upd["tags"] = merged_tags(video.get("tags"), metadata["tags"], metadata.get("tag_mode"))
        await self.db.videos.update_one({"_id": video["_id"]}, {"$set": upd})
        return {"ok": True}

    async def sync_videos(
        self, channel_id: str, instructions: str | None = None, incremental: bool = False
    ) -> dict[str, Any]:
        """Bring a channel's videos and their numbers up to date.

        ``incremental`` (the auto-sync) re-reads an Instagram reel's numbers only
        when it is under a week old or hasn't been read for a day; a sync someone
        asked for re-reads everything.
        """
        channel = await self.db.channels.find_one({"channel_id": channel_id})
        if not channel:
            raise ValueError("Channel not found")
        platform = get_channel_platform(channel)
        # What the sync is about to import changes the answer, so the next status check must ask again.
        _sync_status_cache.pop(channel_id, None)
        if platform == "youtube":
            result = await self._sync_youtube_videos(channel_id, channel, instructions, incremental)
        elif platform == "instagram":
            result = await self._sync_instagram_videos(channel_id, channel, instructions, incremental)
        elif platform == "threads":
            threads = await ThreadsServiceManager(self.db).get_service(channel_id)
            if not threads:
                raise ChannelNotConnectedError(f"Channel '{channel_id}' is not connected to Threads")
            result = await sync_threads_channel(self.db, threads, channel_id, now_ist(), incremental)
        else:
            return {"ok": True, "message": "Platform not supported"}
        await update_channel_task_status(self.db, channel_id, "video_sync")
        return result

    async def _sync_youtube_videos(
        self, channel_id: str, channel: dict, instructions: str | None, incremental: bool = False
    ) -> dict[str, Any]:
        yt = await self._get_youtube_service(channel_id)
        if not yt:
            raise ChannelNotConnectedError("No YouTube token")
        yt_vids = self._fetch_all_youtube_videos(yt, channel["youtube_channel_id"])
        db_ids = {
            doc["youtube_video_id"]
            async for doc in self.db.videos.find(
                {"channel_id": channel_id, "youtube_video_id": {"$ne": None}},
                {"youtube_video_id": 1},
            )
        }
        fetched_ids = {v["youtube_video_id"] for v in yt_vids}
        missing = await self._archive_missing_youtube_videos(channel_id, yt, fetched_ids)

        new_vids = [v for v in yt_vids if v["youtube_video_id"] not in db_ids]
        for v in [v for v in yt_vids if v["youtube_video_id"] in db_ids]:
            # Determine status based on privacy
            target_status = "published"
            if v.get("youtube_privacy_status") == "private":
                target_status = "scheduled"

            upd: dict[str, Any] = {
                "title": v["title"],
                "description": v["description"],
                "metadata.views": v["views"],
                "metadata.likes": v["likes"],
                "metadata.comments": v["comments"],
                "metadata.engagement_rate": v.get("engagement_rate"),
                "metadata.like_rate": v.get("like_rate"),
                "metadata.comment_rate": v.get("comment_rate"),
                "metadata.youtube_privacy_status": v.get("youtube_privacy_status"),
                "metadata.duration_seconds": v.get("duration_seconds"),
                "status": target_status,
                "updated_at": now_ist(),
            }

            # Update timing
            if target_status == "published":
                upd["published_at"] = v["published_at"] or now_ist()
            elif v.get("scheduled_at"):
                upd["scheduled_at"] = v["scheduled_at"]

            # Always overwrite with fresh URL — YouTube thumbnail URLs expire
            if v.get("thumbnail_url"):
                upd["thumbnail_url"] = v["thumbnail_url"]

            await self.db.videos.update_one(
                # No archived guard: a video present in this fetch is live on the
                # platform, so if it had been archived it should come back to
                # published. "Archived" tracks platform presence — this is how a
                # still-live (or reappeared) video self-heals out of the archive.
                {"channel_id": channel_id, "youtube_video_id": v["youtube_video_id"]},
                {"$set": upd},
            )

        if not new_vids:
            await self._refresh_youtube_insights(yt, channel_id, channel, yt_vids, incremental)
            return {"ok": True, "synced": 0, "missing": missing}
        # Categories only: the AI no longer guesses content params, and never writes the owner's properties.
        schema: list[dict[str, Any]] = []
        cats = [
            {"name": c["name"], "description": c.get("description", "")}
            async for c in self.db.categories.find({"channel_id": channel_id})
        ]
        inserted = 0
        for i in range(0, len(new_vids), 10):
            batch = new_vids[i : i + 10]
            results = await self._extract_params_and_categorize_batch(schema, cats, batch, instructions, "youtube")
            res_map = {r["youtube_video_id"]: r for r in results if "youtube_video_id" in r}
            for v in batch:
                ana = res_map.get(v["youtube_video_id"], {})
                cat = ana.get("category", "Uncategorized")
                if cat not in [c["name"] for c in cats]:
                    await self.db.categories.insert_one(
                        {
                            "id": str(uuid.uuid4()),
                            "channel_id": channel_id,
                            "name": cat,
                            "status": "active",
                            "created_at": now_ist(),
                        }
                    )
                    cats.append({"name": cat})
                target_status = "published"
                if v.get("youtube_privacy_status") == "private":
                    target_status = "scheduled"

                await self.db.videos.insert_one(
                    {
                        "channel_id": channel_id,
                        "video_id": str(uuid.uuid4()),
                        "youtube_video_id": v["youtube_video_id"],
                        "title": v["title"],
                        "description": v["description"],
                        "category": cat,
                        "status": target_status,
                        "published_at": v["published_at"] if target_status == "published" else None,
                        "scheduled_at": v.get("scheduled_at") if target_status == "scheduled" else None,
                        "thumbnail_url": v.get("thumbnail_url"),
                        "metadata": {
                            "views": v["views"],
                            "likes": v["likes"],
                            "comments": v["comments"],
                            "engagement_rate": v.get("engagement_rate"),
                            "like_rate": v.get("like_rate"),
                            "comment_rate": v.get("comment_rate"),
                            "youtube_privacy_status": v.get("youtube_privacy_status"),
                            "duration_seconds": v.get("duration_seconds"),
                        },
                        "verification_status": "unverified",
                        "created_at": now_ist(),
                    }
                )
                inserted += 1
        await self._refresh_youtube_insights(yt, channel_id, channel, yt_vids, incremental)
        return {"ok": True, "synced": inserted, "missing": missing}

    async def _refresh_youtube_insights(
        self,
        yt: YouTubeService,
        channel_id: str,
        channel: dict[str, Any],
        fetched: list[dict[str, Any]],
        incremental: bool,
    ) -> None:
        """Live-count readings every sync and the Analytics numbers once a day, after the videos are saved.

        Logged, not raised, for the same reason as the Instagram account insights:
        the videos' own numbers are already stored.
        """
        now = now_ist()
        # The Data API listed every upload with its live counts, so the channel's
        # sum is complete by construction (a failed fetch raises before this).
        totals = {
            "views": sum(int(v.get("views") or 0) for v in fetched),
            "likes": sum(int(v.get("likes") or 0) for v in fetched),
            "comments": sum(int(v.get("comments") or 0) for v in fetched),
            "posts": len(fetched),
        }
        try:
            await record_channel_totals(self.db, channel_id, "youtube", totals, now)
            await record_youtube_snapshots(self.db, channel_id, fetched, incremental, now)
        except Exception:
            logger.exception("YouTube snapshots not recorded for '%s'", channel_id)
        try:
            await refresh_youtube_analytics(self.db, yt, channel_id, channel, now)
        except Exception:
            logger.exception("YouTube Analytics not refreshed for '%s'", channel_id)

    async def _sync_instagram_videos(
        self, channel_id: str, channel: dict, instructions: str | None, incremental: bool = False
    ) -> dict[str, Any]:
        ig = await self._get_instagram_service(channel_id)
        if not ig:
            raise ChannelNotConnectedError("No Instagram token")
        last_read: dict[str, Any] = {}
        durations: dict[str, float] = {}
        previous_views: dict[str, float] = {}
        async for doc in self.db.videos.find(
            {"channel_id": channel_id, "instagram_media_id": {"$ne": None}},
            {"instagram_media_id": 1, "insights_synced_at": 1, "metadata.duration_seconds": 1, "metadata.views": 1},
        ):
            last_read[doc["instagram_media_id"]] = doc.get("insights_synced_at")
            stored_views = (doc.get("metadata") or {}).get("views")
            if isinstance(stored_views, int | float):
                previous_views[doc["instagram_media_id"]] = float(stored_views)
            length = (doc.get("metadata") or {}).get("duration_seconds")
            if isinstance(length, int | float):
                durations[doc["instagram_media_id"]] = float(length)
        db_ids = set(last_read)
        now = now_ist()

        def due(reel: dict[str, Any]) -> bool:
            # Whether this sync keeps a reading for the reel: every sync for one under a
            # week old, about daily after — so stored history grows with new reels, not
            # with the size of the back catalogue.
            published = isoparse(reel["timestamp"]) if reel.get("timestamp") else None
            return not incremental or needs_reel_insights(published, last_read.get(reel["id"]), now)

        channel_totals_now: dict[str, float] | None = None
        try:
            # One call per 100 posts returns every post with its insights, so every
            # reel's numbers are refreshed each sync for the price of one request.
            sweep = await asyncio.to_thread(ig.get_media_sweep, channel["instagram_user_id"])
            ig_reels = sweep.reels
            insights_map = dict(sweep.insights)
            unread = [r["id"] for r in ig_reels if r["id"] not in insights_map]
            if unread:
                insights_map.update(await asyncio.to_thread(ig.get_reel_insights, unread))
            totals = channel_totals(sweep.posts, sweep.insights)
            # Skip rate and watch time ride along with the counts, and are dropped with them when the sum is short.
            channel_totals_now = (
                {**totals, **channel_quality_sums(sweep.reels, sweep.insights, durations)} if totals else None
            )
        except requests.HTTPError as exc:
            # The per-reel path still works if Instagram ever refuses the combined
            # request (an unexpected media type, say); it reads only the due reels.
            logger.warning("Combined media sweep refused for '%s' (%s) — reading reels one by one", channel_id, exc)
            ig_reels = await asyncio.to_thread(ig.get_reels, channel["instagram_user_id"])
            insights_map = await asyncio.to_thread(ig.get_reel_insights, [r["id"] for r in ig_reels if due(r)])
        # Instagram sometimes answers views=0 for a reel that has hundreds of thousands. Keep what we
        # had for those reels and skip the channel total, which would dip and then spike on recovery.
        glitched = regressed_reels(insights_map, previous_views)
        if glitched:
            logger.warning(
                "Instagram read lower views than stored for %d reel(s) of '%s' — keeping the old numbers: %s",
                len(glitched),
                channel_id,
                sorted(glitched),
            )
            channel_totals_now = None
        media_ids = [r["id"] for r in ig_reels]
        missing = await self._archive_missing_instagram_videos(channel_id, set(media_ids))
        await record_channel_totals(self.db, channel_id, "instagram", channel_totals_now, now)
        stored = {r["id"] for r in ig_reels if r["id"] in insights_map and due(r)}

        new_vids = []
        counts_by_media: dict[str, dict[str, float | int | bool]] = {}
        for r in ig_reels:
            mid = r["id"]
            if mid in glitched:
                continue
            ins = insights_map.get(mid, {})

            # Likes and comments come on the media object; everything else from insights.
            metadata = reel_metadata(r.get("like_count"), r.get("comments_count"), ins)
            # Whether the reel is on the profile grid comes free with the listing for every reel.
            shared = r.get("is_shared_to_feed")
            shared = shared if isinstance(shared, bool) else None
            if "views" in metadata and mid in stored:
                counts_by_media[mid] = snapshot_values(metadata, shared)

            if mid not in db_ids:
                new_vids.append(
                    {
                        "instagram_media_id": mid,
                        "title": r.get("caption", "Untitled Reel"),
                        "description": r.get("caption", ""),
                        "published_at": (isoparse(r.get("timestamp")) if r.get("timestamp") else None),
                        "thumbnail_url": self._instagram_reel_thumbnail_url(r),
                        "instagram_permalink": r.get("permalink"),
                        "metadata": metadata,
                    }
                )
            else:
                existing = await self.db.videos.find_one(
                    {"channel_id": channel_id, "instagram_media_id": mid},
                    {
                        "thumbnail_url": 1,
                        "trial_graduation": 1,
                        "shared_to_feed": 1,
                        "graduated_at": 1,
                        "graduation_time_unknown": 1,
                    },
                )
                thumb = self._instagram_reel_thumbnail_url(r)
                set_doc: dict[str, Any] = {
                    **{f"metadata.{key}": value for key, value in metadata.items()},
                    "status": "published",
                    "updated_at": now_ist(),
                }
                if mid in stored:
                    # When the reel's last reading was kept; drives how often it's kept (see due()).
                    set_doc["insights_synced_at"] = now
                set_doc.update(await self._graduation_update(channel_id, mid, existing or {}, shared, now))
                if thumb and not self._has_thumbnail_url(existing):
                    set_doc["thumbnail_url"] = thumb
                if r.get("permalink"):
                    set_doc["instagram_permalink"] = r["permalink"]
                await self.db.videos.update_one(
                    # No archived guard (see the YouTube path): a reel present in
                    # this fetch is live, so a previously-archived one returns to
                    # published — archive state follows platform presence.
                    {"channel_id": channel_id, "instagram_media_id": mid},
                    {"$set": set_doc},
                )

        # db_ids was read before the sweep. Our publish worker may have stored one of these media ids since
        # (2026-11-21: reel 924 was imported a second time this way), so ask again before spending AI on them.
        if new_vids:
            stored_now = await self._stored_instagram_media_ids(channel_id, [v["instagram_media_id"] for v in new_vids])
            new_vids = [v for v in new_vids if v["instagram_media_id"] not in stored_now]
        if not new_vids:
            await self._refresh_instagram_account_insights(ig, channel_id, channel, counts_by_media)
            return {"ok": True, "synced": 0, "missing": missing}
        # Categories only: the AI no longer guesses content params, and never writes the owner's properties.
        schema: list[dict[str, Any]] = []
        cats = [
            {"name": c["name"], "description": c.get("description", "")}
            async for c in self.db.categories.find({"channel_id": channel_id})
        ]
        inserted = 0
        for i in range(0, len(new_vids), 10):
            batch = new_vids[i : i + 10]
            results = await self._extract_params_and_categorize_batch(schema, cats, batch, instructions, "instagram")
            res_map = {r["instagram_media_id"]: r for r in results if "instagram_media_id" in r}
            for v in batch:
                ana = res_map.get(v["instagram_media_id"], {})
                cat = ana.get("category", "Uncategorized")
                if cat not in [c["name"] for c in cats]:
                    await self.db.categories.insert_one(
                        {
                            "id": str(uuid.uuid4()),
                            "channel_id": channel_id,
                            "name": cat,
                            "status": "active",
                            "created_at": now_ist(),
                        }
                    )
                    cats.append({"name": cat})
                # Categorizing takes seconds; the publish worker can store this reel meanwhile. Its record wins.
                if await self._stored_instagram_media_ids(channel_id, [v["instagram_media_id"]]):
                    logger.info(
                        "Instagram reel %s was stored by another path during the sync — not importing it again",
                        v["instagram_media_id"],
                    )
                    continue
                try:
                    await self.db.videos.insert_one(
                        {
                            "channel_id": channel_id,
                            "video_id": str(uuid.uuid4()),
                            "instagram_media_id": v["instagram_media_id"],
                            "title": v["title"],
                            "description": v["description"],
                            "category": cat,
                            "status": "published",
                            "published_at": v["published_at"],
                            "thumbnail_url": v.get("thumbnail_url"),
                            "instagram_permalink": v.get("instagram_permalink"),
                            "metadata": v.get("metadata", {}),
                            "insights_synced_at": now if v["instagram_media_id"] in stored else None,
                            "verification_status": "unverified",
                            "created_at": now_ist(),
                        }
                    )
                except DuplicateKeyError:
                    # The unique index caught a record stored a moment ago by another path: it wins.
                    logger.info(
                        "Instagram reel %s already has a record — not importing it again", v["instagram_media_id"]
                    )
                    continue
                inserted += 1
        await self._refresh_instagram_account_insights(ig, channel_id, channel, counts_by_media)
        return {"ok": True, "synced": inserted, "missing": missing}

    async def _stored_instagram_media_ids(self, channel_id: str, media_ids: list[str]) -> set[str]:
        """Which of these Instagram media ids already have a video record on the channel, read now."""
        if not media_ids:
            return set()
        found: set[str] = set()
        async for doc in self.db.videos.find(
            {"channel_id": channel_id, "instagram_media_id": {"$in": media_ids}}, {"instagram_media_id": 1}
        ):
            found.add(doc["instagram_media_id"])
        return found

    async def _graduation_update(
        self, channel_id: str, media_id: str, video: dict[str, Any], shared: bool | None, now: datetime
    ) -> dict[str, Any]:
        """Grid state and, for a known trial reel, when it was first seen on the grid."""
        previous_at = None
        if shared and video.get("trial_graduation") and video.get("shared_to_feed") is False:
            # Only the rare moment a trial joins the grid needs the reading before it.
            last = await self.db.instagram_reel_snapshots.find_one(
                {"channel_id": channel_id, "media_id": media_id, **MEASURED_ONLY}, sort=[("at", -1)]
            )
            previous_at = last["at"] if last else None
        return graduation_fields(video, shared, now, previous_at)

    async def _refresh_instagram_account_insights(
        self,
        ig: InstagramService,
        channel_id: str,
        channel: dict[str, Any],
        counts_by_media: dict[str, dict[str, float | int | bool]],
    ) -> None:
        """Account totals, per-reel follow estimates, demographics, stories and reel lengths, after the reels are saved.

        A failure here is logged, not raised: the reels' own numbers are already
        stored, and losing them to an account-insights hiccup would be worse than a
        follow estimate one sync out of date.
        """
        try:
            await refresh_follow_estimates(self.db, ig, channel_id, channel["instagram_user_id"], counts_by_media)
        except Exception:
            logger.exception("Follow estimates not refreshed for '%s'", channel_id)
        # Audience and stories are independent of the follow estimate and of each
        # other; one failing must not cost the others their refresh.
        try:
            await refresh_audience(
                self.db, ig, channel_id, channel["instagram_user_id"], manager=self.instagram_manager
            )
        except Exception:
            logger.exception("Audience demographics not refreshed for '%s'", channel_id)
        try:
            await refresh_stories(self.db, ig, channel_id, channel["instagram_user_id"])
        except Exception:
            logger.exception("Stories not refreshed for '%s'", channel_id)
        try:
            await refresh_reel_durations(self.db, ig, self.r2, channel_id)
        except Exception:
            logger.exception("Reel lengths not refreshed for '%s'", channel_id)

    async def _extract_params_and_categorize_batch(self, schema, cats, batch, instructions, platform):
        if not self.gemini:
            return []
        id_key = "youtube_video_id" if platform == "youtube" else "instagram_media_id"
        summaries = [{id_key: v[id_key], "title": v["title"], "description": v["description"][:500]} for v in batch]
        prompt = (
            f"Extract params:\nSchema: {json.dumps(schema)}\n"
            f"Categories: {json.dumps(cats)}\nVideos: {json.dumps(summaries)}\n{instructions}"
        )
        try:
            res = await self.gemini._generate(prompt, task="batch_param_categorization")
            return json.loads(res)
        except Exception:
            return []

    def _resolve_existing_youtube_ids(self, yt, video_ids: list[str]) -> set[str]:
        """Which of *video_ids* YouTube still resolves. Blocking; call in a thread."""
        alive: set[str] = set()
        for i in range(0, len(video_ids), 50):
            resp = yt._youtube.videos().list(part="id", id=",".join(video_ids[i : i + 50])).execute()
            alive.update(item["id"] for item in resp.get("items", []))
        return alive

    async def _archive_missing_youtube_videos(self, channel_id: str, yt, fetched_ids: set[str]) -> int:
        """Archive stored videos whose YouTube video no longer exists.

        Absence from the uploads playlist is only a hint, never a verdict: a live
        public video can simply not be in it. On officialgeoranking, OTFaRWx_e9c
        is public and absent right now. Acting on that alone would brand a
        perfectly good video as gone, so every candidate is confirmed with a
        direct lookup and only ids YouTube itself cannot resolve are archived.

        "Archived" means "no longer on the platform", so a video that has truly
        vanished belongs there. This is safe precisely because it is a soft
        delete: the record and its metadata survive, and if the video ever comes
        back on the platform the normal metadata refresh restores it to
        published — so a one-off bad response self-heals on the next good sync
        rather than causing permanent loss.
        """
        # An empty fetch is indistinguishable from a failed one, so reconciling on
        # it would archive the entire channel. Nothing is safe to conclude here.
        if not fetched_ids:
            return 0

        stored: set[str] = {
            doc["youtube_video_id"]
            async for doc in self.db.videos.find(
                # Already-archived videos are already off the platform on our
                # side; no need to reconsider them.
                {"channel_id": channel_id, "youtube_video_id": {"$ne": None}, "status": {"$ne": "archived"}},
                {"youtube_video_id": 1},
            )
        }

        candidates = sorted(stored - fetched_ids)
        alive = await asyncio.to_thread(self._resolve_existing_youtube_ids, yt, candidates) if candidates else set()
        gone = [vid for vid in candidates if vid not in alive]

        if gone:
            logger.warning(
                "Sync: archiving %d video(s) on %s that no longer exist on YouTube: %s",
                len(gone),
                channel_id,
                ", ".join(gone),
            )
            await self.db.videos.update_many(
                {"channel_id": channel_id, "youtube_video_id": {"$in": gone}, "status": {"$ne": "archived"}},
                {
                    "$set": {
                        "status": "archived",
                        "archived_at": now_ist(),
                        # It is gone from the platform, so the platform copy is
                        # effectively deleted (whether by us earlier or externally).
                        "platform_deleted": True,
                        "updated_at": now_ist(),
                    }
                },
            )
        return len(gone)

    async def _archive_missing_instagram_videos(self, channel_id: str, fetched_ids: set[str]) -> int:
        """Archive stored reels that Instagram no longer returns.

        Unlike YouTube, no per-reel confirmation is needed: ``/{ig-user-id}/media``
        is the account's own media list rather than a derived view like the
        uploads playlist, and ``get_reels`` paginates all of it. So a complete
        fetch is authoritative and absence really does mean gone. A partial fetch
        cannot masquerade as a complete one either — ``_get`` raises on a bad
        page, which aborts the sync before this runs.

        What a single fetch cannot rule out is the page seam: posting during
        pagination shifts the cursor and an item can fall between two pages,
        present on the account but absent from our list. Deduping the pages
        catches the duplicate half of that, not the omission half. So absence has
        to be seen twice — ``missing_since`` is stamped on the first sync that
        does not see a reel and only the second one archives it. A seam miss is
        transient and clears itself; a deleted reel stays gone.

        Archiving is a soft delete, so this self-heals: a reel that reappears is
        returned to published by the normal update path.
        """
        # An empty fetch is indistinguishable from an account whose reels were
        # all deleted, and archiving a whole channel on it is not a risk worth
        # taking for the one case where it would be right.
        if not fetched_ids:
            return 0

        now = now_ist()

        # Anything present again has stopped being missing — clear the strike so
        # a reel that flickers out and back never accumulates two.
        await self.db.videos.update_many(
            {"channel_id": channel_id, "instagram_media_id": {"$in": sorted(fetched_ids)}},
            {"$set": {"missing_since": None}},
        )

        stored = [
            doc
            async for doc in self.db.videos.find(
                {
                    "channel_id": channel_id,
                    "instagram_media_id": {"$ne": None},
                    "status": {"$ne": "archived"},
                },
                {"instagram_media_id": 1, "missing_since": 1},
            )
        ]

        first_miss: list[str] = []
        confirmed: list[str] = []
        for doc in stored:
            media_id = doc["instagram_media_id"]
            if media_id in fetched_ids:
                continue
            (confirmed if doc.get("missing_since") else first_miss).append(media_id)

        if first_miss:
            logger.info(
                "Sync: %d reel(s) on %s absent this pass; archiving them if they are absent next time too",
                len(first_miss),
                channel_id,
            )
            await self.db.videos.update_many(
                {"channel_id": channel_id, "instagram_media_id": {"$in": first_miss}},
                {"$set": {"missing_since": now, "updated_at": now}},
            )

        if confirmed:
            logger.warning(
                "Sync: archiving %d reel(s) on %s absent from Instagram twice running: %s",
                len(confirmed),
                channel_id,
                ", ".join(confirmed),
            )
            await self.db.videos.update_many(
                {"channel_id": channel_id, "instagram_media_id": {"$in": confirmed}, "status": {"$ne": "archived"}},
                {
                    "$set": {
                        "status": "archived",
                        "archived_at": now,
                        # Gone from the platform, whether deleted or hidden — the
                        # Graph API does not distinguish the two.
                        "platform_deleted": True,
                        "missing_since": None,
                        "updated_at": now,
                    }
                },
            )

        return len(confirmed)

    def _fetch_all_youtube_videos(self, yt, youtube_channel_id: str):
        uploads_playlist_id = "UU" + youtube_channel_id[2:]
        video_ids = []
        next_page = None
        while True:
            request = yt._youtube.playlistItems().list(
                part="contentDetails",
                playlistId=uploads_playlist_id,
                maxResults=50,
                pageToken=next_page,
            )
            response = request.execute()
            for item in response.get("items", []):
                video_ids.append(item["contentDetails"]["videoId"])
            next_page = response.get("nextPageToken")
            if not next_page:
                break

        # The uploads playlist is paginated live, so an item can be returned on
        # two consecutive pages when the playlist shifts between requests — most
        # often the one straddling a page boundary. Left in, that id lands in two
        # different 50-id detail batches, comes back as two identical videos, and
        # the caller inserts the same YouTube video twice under different
        # video_ids. Order is preserved so the newest-first sequence still holds.
        video_ids = list(dict.fromkeys(video_ids))

        videos = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i : i + 50]
            resp = (
                yt._youtube.videos().list(part="snippet,statistics,contentDetails,status", id=",".join(batch)).execute()
            )
            for item in resp.get("items", []):
                snippet, stats, content = (
                    item.get("snippet", {}),
                    item.get("statistics", {}),
                    item.get("contentDetails", {}),
                )
                st = item.get("status") or {}
                raw_priv = (st.get("privacyStatus") or "").lower()
                youtube_privacy = raw_priv if raw_priv in ("public", "unlisted", "private") else None
                views, likes, comments = (
                    int(stats.get("viewCount", 0)),
                    int(stats.get("likeCount", 0)),
                    int(stats.get("commentCount", 0)),
                )
                videos.append(
                    {
                        "youtube_video_id": item["id"],
                        "title": snippet.get("title", ""),
                        "description": snippet.get("description", ""),
                        "tags": snippet.get("tags", []),
                        "published_at": isoparse(snippet.get("publishedAt")) if snippet.get("publishedAt") else None,
                        "views": views,
                        "likes": likes,
                        "comments": comments,
                        "duration_seconds": self._parse_duration(content.get("duration")),
                        "thumbnail_url": self._youtube_thumbnail_from_snippet(snippet),
                        "youtube_privacy_status": youtube_privacy,
                        "scheduled_at": isoparse(str(st.get("publishAt"))) if st.get("publishAt") else None,
                        **self._compute_rates(views, likes, comments),
                    }
                )
        return videos

    @staticmethod
    def _youtube_thumbnail_from_snippet(snippet: dict[str, Any]) -> str | None:
        """Pick the best available URL from YouTube ``snippet.thumbnails``."""
        thumbs = snippet.get("thumbnails") or {}
        for key in ("maxres", "standard", "high", "medium", "default"):
            url = (thumbs.get(key) or {}).get("url")
            if url:
                return str(url)
        return None

    @staticmethod
    def _has_thumbnail_url(doc: dict[str, Any] | None) -> bool:
        if not doc:
            return False
        u = doc.get("thumbnail_url")
        return isinstance(u, str) and bool(u.strip())

    @staticmethod
    def _instagram_reel_thumbnail_url(reel: dict[str, Any]) -> str | None:
        """Cover image from Graph API (``thumbnail_url`` preferred for video/reel)."""
        for key in ("thumbnail_url", "media_url"):
            val = reel.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    def _parse_duration(self, duration: str) -> int:

        match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
        if not match:
            return 0
        return int(match.group(1) or 0) * 3600 + int(match.group(2) or 0) * 60 + int(match.group(3) or 0)

    def _compute_rates(self, views: int, likes: int, comments: int) -> dict:
        if views > 0:
            return {
                "engagement_rate": round((likes + comments) / views * 100, 4),
                "like_rate": round(likes / views * 100, 4),
                "comment_rate": round(comments / views * 100, 4),
            }
        return {"engagement_rate": None, "like_rate": None, "comment_rate": None}
