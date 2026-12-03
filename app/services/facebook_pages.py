"""Posting to a channel's own Facebook Page: text, photos (one or several), reels and comments.

The Page is found through the Facebook Login token: ``/me/accounts`` lists the Pages it manages, and the
channel's Page is the one linked to the channel's Instagram account (or the one named by
``channel.facebook_page_id``). Facebook itself holds a scheduled post, so nothing here has to run later.

Every call sends the token in the Authorization header, never in the URL, so an error message or a log
line can't carry it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import requests

from app.services.instagram_tokens import ALT_FIELD, PRIMARY_FIELD, PROVIDER_FACEBOOK, provider_of

GRAPH = "https://graph.facebook.com/v25.0"
TIMEOUT_S = 120
# Facebook refuses a scheduled time too close to now or too far out.
MIN_LEAD = timedelta(minutes=10)
MAX_LEAD = timedelta(days=29)
MAX_PHOTOS = 10

# (method, url, headers, data) -> parsed JSON body
Http = Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]]


class FacebookError(Exception):
    """Facebook refused, or the request can't be made. The message is safe to show."""


@dataclass(frozen=True)
class Page:
    id: str
    name: str
    token: str

    def __repr__(self) -> str:  # the token must never reach a log through a repr
        return f"Page(id={self.id!r}, name={self.name!r})"


def _http(method: str, url: str, headers: dict[str, str], data: dict[str, Any] | None) -> dict[str, Any]:
    try:
        response = requests.request(method, url, headers=headers, data=data, timeout=TIMEOUT_S)
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise FacebookError(f"Could not reach Facebook ({type(exc).__name__})") from None
    return body if isinstance(body, dict) else {}


def _call(
    http: Http, method: str, url: str, token: str, data: dict[str, Any] | None = None, **headers: str
) -> dict[str, Any]:
    body = http(method, url, {"Authorization": f"OAuth {token}", **headers}, data)
    error = body.get("error")
    if error:
        message = str(error.get("error_user_msg") or error.get("message") or "Facebook refused the request")
        if error.get("code") in (10, 200, 283) or "permission" in message.lower():
            message += " (reconnect the Facebook login and approve the missing permission)"
        raise FacebookError(message.replace(token, "<token>"))
    return body


def _oauth_call(params: dict[str, Any]) -> dict[str, Any]:
    """A call to Facebook's own ``/oauth/access_token`` — query params, no bearer token yet."""
    try:
        response = requests.get(f"{GRAPH}/oauth/access_token", params=params, timeout=TIMEOUT_S)
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise FacebookError(f"Could not reach Facebook ({type(exc).__name__})") from None
    if not isinstance(body, dict):
        raise FacebookError("Facebook returned an unreadable response")
    error = body.get("error")
    if error:
        raise FacebookError(str(error.get("message") or "Facebook refused the request"))
    return body


def exchange_code(app_id: str, app_secret: str, code: str, redirect_uri: str) -> dict[str, Any]:
    """A login dialog's authorization code -> a short-lived user access token."""
    return _oauth_call({"client_id": app_id, "client_secret": app_secret, "redirect_uri": redirect_uri, "code": code})


def exchange_long_lived(app_id: str, app_secret: str, short_token: str) -> dict[str, Any]:
    """A short-lived user token -> a ~60-day long-lived one: ``{access_token, expires_in}``."""
    return _oauth_call(
        {
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": short_token,
        }
    )


def facebook_tokens(channels: Sequence[Mapping[str, Any]]) -> list[str]:
    """The distinct Facebook Login tokens stored on these channels."""
    found: list[str] = []
    for channel in channels:
        for field in (PRIMARY_FIELD, ALT_FIELD):
            slot = channel.get(field) or {}
            token = slot.get("access_token")
            if token and provider_of(slot) == PROVIDER_FACEBOOK and token not in found:
                found.append(token)
    return found


