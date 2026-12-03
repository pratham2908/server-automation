"""Posting to a channel's own Facebook Page."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field, model_validator

from app.database import get_db
from app.dependencies import get_current_profile, verify_api_key
from app.logger import get_logger
from app.models.profile import ProfileInDB
from app.services import facebook_pages as fb
from app.timezone import now_ist

logger = get_logger(__name__)

router = APIRouter(
    prefix="/api/v1/channels/{channel_id}/facebook",
    tags=["facebook"],
    dependencies=[Depends(verify_api_key)],
)


class FacebookPostIn(BaseModel):
    """``text``: message only. ``photos``: 1-10 image URLs. ``reel``: one video URL.

    URLs must be public https links Facebook can fetch. Leave ``scheduled_at`` out to publish now.
    """

    kind: Literal["text", "photos", "reel"]
    message: str = Field("", max_length=60000)
    media_urls: list[str] = Field(default_factory=list, max_length=fb.MAX_PHOTOS)
    scheduled_at: datetime | None = None
    first_comment: str | None = Field(None, max_length=8000)

    @model_validator(mode="after")
    def _shape(self) -> FacebookPostIn:
        count = len(self.media_urls)
        if self.kind == "text" and (count or not self.message.strip()):
            raise ValueError("a text post takes a message and no media")
        if self.kind == "photos" and not count:
            raise ValueError("a photo post needs 1 to 10 image URLs")
        if self.kind == "reel" and count != 1:
            raise ValueError("a reel needs exactly one video URL")
        if any(not url.startswith("https://") for url in self.media_urls):
            raise ValueError("media URLs must be https")
        if self.first_comment and self.scheduled_at:
            raise ValueError("a scheduled post can't be commented on until it is live; add the comment afterwards")
        return self


class FacebookCommentIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)


async def _page(db: AsyncIOMotorDatabase, channel_id: str, profile: ProfileInDB) -> fb.Page:
    channel = await db.channels.find_one({"channel_id": channel_id, "profile_id": profile.id})
    if channel is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Channel '{channel_id}' not found")
    # One Facebook login manages several Pages, so any of this owner's channels may be the one holding it.
    mine = await db.channels.find({"profile_id": profile.id}).to_list(length=None)
    tokens = fb.facebook_tokens([channel, *mine])
    try:
        return await asyncio.to_thread(fb.find_page, channel, tokens)
    except fb.FacebookError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None


@router.get("/page")
async def get_page(
    channel_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_profile: ProfileInDB = Depends(get_current_profile),
):
    """The Page this channel posts to."""
    page = await _page(db, channel_id, current_profile)
    return {"page_id": page.id, "name": page.name}


@router.post("/posts", status_code=status.HTTP_201_CREATED)
async def create_post(
    channel_id: str,
    body: FacebookPostIn,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_profile: ProfileInDB = Depends(get_current_profile),
):
    """Publish or schedule a post on the channel's Page."""
    page = await _page(db, channel_id, current_profile)
    try:
        schedule = fb.schedule_fields(body.scheduled_at, now_ist())
        if body.kind == "text":
            post_id = await asyncio.to_thread(fb.publish_text, page, body.message, schedule)
        elif body.kind == "photos":
            post_id = await asyncio.to_thread(fb.publish_photos, page, body.media_urls, body.message, schedule)
        else:
            post_id = await asyncio.to_thread(fb.publish_reel, page, body.media_urls[0], body.message, schedule)
    except fb.FacebookError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    record: dict[str, Any] = {
        "channel_id": channel_id,
        "page_id": page.id,
        "post_id": post_id,
        "kind": body.kind,
        "message": body.message,
        "status": "scheduled" if schedule else "published",
        "scheduled_at": body.scheduled_at,
        "created_at": now_ist(),
    }
    # The post is already live or booked, so a refused comment is reported, not raised: a retry would
    # post it a second time.
    if body.first_comment:
        try:
            record["first_comment_id"] = await asyncio.to_thread(fb.comment, page, post_id, body.first_comment)
        except fb.FacebookError as exc:
            record["first_comment_error"] = str(exc)
    await db.facebook_posts.insert_one(dict(record))
    return record


@router.get("/posts")
async def list_posts(
    channel_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_profile: ProfileInDB = Depends(get_current_profile),
):
    """What this server has posted or scheduled on the channel's Page, newest first."""
    if await db.channels.find_one({"channel_id": channel_id, "profile_id": current_profile.id}) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Channel '{channel_id}' not found")
    rows = await db.facebook_posts.find({"channel_id": channel_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return {"posts": rows}


@router.post("/posts/{post_id}/comments", status_code=status.HTTP_201_CREATED)
async def create_comment(
    channel_id: str,
    post_id: str,
    body: FacebookCommentIn,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_profile: ProfileInDB = Depends(get_current_profile),
):
    """Comment on one of the Page's posts, as the Page."""
    page = await _page(db, channel_id, current_profile)
    try:
        comment_id = await asyncio.to_thread(fb.comment, page, post_id, body.message)
    except fb.FacebookError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    return {"comment_id": comment_id}
