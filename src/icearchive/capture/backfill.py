"""Backfill: read each chosen channel's history into the store, and resume after a stop.

One run does this, for one server:

1. finish channel deletions that were interrupted;
2. list the channels, store the chosen ones (:mod:`icearchive.capture.channels`), and take channels
   that are no longer on the admin's list off it;
3. ask about every stored channel the source no longer lists: it may have been deleted while capture
   was stopped, or before an earlier run could write that down;
4. for each chosen channel: catch up with what is newer than the newest message seen, go on
   backwards from the oldest, and fetch files that are still missing.

**A stop at any point loses nothing.** The cursor moves only after a page is stored, and storing a
message again changes nothing, so the next run repeats at most one page.

**An empty page ends a channel only if the history could be read.** Discord also sends empty pages
when the permission is missing, so the engine asks before it believes one.

**Only a certain deletion removes anything.** The engine keeps trying to write that down until it
succeeds; if it is stopped before that, step 3 finds the channel again.

Not done here: edits and deletions of messages already read that happened while capture was stopped.
The live engine finds those.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Concatenate, ParamSpec, TypeVar

from icearchive.capture.channels import select
from icearchive.capture.source import (
    AttachmentGoneError,
    AttachmentLinkExpiredError,
    ChannelGoneError,
    ChannelUnreadableError,
    RateLimitedError,
    Source,
    SourceUnavailableError,
)
from icearchive.model import Attachment, Channel, Message
from icearchive.store.archive import Archive, ChannelSaved, CommitUnknownError, StoreError

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")

MAX_TRIES = 8  # in a row, for one request or write; with the waits below, about two minutes
MAX_WAIT = 300.0  # seconds between two tries


class Outcome(Enum):
    FINISHED = "finished"  # everything readable is stored
    DELETED = "deleted"
    UNREADABLE = "unreadable"  # nothing removed, not finished; the next run tries again
    FAILED = "failed"  # the source or the store kept failing; the next run goes on from here


@dataclass
class Report:
    channels: dict[int, Outcome] = field(default_factory=dict)
    missing: tuple[int, ...] = ()  # listed IDs the source doesn't have


class Backfill:
    """``open_archive`` makes an :class:`Archive` on a new connection. The backfill keeps one for
    the run and asks for another when it breaks."""

    def __init__(
        self,
        source: Source,
        open_archive: Callable[[], Archive],
        listed: Sequence[int],
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self.source = source
        self.listed = tuple(listed)
        self._open_archive = open_archive
        self._archive: Archive | None = None
        self._sleep = sleep
        self._profiled: set[int] = set()  # members whose profile was looked at in this run

    async def run(self) -> Report:
        try:
            return await self._run()
        finally:
            if self._archive is not None:
                self._archive.forget_cached_keys()
                self._archive.conn.close()

    async def _run(self) -> Report:
        await self._store(Archive.finish_deleted_channels)
        guild = await self._ask(self.source.guild)
        await self._store(Archive.ensure_guild, guild.id, guild.name)
        visible = {c.id: c for c in await self._ask(self.source.channels)}
        picked = select(visible.values(), self.listed)
        report = Report(missing=picked.missing)

        chosen = {c.id for c in picked.chosen}
        stored = await self._store(Archive.open_channels)
        for channel_id in stored:
            if channel_id not in visible:
                await self._look_for_deleted(channel_id)
            elif channel_id not in chosen:
                await self._store(Archive.save_channel, visible[channel_id], False)
        for channel in picked.parents:
            await self._store(Archive.save_channel, channel, False)
        for channel in picked.chosen:
            report.channels[channel.id] = await self._channel(channel)
        # A thread's name waits until something of its starter's is stored; it may be now.
        for channel in picked.chosen:
            if channel.is_thread and report.channels[channel.id] is not Outcome.DELETED:
                await self._store(Archive.save_channel, channel, True)
        return report

    # ---------- one channel ----------

    async def _channel(self, channel: Channel) -> Outcome:
        saved = await self._store(Archive.save_channel, channel, True)
        if saved is not ChannelSaved.STORED:
            # Its channel failed to be stored, or either was deleted since the list was made.
            return Outcome.DELETED if saved is ChannelSaved.DELETED else Outcome.FAILED
        try:
            await self._catch_up(channel.id)
            await self._go_back(channel.id)
            await self._catch_up(channel.id)  # posted meanwhile
            await self._missing_files(channel.id)
        except ChannelGoneError as gone:
            await self._mark_deleted(gone.channel_id)
            return Outcome.DELETED
        except ChannelUnreadableError:
            log.warning(
                "channel %s can't be read; nothing removed, trying again next run", channel.id
            )
            return Outcome.UNREADABLE
        except (RateLimitedError, SourceUnavailableError, StoreError) as exc:
            log.warning("channel %s stopped for now: %s", channel.id, exc)
            return Outcome.FAILED
        return Outcome.FINISHED

    async def _go_back(self, channel_id: int) -> None:
        """From the oldest message seen to the channel's first."""
        cursor = await self._store(Archive.cursor, channel_id)
        while not cursor.backfill_done:
            page = await self._ask(self.source.history_before, channel_id, cursor.oldest)
            if not page:
                await self._really_empty(channel_id)
                await self._store(Archive.advance_cursor, channel_id, None, None, True)
                return
            await self._page(page)
            ids = [m.id for m in page]
            # The first page also says where catching up starts.
            newest = max(ids) if cursor.oldest is None else None
            cursor = await self._store(Archive.advance_cursor, channel_id, min(ids), newest)

    async def _catch_up(self, channel_id: int) -> None:
        """From the newest message seen to the channel's last. Before the first page there is
        nothing to catch up with; a channel that was finished while empty is read from its start."""
        cursor = await self._store(Archive.cursor, channel_id)
        if cursor.newest is None and not cursor.backfill_done:
            return
        after = cursor.newest or 0
        while page := await self._ask(self.source.history_after, channel_id, after):
            await self._page(page)
            after = max(m.id for m in page)
            await self._store(Archive.advance_cursor, channel_id, None, after)
        await self._really_empty(channel_id)

    async def _really_empty(self, channel_id: int) -> None:
        if not await self._ask(self.source.can_read_history, channel_id):
            raise ChannelUnreadableError(channel_id)

    async def _page(self, page: Sequence[Message]) -> None:
        for message in page:
            stored = await self._store(Archive.save_message, message, "backfill")
            if stored:
                for attachment in message.attachments:
                    await self._file(message, attachment)
            await self._profile(message, stored)

    async def _profile(self, message: Message, stored: bool) -> None:
        """Keep the member's names, once a run and only if they changed. Only for a member with a
        stored message: a profile alone would be data about someone the archive has nothing from."""
        author = message.author
        if author.id in self._profiled:
            return
        if not stored:
            found = await self._store(
                Archive.stored_ids, message.channel_id, message.id - 1, message.id + 1
            )
            if not found:
                return
        self._profiled.add(author.id)
        if await self._store(Archive.read_profile, author.id) != author.profile():
            await self._store(Archive.save_profile, author)

    # ---------- files ----------

    async def _file(self, message: Message, attachment: Attachment) -> None:
        """Fetch and store one file. The message is stored first, so a large file never holds it."""
        archive = await self._ready()
        size = attachment.size
        if size is not None and size > archive.policy.max_attachment_bytes:
            return
        if await self._store(Archive.is_excluded, message.author.id):
            return  # opted out or erased since; don't even ask for it
        try:
            data = await self._ask(self.source.fetch_attachment, attachment)
        except AttachmentLinkExpiredError:
            renewed = await self._read_again(message.channel_id, message.id)
            fresh = [a for a in renewed.attachments if a.id == attachment.id] if renewed else []
            if not fresh:
                return
            try:
                data = await self._ask(self.source.fetch_attachment, fresh[0])
            except (AttachmentGoneError, AttachmentLinkExpiredError):
                return  # the next run asks again
        except AttachmentGoneError:
            return
        await self._store(Archive.attach_file, message.id, attachment.id, data)

    async def _missing_files(self, channel_id: int) -> None:
        """Files whose message was stored by a run that stopped before fetching them."""
        after = 0
        while missing := await self._store(Archive.files_missing, channel_id, after):
            for message_id, attachment_id in missing:
                after = attachment_id
                message = await self._read_again(channel_id, message_id)
                for attachment in message.attachments if message else ():
                    if message and attachment.id == attachment_id:
                        await self._file(message, attachment)

    async def _read_again(self, channel_id: int, message_id: int) -> Message | None:
        page = await self._ask(self.source.history_before, channel_id, message_id + 1, 1)
        return page[0] if page and page[0].id == message_id else None

    # ---------- deletions ----------

    async def _look_for_deleted(self, channel_id: int) -> None:
        """The source doesn't list a stored channel. Remove it only if that means deleted."""
        try:
            await self._ask(self.source.history_before, channel_id, None, 1)
        except ChannelGoneError:
            await self._mark_deleted(channel_id)
        except (ChannelUnreadableError, RateLimitedError, SourceUnavailableError):
            log.warning("stored channel %s isn't listed any more; nothing removed", channel_id)

    async def _mark_deleted(self, channel_id: int) -> None:
        """Until it is written: a write in flight (a large file, say) can hold the mark off for
        longer than the store waits for a lock."""
        await self._store_until_done(Archive.redact_channel, channel_id)

    # ---------- asking and storing, with patience ----------

    async def _ask(
        self, request: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Ask the source; wait out rate limits, and retry what is temporary."""
        failures = 0
        while True:
            try:
                return await request(*args, **kwargs)
            except RateLimitedError as limit:  # as often as it says; it is not a failure
                await self._sleep(limit.retry_after)
            except SourceUnavailableError:
                failures += 1
                if failures == MAX_TRIES:
                    raise
                await self._sleep(_wait(failures))

    async def _ready(self) -> Archive:
        if self._archive is None or self._archive.conn.closed:
            self._archive = await asyncio.to_thread(self._open_archive)
        return self._archive

    async def _store(
        self,
        write: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Call the store in a thread, one call at a time. Retries what may work the next time: a
        lock that was held, a lost connection, a commit nobody confirmed."""
        return await self._stored(MAX_TRIES, write, *args, **kwargs)

    async def _store_until_done(
        self,
        write: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        return await self._stored(None, write, *args, **kwargs)

    async def _stored(
        self,
        tries: int | None,
        write: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        failures = 0
        while True:
            try:
                archive = await self._ready()
                return await asyncio.to_thread(write, archive, *args, **kwargs)
            except StoreError as exc:
                failures += 1
                lost = self._archive is None or self._archive.conn.closed
                again = exc.retryable or lost or isinstance(exc, CommitUnknownError)
                if tries is not None and (not again or failures == tries):
                    raise
                log.warning("store: %s; trying again", exc)
                await self._sleep(_wait(failures))


def _wait(failures: int) -> float:
    return min(MAX_WAIT, 2.0 ** (failures - 1))
