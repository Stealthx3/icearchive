"""Where capture reads from.

The backfill and live engines know only :class:`Source`. The discord.py adapter implements it for
the real server, and ``tests/fixture_source.py`` implements it with made-up data.

What a source promises, and what it doesn't:

* **History pages are snapshots.** By the time a page is stored, its messages may have been edited
  or deleted; the events saying so may already have been delivered.
* **Only an empty page is the end of a channel**, and only if the history could be read. A short
  page isn't the end. Discord also answers with an empty page when the bot may not read the
  history. A source raises :class:`ChannelUnreadableError` when it knows, and the engine asks
  ``can_read_history`` before it believes any empty page.
* **Events may repeat, arrive out of order, or be lost.** After a loss the source delivers
  :class:`Gap`; whatever happened to earlier messages in the meantime has to be found by reading
  history again.
* **An event may name a channel nobody has seen**, for example a new thread. Drop the event, call
  ``channels()`` and select again. If the channel is now selected, its backfill picks up what was
  dropped; if not, remember that, so the next event from it costs nothing.
* **Errors say what to do next**: wait, try later, ask for access, or treat it as deleted. *Gone*
  always means certainly deleted. When a source can't tell, it says *unreadable*, because capture
  removes what is gone and must never do that over a lost permission.
* **Errors carry IDs and numbers only.** A source raises them ``from None``: the error underneath
  can hold a signed file address or a response body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from icearchive.model import Attachment, Channel, Guild, Message

MAX_PAGE = 100  # Discord's limit for one history request


class SourceError(Exception):
    """The source couldn't answer. Raise one of the subclasses.

    An error it was raised in place of is never shown with it, even if ``from None`` is forgotten.
    """

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.__suppress_context__ = True


def _number(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("source errors take numbers and IDs, never text")
    return value


class RateLimitedError(SourceError):
    """Nothing was done; ask again after ``retry_after`` seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited for {_number(retry_after):g} s")
        self.retry_after = retry_after


class SourceUnavailableError(SourceError):
    """A temporary failure (network, Discord outage); the same request may work later."""

    def __init__(self, status: int | None = None) -> None:
        super().__init__(
            "source unavailable" + ("" if status is None else f" (status {_number(status)})")
        )
        self.status = status


class ChannelGoneError(SourceError):
    """The channel was certainly deleted. Never raised for a missing permission."""

    def __init__(self, channel_id: int) -> None:
        super().__init__(f"channel {_number(channel_id)} was deleted")
        self.channel_id = channel_id


class ChannelUnreadableError(SourceError):
    """The bot may not read the channel or its history, or the source can't tell why it failed.
    What is stored stays."""

    def __init__(self, channel_id: int) -> None:
        super().__init__(f"channel {_number(channel_id)} can't be read")
        self.channel_id = channel_id


class MessageGoneError(SourceError):
    """This one message was certainly deleted: Discord doesn't know it, in a channel it knows."""

    def __init__(self, message_id: int) -> None:
        super().__init__("a message was deleted")
        _number(message_id)
        self.message_id = message_id


class AttachmentGoneError(SourceError):
    """The file was deleted, or its message was."""

    def __init__(self, attachment_id: int) -> None:
        super().__init__("a file was deleted")
        _number(attachment_id)
        self.attachment_id = attachment_id


class AttachmentLinkExpiredError(SourceError):
    """The file's address is no longer valid. Reading the message again gives a new one:
    ``history_before(channel_id, message_id + 1, 1)``."""

    def __init__(self, attachment_id: int) -> None:
        super().__init__("the link to a file has expired")
        _number(attachment_id)
        self.attachment_id = attachment_id


class AttachmentTooLargeError(SourceError):
    """The file is larger than asked for; reading stopped there."""

    def __init__(self, attachment_id: int) -> None:
        super().__init__("a file is too large")
        _number(attachment_id)
        self.attachment_id = attachment_id


class UnexpectedDataError(SourceError):
    """Discord sent something that doesn't have the documented shape. ``problem`` names a field or a
    kind of error, never a value: that could be what a member wrote. The text has an ID only if it
    is a channel's or the server's: a message's or an event's could lead to who wrote it."""

    def __init__(self, what: str, item_id: int | None, problem: str) -> None:
        if item_id is None:
            what += " without an ID"
        elif what in ("server", "channel", "page"):
            what += f" {item_id}"
        super().__init__(f"unexpected {what}: {problem}")
        self.item_id = item_id
        self.problem = problem


