"""Where capture reads from.

The backfill and live engines know only :class:`Source`. The discord.py adapter implements it for
the real server, and ``tests/fixture_source.py`` implements it with made-up data.

What a source promises, and what it doesn't:

* **History pages are snapshots.** By the time a page is stored, its messages may have been edited
  or deleted; the events saying so may already have been delivered.
* **Events may repeat, arrive out of order, or be lost.** After a loss the source delivers
  :class:`Gap`; whatever happened to earlier messages in the meantime has to be found by reading
  history again.
* **Errors say what to do next**: wait (:class:`RateLimitedError`), try later
  (:class:`SourceUnavailableError`), or give up on that channel or file (:class:`ChannelGoneError`,
  :class:`AttachmentGoneError`). They carry IDs at most, never content.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Protocol

from icearchive.model import Attachment, Channel, Guild, Message

MAX_PAGE = 100  # Discord's limit for one history request


class SourceError(Exception):
    """The source couldn't answer."""


class RateLimitedError(SourceError):
    """Nothing was done; ask again after ``retry_after`` seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited for {retry_after:g} s")
        self.retry_after = retry_after


class SourceUnavailableError(SourceError):
    """A temporary failure (network, Discord outage); the same request may work later."""


class ChannelGoneError(SourceError):
    """The channel was deleted, or can't be read any more."""

    def __init__(self, channel_id: int) -> None:
        super().__init__(f"channel {channel_id} is gone")
        self.channel_id = channel_id


class AttachmentGoneError(SourceError):
    """The file was deleted with its message, or its link no longer works."""

    def __init__(self, attachment_id: int) -> None:
        super().__init__(f"attachment {attachment_id} is gone")
        self.attachment_id = attachment_id


@dataclass(frozen=True)
class MessageCreated:
    message: Message


@dataclass(frozen=True)
class MessageEdited:
    """The whole message as it is after the edit; ``message.edited_at`` is always set."""

    message: Message

    def __post_init__(self) -> None:
        if self.message.edited_at is None:
            raise ValueError("an edited message has an edited_at")


@dataclass(frozen=True)
class MessagesDeleted:
    """One deletion or a bulk deletion. Discord sends only the IDs, not who wrote them."""

    channel_id: int
    message_ids: tuple[int, ...]


@dataclass(frozen=True)
class ChannelDeleted:
    channel_id: int


@dataclass(frozen=True)
class Gap:
    """The connection was lost and events were missed: creations, edits and deletions."""


Event = MessageCreated | MessageEdited | MessagesDeleted | ChannelDeleted | Gap


class Source(Protocol):
    async def guild(self) -> Guild: ...

    async def channels(self) -> Sequence[Channel]:
        """Every channel and thread the source can read."""
        ...

    async def history_before(
        self, channel_id: int, before: int | None, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        """Up to ``limit`` messages older than ``before`` (or the newest), **newest first**.

        Fewer than ``limit`` doesn't mean the end; an empty page does.
        """
        ...

    async def history_after(
        self, channel_id: int, after: int, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        """Up to ``limit`` messages newer than ``after``, **oldest first**. Empty at the end."""
        ...

    async def fetch_attachment(self, attachment: Attachment) -> bytes: ...

    def events(self) -> AsyncIterator[Event]:
        """Live events, from the moment of the call."""
        ...
