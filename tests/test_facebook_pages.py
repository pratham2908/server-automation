"""Facebook Page posting: finding the channel's Page and the calls each kind of post makes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from app.routers import facebook as router
from app.services import facebook_pages as fb
from app.timezone import IST
from tests.mongo_fakes import DB

PAGE = fb.Page("p1", "City Solved", "page-token")
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=IST)


class Graph:
    """Records calls and answers like Graph."""

    def __init__(self, refuse: str | None = None):
        self.calls: list[tuple] = []
        self.refuse = refuse

    def __call__(self, method, url, headers, data):
        self.calls.append((method, url, headers, data))
        if self.refuse and self.refuse in url:
            return {"error": {"code": 200, "message": "Requires pages_manage_engagement permission"}}
        if "/me/accounts" in url:
            return {
                "data": [
                    {
                        "id": "p0",
                        "name": "Other",
                        "access_token": "t0",
                        "instagram_business_account": {"username": "x"},
                    },
                    {
                        "id": "p1",
                        "name": "City Solved",
                        "access_token": "page-token",
                        "instagram_business_account": {"username": "city_solved"},
                    },
                ]
            }
        if url.endswith("/video_reels") and data.get("upload_phase") == "start":
            return {"video_id": "v9", "upload_url": "https://rupload.facebook.com/v9"}
        return {"id": f"id{len(self.calls)}"}


def test_page_is_the_one_linked_to_the_channels_instagram_account():
    page = fb.find_page({"instagram_username": "@City_Solved"}, ["login"], Graph())
    assert (page.id, page.token) == ("p1", "page-token")
    assert "page-token" not in repr(page)
    assert fb.find_page({"facebook_page_id": "p0"}, ["login"], Graph()).id == "p0"


def test_a_channel_with_no_page_gets_a_message_naming_the_pages():
    with pytest.raises(fb.FacebookError, match="City Solved, Other"):
        fb.find_page({"instagram_username": "zarakapoor._"}, ["login"], Graph())
    with pytest.raises(fb.FacebookError, match="No Facebook login"):
        fb.find_page({"instagram_username": "a"}, [], Graph())


def test_token_travels_in_the_header_only():
    graph = Graph()
    fb.publish_text(PAGE, "hi", {}, graph)
    method, url, headers, data = graph.calls[0]
    assert headers["Authorization"] == "OAuth page-token"
    assert "page-token" not in url and "page-token" not in str(data)


def test_several_photos_become_one_post():
    graph = Graph()
    fb.publish_photos(PAGE, ["https://a/1.jpg", "https://a/2.jpg"], "caption", {}, graph)
    assert [c[1].rsplit("/", 1)[1] for c in graph.calls] == ["photos", "photos", "feed"]
    assert graph.calls[0][3]["published"] == "false"
    assert graph.calls[2][3]["attached_media[1]"] == '{"media_fbid": "id2"}'


def test_scheduled_photos_and_reels_are_booked_not_published():
    schedule = fb.schedule_fields(NOW + timedelta(hours=2), NOW)
    graph = Graph()
    fb.publish_photos(PAGE, ["https://a/1.jpg", "https://a/2.jpg"], "c", schedule, graph)
    assert graph.calls[0][3]["temporary"] == "true"
    assert graph.calls[2][3]["unpublished_content_type"] == "SCHEDULED"
    graph = Graph()
    assert fb.publish_reel(PAGE, "https://a/v.mp4", "c", schedule, graph) == "v9"
    assert graph.calls[1][2]["file_url"] == "https://a/v.mp4"
    assert graph.calls[2][3]["video_state"] == "SCHEDULED"


@pytest.mark.parametrize("when", [NOW + timedelta(minutes=5), NOW + timedelta(days=40), datetime(2026, 12, 5)])
def test_bad_schedule_times_are_refused(when):
    with pytest.raises(fb.FacebookError):
        fb.schedule_fields(when, NOW)


def test_missing_permission_says_what_to_do():
    with pytest.raises(fb.FacebookError, match="reconnect"):
        fb.comment(PAGE, "p1_1", "hello", Graph(refuse="/comments"))


def test_post_shapes_are_checked():
    with pytest.raises(ValueError):
        router.FacebookPostIn(kind="reel", media_urls=[])
    with pytest.raises(ValueError):
        router.FacebookPostIn(kind="photos", media_urls=["http://insecure/1.jpg"])


class _Profile:
    id = "me"


def test_posting_records_it_and_a_refused_comment_does_not_fail_the_post(monkeypatch):
    graph = Graph(refuse="/comments")
    real = {name: getattr(fb, name) for name in ("find_page", "publish_text", "comment")}
    monkeypatch.setattr(fb, "find_page", lambda c, t: real["find_page"](c, t, graph))
    monkeypatch.setattr(fb, "publish_text", lambda *a: real["publish_text"](*a, graph))
    monkeypatch.setattr(fb, "comment", lambda *a: real["comment"](*a, graph))
    db = DB(
        channels=[
            {"channel_id": "c", "profile_id": "me", "instagram_username": "city_solved"},
            {
                "channel_id": "d",
                "profile_id": "me",
                "instagram_tokens": {"access_token": "login", "provider": "facebook"},
            },
        ]
    )
    body = router.FacebookPostIn(kind="text", message="hi", first_comment="first")
    out = asyncio.run(router.create_post("c", body, db, _Profile()))
    assert out["status"] == "published" and "permission" in out["first_comment_error"]
    assert len(db.facebook_posts.docs) == 1
    with pytest.raises(HTTPException) as other:
        asyncio.run(router.create_post("zzz", body, db, _Profile()))
    assert other.value.status_code == 404
