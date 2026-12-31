"""A made-up server that behaves like Discord at its most awkward, on demand.

:class:`FixtureSource` implements ``icearchive.capture.source.Source``. The test changes the server
(``post``, ``edit``, ``delete`` …); each change emits the event Discord would. Awkward cases:

* **something happens while a page or file is on its way**: ``during(n, fn)`` runs ``fn`` in the nth
  request, after its answer was taken and before it is returned. ``fn`` may be a coroutine function;
  awaiting ``handled()`` in it makes a running engine finish with an event *before* it gets the
  page that event is about. Used for a deletion or edit before its message is stored, both at once,
  a channel deleted halfway, and a member who opts out or is erased in the middle of a backfill;
* **repeated and reordered events**: ``repeat_last()``, and ``held()`` with an order;
* **a gap after a disconnect**: ``disconnected()`` loses its events and ends with ``Gap``;
* **short pages that aren't the last**: ``short_pages = n``;
* **a page with a hole**: a message in ``left_out`` is there, but no page has it;
* **a lost permission** as opposed to a deletion, with an error (``lose_access``) or, as Discord
  does for the history permission, with empty pages (``hide_history``);
* **expired file links** (``expire_links``) as opposed to deleted files;
* **no message content intent** (``content_intent = False``, at any time, as when the owner
  switches it off in the middle of a run): messages come without their content;
* **no time from the server** (``sends_time = False``);
* **rate limits and failures**: ``fail(n, error)`` makes the nth request fail, doing nothing;
* **a restart at every step**: raise :class:`Crash` with ``fail`` or from ``during``, for each n in
  ``range(1, source.requests + 1)``, taking ``requests`` from an undisturbed run.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from icearchive.capture.source import (
    MAX_PAGE,
    AttachmentGoneError,
    AttachmentLinkExpiredError,
    AttachmentTooLargeError,
    ChannelDeleted,
    ChannelGoneError,
    ChannelList,
    ChannelUnreadableError,
    Event,
    Gap,
    Malformed,
    MessageCreated,
    MessageEdited,
    MessageGoneError,
    MessagesDeleted,
    SourceError,
    SourceUnavailableError,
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
        self._links: dict[int, str] = {}  # each attachment's address that works now
        self._unreadable: set[int] = set()
        self._hidden: set[int] = set()
        self._listeners: list[asyncio.Queue[Event | None]] = []
        self._closed = False
        self.short_pages = MAX_PAGE  # no page holds more than this, whatever the limit
        self.left_out: set[int] = set()
        self._held: list[Event] | None = None
        self._connected = True
        self._last: Event | None = None
        self._during: dict[int, Callable[[], object]] = {}
        self._fail: dict[int, BaseException] = {}
        self.now = datetime(2025, 3, 31, tzinfo=UTC)  # the server's own clock
        self.sends_time = True
        self.content_intent = True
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
            self._links[att.id] = att.url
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

    def lose_access(self, channel_id: int) -> None:
        """The bot can't read the channel any more: no pages, no events. Nothing is deleted."""
        self._unreadable.add(channel_id)

    def regain_access(self, channel_id: int) -> None:
        self._unreadable.discard(channel_id)

    def hide_history(self, channel_id: int, hidden: bool = True) -> None:
        """Take the history permission away (or give it back): pages are empty, without an error."""
        (self._hidden.add if hidden else self._hidden.discard)(channel_id)

    def expire_links(self) -> None:
        """Every file address handed out so far stops working; reading history gives new ones."""
        for messages in self._messages.values():
            for m in messages.values():
                fresh = tuple(replace(a, url=a.url + "?renewed") for a in m.attachments)
                self._links.update({a.id: a.url for a in fresh})
                messages[m.id] = replace(m, attachments=fresh)

    def delete_channel(self, channel_id: int, thread_events: bool = True) -> None:
        """Delete a channel with its threads. Discord sends no event for each message, and may
        send none for each thread (``thread_events=False``)."""
        threads = [
            c.id for c in self._channels.values() if c.is_thread and c.parent_id == channel_id
        ]
        for cid in [*threads, channel_id]:
            for m in self._messages.pop(cid).values():
                for att in m.attachments:
                    self._files.pop(att.id, None)
            del self._channels[cid]
            if thread_events or cid == channel_id:
                self._emit(ChannelDeleted(cid))

    @property
    def channel_ids(self) -> set[int]:
        return set(self._channels)

    def current(self, channel_id: int) -> list[Message]:
        """The truth a finished capture must match, oldest first."""
        return [m for _, m in sorted(self._messages.get(channel_id, {}).items())]

    # ---------- awkward deliveries ----------

    def _emit(self, event: Event) -> None:
        if not self._connected or self._channel_of(event) in self._unreadable:
            return  # lost
        if self._held is not None:
            self._held.append(event)
            return
        self._last = event
        for queue in self._listeners:
            queue.put_nowait(event)

    @staticmethod
    def _channel_of(event: Event) -> int | None:
        if isinstance(event, MessageCreated | MessageEdited):
            return event.message.channel_id
        return None if isinstance(event, Gap) else event.channel_id

    async def handled(self) -> None:
        """Wait until every listener has finished with every event delivered so far."""
        for queue in self._listeners:
            await queue.join()

    def close(self) -> None:
        """End every event stream once its events are delivered."""
        self._closed = True
        for queue in self._listeners:
            queue.put_nowait(None)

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

    async def _on_the_way(self, request: int) -> None:
        if (fn := self._during.pop(request, None)) is not None:
            result = fn()
            if inspect.isawaitable(result):
                await result
        await asyncio.sleep(0)  # like a network call: other tasks get a turn

    async def guild(self) -> Guild:
        await self._on_the_way(self._ask("guild"))
        return self._guild

    async def channels(self) -> ChannelList:
        request = self._ask("channels")
        seen = tuple(c for c in self._channels.values() if c.id not in self._unreadable)
        if not self.sends_time:
            await self._refuse(request, SourceUnavailableError())
        answer = ChannelList(seen, self.now.replace(microsecond=0))
        await self._on_the_way(request)
        return answer

    async def has_message_content(self) -> bool:
        request = self._ask("may see content")
        allowed = self.content_intent
        await self._on_the_way(request)
        return allowed

    async def can_read_history(self, channel_id: int) -> bool:
        await self._on_the_way(self._ask(f"may read {channel_id}"))
        return channel_id in self._channels and channel_id not in self._unreadable | self._hidden

    async def history_before(
        self, channel_id: int, before: int | None, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        request = self._ask(f"before {channel_id} {before}")
        await self._refuse(request, self._problem(channel_id, limit))
        page = [m for m in self._visible(channel_id)[::-1] if before is None or m.id < before]
        await self._on_the_way(request)
        return page[: min(limit, self.short_pages)]

    async def history_after(
        self, channel_id: int, after: int, limit: int = MAX_PAGE
    ) -> Sequence[Message]:
        request = self._ask(f"after {channel_id} {after}")
        await self._refuse(request, self._problem(channel_id, limit))
        page = [m for m in self._visible(channel_id) if m.id > after]
        await self._on_the_way(request)
        return page[: min(limit, self.short_pages)]

    def _visible(self, channel_id: int) -> list[Message]:
        if channel_id in self._hidden:
            return []
        return [self._as_seen(m) for m in self.current(channel_id) if m.id not in self.left_out]

    def _as_seen(self, m: Message) -> Message:
        return m if self.content_intent else replace(m, content="", embeds=(), attachments=())

    async def message(self, channel_id: int, message_id: int) -> Message | Malformed:
        request = self._ask(f"message {channel_id} {message_id}")
        await self._refuse(request, self._problem(channel_id, 1))
        if channel_id in self._hidden:
            await self._refuse(request, ChannelUnreadableError(channel_id))
        found = self._messages[channel_id].get(message_id)
        if found is None:
            await self._refuse(request, MessageGoneError(message_id))
        assert found is not None
        answer = self._as_seen(found)
        await self._on_the_way(request)
        return answer

    async def _refuse(self, request: int, problem: SourceError | None) -> None:
        """An error is an answer too: something can happen while it is on its way."""
        if problem is not None:
            await self._on_the_way(request)
            raise problem

    def _problem(self, channel_id: int, limit: int) -> SourceError | None:
        if not 1 <= limit <= MAX_PAGE:
            raise ValueError(f"limit is 1 to {MAX_PAGE}")
        if channel_id not in self._channels:
            return ChannelGoneError(channel_id)
        return ChannelUnreadableError(channel_id) if channel_id in self._unreadable else None

    async def fetch_attachment(self, attachment: Attachment, max_bytes: int = 1 << 30) -> bytes:
        request = self._ask(f"file {attachment.id}")
        data = self._files.get(attachment.id)
        if data is None:
            await self._refuse(request, AttachmentGoneError(attachment.id))
        elif attachment.url != self._links[attachment.id]:
            await self._refuse(request, AttachmentLinkExpiredError(attachment.id))
        elif len(data) > max_bytes:
            await self._refuse(request, AttachmentTooLargeError(attachment.id))
        await self._on_the_way(request)
        assert data is not None
        return data

    def events(self) -> AsyncIterator[Event]:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        self._listeners.append(queue)  # now, not when the first event is awaited
        if self._closed:
            queue.put_nowait(None)
        return self._stream(queue)

    async def _stream(self, queue: asyncio.Queue[Event | None]) -> AsyncIterator[Event]:
        """Deliver events until the source is closed. An event counts as handled when the listener
        asks for the next one."""
        while (event := await queue.get()) is not None:
            yield event
            queue.task_done()
        queue.task_done()
