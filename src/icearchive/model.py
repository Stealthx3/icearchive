"""Discord-neutral records that capture works with.

The capture engine, the store and the tests use these, never discord.py's types, so the bot adapter
is the only module that knows Discord's library. All IDs are Discord snowflakes.

Their ``repr`` shows IDs only, never names or content, so a record in a log or a traceback reveals
no member's words.
"""

from __future__ import annotations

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


@dataclass(frozen=True)
class Message:
    id: int
    channel_id: int
    author: Author
    created_at: datetime
    content: str = field(default="", repr=False)
    kind: str = "default"
    reply_to_id: int | None = None
    pinned: bool = False
    edited_at: datetime | None = None
    embeds: tuple[dict[str, Any], ...] = field(default=(), repr=False)
    mentions: tuple[int, ...] = field(default=(), repr=False)
    attachments: tuple[Attachment, ...] = field(default=())

    @property
    def is_blank(self) -> bool:
        """Neither text, embeds nor files. Discord sends messages like this when the bot lacks the
        message content intent, so nothing may be concluded from it."""
        return not (self.content or self.embeds or self.attachments)

    def payload(self) -> dict[str, Any]:
        """The member content that is sealed: everything a book shows, nothing else."""
        return {
            "content": self.content,
            "embeds": list(self.embeds),
            "mentions": list(self.mentions),
        }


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
