"""Discord-neutral records that capture works with.

The capture engine, the store and the tests use these, never discord.py's types, so the bot adapter
is the only module that knows Discord's library. All IDs are Discord snowflakes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Author:
    id: int
    is_bot: bool = False
    username: str = ""
    display_name: str = ""
    avatar: str | None = None  # Discord's avatar hash, not an image

    def profile(self) -> dict[str, Any]:
        return {"username": self.username, "display_name": self.display_name, "avatar": self.avatar}


@dataclass(frozen=True)
class Attachment:
    id: int
    filename: str
    url: str = ""  # where the source fetches it from; never stored
    description: str | None = None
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
    content: str = ""
    kind: str = "default"
    reply_to_id: int | None = None
    pinned: bool = False
    edited_at: datetime | None = None
    embeds: tuple[dict[str, Any], ...] = ()
    mentions: tuple[int, ...] = ()
    attachments: tuple[Attachment, ...] = field(default=())

    def payload(self) -> dict[str, Any]:
        """The member content that is sealed: everything a book shows, nothing else."""
        return {
            "content": self.content,
            "embeds": list(self.embeds),
            "mentions": list(self.mentions),
        }
