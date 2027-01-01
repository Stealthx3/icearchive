"""Discord-neutral records that capture works with.

The capture engine, the store and the tests use these, never discord.py's types, so the bot adapter
is the only module that knows Discord's library. All IDs are Discord snowflakes.

Their ``repr`` shows IDs only, never names or content, so a record in a log or a traceback reveals
no member's words.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Author:
    id: int
    is_bot: bool = False
    username: str = field(default="", repr=False)
    display_name: str = field(default="", repr=False)
    avatar: str | None = field(default=None, repr=False)  # Discord's avatar hash, not an image
    webhook: bool = False  # posted through a webhook (it can repost anyone's words)

    def profile(self) -> dict[str, Any]:
        return {"username": self.username, "display_name": self.display_name, "avatar": self.avatar}


@dataclass(frozen=True)
class Attachment:
    id: int
    filename: str = field(repr=False)
    url: str = field(default="", repr=False)  # where the source fetches it from; never stored
    description: str | None = field(default=None, repr=False)
    content_type: str | None = None
    size: int | None = None
    width: int | None = None
    height: int | None = None


# Kinds that Discord writes itself. Nothing a member wrote is kept of them: a blank one is missing
# nothing.
BLANK_BY_NATURE = frozenset(
    {
        "auto_moderation_action",
        "channel_name_change",
        "channel_pinned_message",
        "guild_boost",
        "guild_boost_tier_1",
        "guild_boost_tier_2",
        "guild_boost_tier_3",
        "thread_created",
        "thread_starter_message",
        "user_join",
    }
)
# Kinds that a person writes. Only for these is there a placeholder once their author has left.
SAID = frozenset({"default", "reply"})
# What a message can hold that the archive doesn't keep. A book names it in its place.
FORWARD, POLL, STICKER, BUTTONS = "forwarded message", "poll", "sticker", "buttons"
# Discord leaves these out without the message content intent; where one is, the intent was there.
_PROVES_INTENT = frozenset({POLL, BUTTONS})


def is_blank(payload: Mapping[str, Any], has_files: bool, kind: str = "default") -> bool:
    """Neither text, embeds nor files, where there could be some. Discord sends messages like this
    when the bot lacks the message content intent, so nothing may be concluded from it. The one
    place that decides, for capture and for the store."""
    return not (
        payload.get("content")
        or payload.get("embeds")
        or has_files
        or kind in BLANK_BY_NATURE
        or _PROVES_INTENT.intersection(payload.get("left_out", ()))
    )


@dataclass(frozen=True)
class Message:
    id: int
    channel_id: int
    author: Author
    created_at: datetime
    content: str = field(default="", repr=False)
    kind: str = "default"
    reply_to_id: int | None = None
    reply_to_author_id: int | None = None  # whose message that is, if Discord says so; not stored
    pinned: bool = False
    edited_at: datetime | None = None
    embeds: tuple[dict[str, Any], ...] = field(default=(), repr=False)
    mentions: tuple[int, ...] = field(default=(), repr=False)
    attachments: tuple[Attachment, ...] = field(default=())
    left_out: tuple[str, ...] = ()  # what was there and isn't kept, by kind, without its words
    unknown_fields: tuple[str, ...] = ()  # Discord's names for what we don't know; for the report

    @property
    def is_blank(self) -> bool:
        return is_blank(self.payload(), bool(self.attachments), self.kind)

    def payload(self) -> dict[str, Any]:
        """The member content that is sealed: everything a book shows, nothing else."""
        payload = {
            "content": self.content,
            "embeds": list(self.embeds),
            "mentions": list(self.mentions),
        }
        return {**payload, "left_out": list(self.left_out)} if self.left_out else payload


@dataclass(frozen=True)
class Guild:
    id: int
    name: str = field(repr=False)


@dataclass(frozen=True)
class Channel:
    """A channel or a thread.

    Posts in forum and media channels, and threads in announcement channels, are threads: a source
    must map them all to ``kind="thread"`` with their ``parent_id``. A thread's name is its author's
    words, unlike a channel's name, which is the server's.
    """

    id: int
    guild_id: int
    name: str = field(repr=False)
    kind: str = "text"  # one of the kinds the store accepts (channels.kind)
    parent_id: int | None = None  # a thread's channel, or a channel's category
    private: bool | None = None  # threads: only invited members can read it; None: not known
    owner_id: int | None = None  # threads: the member who started it, whose words the name is

    @property
    def is_thread(self) -> bool:
        return self.kind == "thread"