@dataclass(frozen=True)
class Malformed:
    """A message or channel that is there, but in a shape nobody understands. It keeps its place, so
    that it never looks deleted. ``problem`` as in :class:`UnexpectedDataError`."""

    id: int
    problem: str


@dataclass(frozen=True)
class MessageCreated:
    message: Message


@dataclass(frozen=True)
class MessageEdited:
    """The whole message as it is after the edit; ``message.edited_at`` is always set.

    A source drops message updates without an edit time (a link preview loading, for example): the
    member changed nothing.
    """

    message: Message

    def __post_init__(self) -> None:
        if self.message.edited_at is None:
            raise ValueError("an edited message has an edited_at")


@dataclass(frozen=True)
class MessagesDeleted:
    """One deletion or a bulk deletion. Discord sends only the IDs, not who wrote them."""

    channel_id: int
    message_ids: tuple[int, ...]
    incomplete: bool = False  # it named more, but not in a way anybody understands


@dataclass(frozen=True)
class NotUnderstood:
    """An event about messages or channels in an unexpected shape: something changed, and this is
    all that is certain. For ``Checks.unclear``."""

    channel_id: int | None
    message_ids: tuple[int, ...]
    deleted: bool
    problem: str  # which field, or what kind of error; never a value


@dataclass(frozen=True)
class ChannelDeleted:
    """The channel was deleted, with its threads. Its threads may get no event of their own."""

    channel_id: int


@dataclass(frozen=True)
class Gap:
    """The connection was lost and events were missed: creations, edits and deletions."""


Event = MessageCreated | MessageEdited | MessagesDeleted | ChannelDeleted | NotUnderstood | Gap


@dataclass(frozen=True)
class ChannelList:
    channels: tuple[Channel, ...]
    at: datetime  # Discord's own time of this answer (its ``Date`` header, exact to the second)
    malformed: tuple[Malformed, ...] = ()  # there, so not deleted, but it can't be read
    # An entry had no usable ID. It could be any channel that seems to be missing.
    nameless: bool = False

    def __post_init__(self) -> None:
        if self.at.tzinfo is None:
            raise ValueError("a time without a zone could be off by hours")


class Source(Protocol):
    async def guild(self) -> Guild: ...

    async def channels(self) -> ChannelList:
        """Every channel and thread the source can read, **archived threads included**.

        Discord lists active and archived threads separately; a source asks for both. ``at`` is
        the time of the **first** answer, and never this machine's clock: it decides what counts
        as posted while a channel was off the list. Raises :class:`SourceUnavailableError` if the
        header is missing or can't be read.
        """
        ...

    async def has_message_content(self) -> bool:
        """Whether the bot has the message content intent. Without it Discord sends every message
        with empty text, no embeds and no files.

        The answer must be **fresh, from Discord, at every call**. The intent can be switched off
        while the bot is connected, so an answer remembered from the start of the connection would
        let empty messages in.
        """
        ...

    async def can_read_history(self, channel_id: int) -> bool:
        """Whether the bot has the permission to read the channel's history, right now."""
        ...

    async def history_before(
        self, channel_id: int, before: int | None, limit: int = MAX_PAGE
    ) -> Sequence[Message | Malformed]:
        """Up to ``limit`` messages older than ``before`` (or the newest), **newest first**.

        Fewer than ``limit`` doesn't mean the end; an empty page does. A message in an unexpected
        shape stays in its place as :class:`Malformed`.
        """
        ...

    async def history_after(
        self, channel_id: int, after: int, limit: int = MAX_PAGE
    ) -> Sequence[Message | Malformed]:
        """Up to ``limit`` messages newer than ``after``, **oldest first**. Empty at the end."""
        ...

    async def message(self, channel_id: int, message_id: int) -> Message | Malformed:
        """This one message, as it is now. Raises :class:`MessageGoneError` only if Discord says
        that it doesn't know the message; without the permission it says something else."""
        ...

    async def fetch_attachment(self, attachment: Attachment, max_bytes: int) -> bytes:
        """The file. Stops reading after ``max_bytes`` with :class:`AttachmentTooLargeError`, so a
        file whose size nobody knows can't fill the memory."""
        ...

    def events(self) -> AsyncIterator[Event]:
        """Live events, from the moment of the call until the source is closed."""
        ...
