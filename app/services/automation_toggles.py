"""Per-channel on/off switches for everything the server does in the background.

Each switch lives at ``channel.automation_config.<key>.enabled`` (the shape ``auto_sync``,
``auto_scheduler`` and ``velocity_booster`` already used). A channel that has never been touched has no
such field, so every switch has a default that is what the server did before the switch existed:
the AI jobs that were already running stay on, the ones that were opt-in stay off. The two analysis
jobs are the exception: they cost real money for write-ups nobody was reading, so they are off unless a
channel turns them on.

Pure (no I/O) except ``channel_enabled``, so the rules can be tested without a database.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase


@dataclass(frozen=True)
class Toggle:
    key: str
    label: str
    description: str
    default: bool
    # Costs AI money on every run, so the UI can flag it.
    uses_ai: bool = False


TOGGLES: tuple[Toggle, ...] = (
    Toggle(
        "auto_sync",
        "Auto-sync",
        "Pulls the channel's videos and numbers from the platform on a schedule (interval is set beside it).",
        False,
    ),
    Toggle(
        "auto_scheduler",
        "Auto-scheduler",
        "Picks and schedules the next video for the channel's daily slots.",
        False,
    ),
    Toggle(
        "velocity_booster",
        "Velocity booster",
        "Brings the next upload forward when the last video's views are low.",
        False,
    ),
    Toggle(
        "comment_replies",
        "Comment replies",
        "Every few hours: reads each new comment's sentiment and replies by the channel's rules.",
        True,
        uses_ai=True,
    ),
    Toggle(
        "comment_analysis",
        "Comment analysis",
        "Once a day: summarises what viewers are saying across the channel's videos.",
        True,
        uses_ai=True,
    ),
    Toggle(
        "comment_collectors",
        "Comment collectors",
        "Reads comments for the owner's questions (e.g. 'which city do they want next?'), once a day.",
        True,
        uses_ai=True,
    ),
    Toggle(
        "growth_tracking",
        "Growth tracking",
        "Once a day: records the channel's followers and view totals.",
        True,
    ),
    Toggle(
        "single_video_analysis",
        "Per-video analysis",
        "An AI write-up for each video (rating, what worked, what didn't). Off unless turned on.",
        False,
        uses_ai=True,
    ),
    Toggle(
        "channel_analysis",
        "Channel analysis",
        "An AI summary across all videos (best times, categories, combinations). Off unless turned on.",
        False,
        uses_ai=True,
    ),
)

BY_KEY: dict[str, Toggle] = {t.key: t for t in TOGGLES}


def _field(key: str) -> str:
    return f"automation_config.{key}.enabled"


def enabled(channel: Mapping[str, Any] | None, key: str) -> bool:
    """Is *key* on for this channel document. A channel with no setting follows the default."""
    toggle = BY_KEY[key]
    block = ((channel or {}).get("automation_config") or {}).get(key)
    value = block.get("enabled") if isinstance(block, Mapping) else None
    return toggle.default if value is None else bool(value)


def on_filter(key: str) -> dict[str, Any]:
    """Mongo filter for the channels with *key* on, defaults included."""
    if BY_KEY[key].default:
        return {_field(key): {"$ne": False}}
    return {_field(key): True}


async def channel_enabled(db: AsyncIOMotorDatabase, channel_id: str, key: str) -> bool:
    channel = await db.channels.find_one({"channel_id": channel_id}, {"automation_config": 1})
    return enabled(channel, key)


def describe(channel: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Every switch with this channel's current value, for the settings screen."""
    return [
        {
            "key": t.key,
            "label": t.label,
            "description": t.description,
            "default": t.default,
            "uses_ai": t.uses_ai,
            "enabled": enabled(channel, t.key),
        }
        for t in TOGGLES
    ]


def update_fields(changes: Mapping[str, bool]) -> dict[str, bool]:
    """The ``$set`` for a set of switches. Raises KeyError for a name that isn't one."""
    for key in changes:
        if key not in BY_KEY:
            raise KeyError(key)
    return {_field(key): bool(value) for key, value in changes.items()}
