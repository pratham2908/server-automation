"""Per-channel automation switches: defaults, the filter crons use, and the two jobs that gate on them."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from app.services import analysis_engine
from app.services import automation_toggles as t
from app.services.comment_collector_worker import collect_due
from app.timezone import IST
from tests.mongo_fakes import DB


def _channel(**blocks):
    return {"channel_id": "c", "automation_config": blocks}


def test_untouched_channel_follows_the_defaults():
    # What ran before the switches existed keeps running; the two analyses (and the opt-ins) stay off.
    assert t.enabled({"channel_id": "c"}, "comment_replies") is True
    assert t.enabled({"channel_id": "c"}, "growth_tracking") is True
    assert t.enabled({"channel_id": "c"}, "channel_analysis") is False
    assert t.enabled({"channel_id": "c"}, "single_video_analysis") is False
    assert t.enabled({"channel_id": "c"}, "auto_sync") is False
    assert t.enabled(None, "comment_analysis") is True


def test_an_explicit_setting_beats_the_default():
    assert t.enabled(_channel(comment_replies={"enabled": False}), "comment_replies") is False
    assert t.enabled(_channel(channel_analysis={"enabled": True}), "channel_analysis") is True
    # A block with other settings but no `enabled` follows the default.
    assert t.enabled(_channel(auto_sync={"interval_hours": 6}), "auto_sync") is False


def test_filter_matches_the_same_channels_as_enabled():
    channels = [
        {"channel_id": "untouched"},
        {"channel_id": "off", "automation_config": {"comment_replies": {"enabled": False}}},
        {"channel_id": "on", "automation_config": {"comment_replies": {"enabled": True}}},
    ]
    db = DB(channels=channels)
    found = asyncio.run(db.channels.find(t.on_filter("comment_replies")).to_list(length=None))
    assert sorted(c["channel_id"] for c in found) == ["on", "untouched"]
    db = DB(
        channels=[
            {"channel_id": "x", "automation_config": {"channel_analysis": {"enabled": True}}},
            {"channel_id": "y"},
        ]
    )
    found = asyncio.run(db.channels.find(t.on_filter("channel_analysis")).to_list(length=None))
    assert [c["channel_id"] for c in found] == ["x"]


def test_update_fields_sets_one_switch_without_touching_others():
    assert t.update_fields({"comment_replies": False}) == {"automation_config.comment_replies.enabled": False}
    with pytest.raises(KeyError):
        t.update_fields({"not_a_switch": True})


def test_describe_lists_every_switch_with_its_value():
    rows = {r["key"]: r for r in t.describe(_channel(channel_analysis={"enabled": True}))}
    assert set(rows) == set(t.BY_KEY)
    assert rows["channel_analysis"]["enabled"] is True and rows["channel_analysis"]["default"] is False
    assert rows["comment_replies"]["enabled"] is True


def _at(hour: int, minute: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


def test_collectors_read_once_a_day_after_midnight():
    channel = {"channel_id": "c"}
    assert collect_due(channel, _at(0, 5)) is False  # before 00:10
    assert collect_due(channel, _at(0, 11)) is True  # never run
    done = {"channel_id": "c", "last_tasks": {"comment_collect": _at(0, 30)}}
    assert collect_due(done, _at(15)) is False  # already ran today
    yesterday = {"channel_id": "c", "last_tasks": {"comment_collect": _at(0, 30, day=1)}}
    assert collect_due(yesterday, _at(0, 11)) is True


def test_collectors_read_a_stored_utc_time_correctly():
    # Mongo hands datetimes back naive, in UTC: 00:30 IST on the 2nd is 19:00 UTC on the 1st.
    last = (_at(0, 30) - timedelta(hours=5, minutes=30)).replace(tzinfo=None)
    assert collect_due({"channel_id": "c", "last_tasks": {"comment_collect": last}}, _at(15)) is False


def test_collectors_switch_and_continuous_mode():
    off = _channel(comment_collectors={"enabled": False})
    assert collect_due(off, _at(3)) is False
    live = {**_channel(comment_collectors={"mode": "continuous"}), "last_tasks": {"comment_collect": _at(1)}}
    assert collect_due(live, _at(15)) is True


class _Gemini:
    def __init__(self):
        self.calls = []

    async def analyze_single_video(self, *a, **k):
        self.calls.append("video")
        return {"performance_rating": 50}

    async def analyze_videos(self, *a, **k):
        self.calls.append("channel")
        return {}


def test_analysis_makes_no_ai_call_unless_a_channel_turns_it_on():
    db = DB(
        channels=[{"channel_id": "c", "platform": "instagram"}],
        videos=[{"channel_id": "c", "video_id": "v1", "status": "published", "title": "T"}],
        analysis=[{"channel_id": "c", "version": 3, "best_posting_times": ["19:00"]}],
    )
    gemini = _Gemini()
    out = asyncio.run(analysis_engine.run_analysis("c", db, None, gemini, platform="instagram"))
    assert gemini.calls == []
    assert out["version"] == 3 and out["best_posting_times"] == ["19:00"]


class _Profile:
    id = "p"


def test_endpoints_read_and_change_one_switch_only():
    from fastapi import HTTPException

    from app.routers import channels

    db = DB(channels=[{"channel_id": "c", "profile_id": "p", "automation_config": {"auto_sync": {"enabled": True}}}])
    got = asyncio.run(channels.get_automations("c", db, _Profile()))
    assert {a["key"]: a["enabled"] for a in got["automations"]}["auto_sync"] is True

    body = channels.AutomationToggles(comment_replies=False)
    out = asyncio.run(channels.set_automations("c", body, db, _Profile()))
    state = {a["key"]: a["enabled"] for a in out["automations"]}
    assert state["comment_replies"] is False and state["auto_sync"] is True  # the other switch is untouched

    with pytest.raises(HTTPException) as bad:
        asyncio.run(channels.set_automations("c", channels.AutomationToggles(nope=True), db, _Profile()))
    assert bad.value.status_code == 400
    with pytest.raises(HTTPException) as missing:
        asyncio.run(channels.get_automations("zzz", db, _Profile()))
    assert missing.value.status_code == 404
