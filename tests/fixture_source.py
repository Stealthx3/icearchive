"""A made-up server that behaves like Discord at its most awkward, on demand.

:class:`FixtureSource` implements ``icearchive.capture.source.Source``. The test changes the server
(``post``, ``edit``, ``delete`` …); each change emits the event Discord would. Awkward cases:

* **something happens while a page or file is on its way**: ``during(n, fn)`` runs ``fn`` in the nth
  request, after its answer was taken and before it is returned. Used for a deletion or edit before
  its message is stored, both at once, a channel deleted halfway, and a member who opts out or is
  erased in the middle of a backfill;
* **repeated and reordered events**: ``repeat_last()``, and ``held()`` with an order;
* **a gap after a disconnect**: ``disconnected()`` loses its events and ends with ``Gap``;
* **rate limits and failures**: ``fail(n, error)`` makes the nth request fail, doing nothing;
* **a restart at every step**: raise :class:`Crash` with ``fail`` or from ``during``, for each n in
  ``range(1, source.requests + 1)``, taking ``requests`` from an undisturbed run.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta

from icearchive.capture.source import (
    MAX_PAGE,
    AttachmentGoneError,
    ChannelDeleted,
    ChannelGoneError,
    Event,
    Gap,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
)
from icearchive.model import Attachment, Channel, Guild, Message


class Crash(BaseException):
    """The process stops here. A BaseException, so no ``except Exception`` can survive it."""


class FixtureSource:
    def __init__(self, guild: Guild, channels: Sequence[Channel]) -> None:
        self._guild = guild
        self._channels = {c.id: c for c in channels}
        self._messages: dict[int, dict[int, Message]] = {c.id: {} for c in channels}
        self._files: dict[int, bytes] = {}
        self._listeners: list[asyncio.Queue[Event]] = []
        self._held: list[Event] | None = None
        self._connected = True
        self._last: Event | None = None
        self._during: dict[int, Callable[[], object]] = {}
        self._fail: dict[int, BaseException] = {}
        self.requests = 0
        self.log: list[str] = []  # what each request asked, in order

    # ---------- the server changes ----------

    def add_channel(self, channel: Channel) -> None:
        self._channels[channel.id] = channel
        self._messages[channel.id] = {}

    def post(self, message: Message, files: dict[int, bytes] | None = None) -> Message:
        assert message.id not in self._messages[message.channel_id], "message IDs are unique"
        self._messages[message.channel_id][message.id] = message
        for att in message.attachments:
            self._files[att.id] = (files or {}).get(att.id, b"F" * (att.size or 0))
        self._emit(MessageCreated(message))
        return message

    def edit(
        self,
        message: Message,
        content: str,
        at: datetime | None = None,
        keep: Sequence[int] | None = None,
    ) -> Message:
        """Edit the message as it is now; ``keep`` lists the attachments that stay."""
        now = self._messages[message.channel_id][message.id]
        when = at or (now.edited_at or now.created_at) + timedelta(minutes=1)
        atts = tuple(a for a in now.attachments if keep is None or a.id in keep)
        for att in now.attachments:
            if att not in atts:
                self._files.pop(att.id, None)
        new = replace(now, content=content, edited_at=when, attachments=atts)
        self._messages[message.channel_id][message.id] = new
        self._emit(MessageEdited(new))
        return new

    def delete(self, *messages: Message) -> None:
        """Delete one message, or several of one channel in one bulk event."""
        (channel_id,) = {m.channel_id for m in messages}
        for m in messages:
            gone = self._messages[channel_id].pop(m.id)
            for att in gone.attachments:
                self._files.pop(att.id, None)
        self._emit(MessagesDeleted(channel_id, tuple(m.id for m in messages)))

    def delete_channel(self, channel_id: int) -> None:
        """Delete a channel with its threads. Discord sends no event for each message."""
        threads = [
            c.id for c in self._channels.values() if c.is_thread and c.parent_id == channel_id
        ]
        for cid in [*threads, channel_id]:
            for m in self._messages.pop(cid).values():
                for att in m.attachments:
                    self._files.pop(att.id, None)
            del self._channels[cid]
            self._emit(ChannelDeleted(cid))

    def current(self, channel_id: int) -> list[Message]:
        """The truth a finished capture must match, oldest first."""
        return [m for _, m in sorted(self._messages.get(channel_id, {}).items())]

    # ---------- awkward deliveries ----------

    def _emit(self, event: Event) -> None:
        if not self._connected:
            return  # lost
        if self._held is not None:
            self._held.append(event)
            return
        self._last = event
        for queue in self._listeners:
            queue.put_nowait(event)

    def repeat_last(self) -> None:
        """Deliver the last event again."""
        assert self._last is not None, "nothing was delivered yet"
        self._emit(self._last)

    @contextmanager
    def held(self, order: Sequence[int] | None = None) -> Iterator[None]:
        """Hold events back, then deliver them in ``order`` (default: reversed)."""
        assert self._held is None, "already holding"
        self._held = []
        try:
            yield
        finally:
            events, self._held = self._held, None
        order = range(len(events))[::-1] if order is None else order
        assert sorted(order) == list(range(len(events))), "the order names every held event once"
        for i in order:
            self._emit(events[i])

    @contextmanager
    def disconnected(self) -> Iterator[None]:
        """Lose every event inside, then report a gap."""
        self._connected = False
        try:
            yield
        finally:
            self._connected = True
        self._emit(Gap())

    def during(self, request: int, fn: Callable[[], object]) -> None:
        """Run ``fn`` in that request (counted from 1), with its answer already on the way."""
        self._during[request] = fn

    def fail(self, request: int, error: BaseException) -> None:
        """Make that request (counted from 1) fail before it does anything."""
        self._fail[request] = error

    # ---------- the Source interface ----------

    def _ask(self, what: str) -> int:
        self.requests += 1
        self.log.append(what)
        if (error := self._fail.pop(self.requests, None)) is not None:
            raise error
        return self.requests

    def _on_the_way(self, request: int) -> None:
        if (fn := self._during.pop(request, None)) is not None:
            fn()

    async def guild(self) -> Guild:
        self._on_the_way(self._ask("guild"))
        return self._guild

    async def channels(self) -> Sequence[Channel]:
        request = self._ask("channels")
        answer = list(self._channels.values())
        self._on_the_way(request)
        return answer

    async def history_before(
        self, channel_id: int, before: int | None, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        request = self._ask(f"before {channel_id} {before}")
        self._check(channel_id, limit)
        page = [m for m in self.current(channel_id)[::-1] if before is None or m.id < before]
        self._on_the_way(request)
        return page[:limit]

    async def history_after(
        self, channel_id: int, after: int, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        request = self._ask(f"after {channel_id} {after}")
        self._check(channel_id, limit)
        page = [m for m in self.current(channel_id) if m.id > after]
        self._on_the_way(request)
        return page[:limit]

    def _check(self, channel_id: int, limit: int) -> None:
        if channel_id not in self._channels:
            raise ChannelGoneError(channel_id)
        if not 1 <= limit <= MAX_PAGE:
            raise ValueError(f"limit is 1 to {MAX_PAGE}")

    async def fetch_attachment(self, attachment: Attachment) -> bytes:
        request = self._ask(f"file {attachment.id}")
        data = self._files.get(attachment.id)
        if data is None:
            raise AttachmentGoneError(attachment.id)
        self._on_the_way(request)
        return data

    def events(self) -> AsyncIterator[Event]:
        queue: asyncio.Queue[Event] = asyncio.Queue()
        self._listeners.append(queue)  # now, not when the first event is awaited
        return self._drain(queue)

    async def _drain(self, queue: asyncio.Queue[Event]) -> AsyncIterator[Event]:
        """Deliver what has been emitted, then stop, so a test ends by itself."""
        while not queue.empty():
            yield queue.get_nowait()