def find_page(channel: Mapping[str, Any], tokens: Sequence[str], http: Http = _http) -> Page:
    """The Facebook Page that belongs to *channel*, with the Page's own token."""
    wanted_id = str(channel.get("facebook_page_id") or "")
    username = str(channel.get("instagram_username") or "").lower().lstrip("@")
    problem = "No Facebook login is connected."
    seen: list[str] = []
    for token in tokens:
        url: str | None = (
            f"{GRAPH}/me/accounts?fields=id,name,access_token,instagram_business_account%7Busername%7D&limit=100"
        )
        try:
            while url:
                body = _call(http, "GET", url, token)
                for page in body.get("data") or []:
                    seen.append(str(page.get("name")))
                    linked = str((page.get("instagram_business_account") or {}).get("username") or "").lower()
                    match = str(page.get("id")) == wanted_id if wanted_id else bool(username) and linked == username
                    if match and page.get("access_token"):
                        return Page(str(page["id"]), str(page.get("name") or ""), str(page["access_token"]))
                url = (body.get("paging") or {}).get("next")
        except FacebookError as exc:
            problem = str(exc)
    if seen:
        problem = (
            "No Facebook Page is linked to this channel. Link the Page to its Instagram account, or set the "
            f"channel's facebook_page_id. Pages this login manages: {', '.join(sorted(set(seen)))}."
        )
    raise FacebookError(problem)


def schedule_fields(scheduled_at: datetime | None, now: datetime) -> dict[str, Any]:
    """The fields that make Facebook hold a post until *scheduled_at* (empty = publish now)."""
    if scheduled_at is None:
        return {}
    if scheduled_at.tzinfo is None:
        raise FacebookError("scheduled_at needs a time zone, e.g. 2026-12-05T19:00:00+05:30")
    lead = scheduled_at - now
    if lead < MIN_LEAD or lead > MAX_LEAD:
        raise FacebookError("scheduled_at must be between 10 minutes and 29 days from now")
    return {"published": "false", "scheduled_publish_time": int(scheduled_at.timestamp())}


def publish_text(page: Page, message: str, schedule: Mapping[str, Any], http: Http = _http) -> str:
    body = _call(http, "POST", f"{GRAPH}/{page.id}/feed", page.token, {"message": message, **schedule})
    return str(body["id"])


def publish_photos(
    page: Page, urls: Sequence[str], message: str, schedule: Mapping[str, Any], http: Http = _http
) -> str:
    """One photo posts directly; several are uploaded unseen and then attached to one post."""
    photos = f"{GRAPH}/{page.id}/photos"
    if len(urls) == 1:
        body = _call(http, "POST", photos, page.token, {"url": urls[0], "caption": message, **schedule})
        return str(body.get("post_id") or body["id"])
    held = {"published": "false", **({"temporary": "true"} if schedule else {})}
    ids = [str(_call(http, "POST", photos, page.token, {"url": url, **held})["id"]) for url in urls]
    data: dict[str, Any] = {"message": message, **schedule}
    if schedule:
        data["unpublished_content_type"] = "SCHEDULED"
    for i, photo_id in enumerate(ids):
        data[f"attached_media[{i}]"] = json.dumps({"media_fbid": photo_id})
    return str(_call(http, "POST", f"{GRAPH}/{page.id}/feed", page.token, data)["id"])


def publish_reel(page: Page, video_url: str, message: str, schedule: Mapping[str, Any], http: Http = _http) -> str:
    """Reels upload in three steps: open a slot, hand Facebook the file's URL, publish it."""
    reels = f"{GRAPH}/{page.id}/video_reels"
    slot = _call(http, "POST", reels, page.token, {"upload_phase": "start"})
    video_id = str(slot["video_id"])
    _call(http, "POST", str(slot["upload_url"]), page.token, None, file_url=video_url)
    data: dict[str, Any] = {"upload_phase": "finish", "video_id": video_id, "description": message}
    if schedule:
        data.update(video_state="SCHEDULED", scheduled_publish_time=schedule["scheduled_publish_time"])
    else:
        data["video_state"] = "PUBLISHED"
    _call(http, "POST", reels, page.token, data)
    return video_id


def comment(page: Page, post_id: str, message: str, http: Http = _http) -> str:
    """A comment as the Page. Needs ``pages_manage_engagement`` on the login."""
    return str(_call(http, "POST", f"{GRAPH}/{post_id}/comments", page.token, {"message": message})["id"])
