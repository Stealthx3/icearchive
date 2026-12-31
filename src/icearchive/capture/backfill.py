"""Backfill: read each chosen channel's history into the store, and resume after a stop.

One run does this, for one server:

1. finish channel deletions that were interrupted, each on its own;
2. list the channels, store the chosen ones (:mod:`icearchive.capture.channels`), and take channels
   that are no longer on the admin's list off it;
3. ask about every stored channel the source no longer lists: it may have been deleted while capture
   was stopped, or before an earlier run could write that down;
4. for each chosen channel: catch up with what is newer than the newest message seen, go on
   backwards from the oldest, and fetch files that are still missing.

**A stop at any point loses nothing.** The cursor moves only after a page is stored, and storing a
message again changes nothing, so the next run repeats at most one page.

**An empty page ends a channel only if the history could be read.** Discord also sends empty pages
when the permission is missing, so the engine asks for the permission, and then for the page again:
the permission may have come back just after the first answer.

**Only a certain deletion removes anything:** gone from its own history *and* missing from a fresh
list of channels. If it can't be written down, the other channels go on, it is tried once more at
the end, and the report names it. The next run finds it again in step 1 or 3.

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

import psycopg

from icearchive.capture.channels import select
from icearchive.capture.source import (
    AttachmentGoneError,
    AttachmentLinkExpiredError,
    ChannelGoneError,
    ChannelUnreadableError,
    RateLimitedError,
    Source,
    SourceError,
    SourceUnavailableError,
)
from icearchive.model import Attachment, Channel, Message
from icearchive.store.archive import (
    Archive,
    ChannelSaved,
    CommitUnknownError,
    ConnectionLostError,
    StoreError,
)

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")

MAX_TRIES = 8  # in a row, for one request or write; with the waits below, about two minutes
MARK_TRIES = 10  # for a deletion: over eight minutes, longer than any write may hold it off
MAX_WAIT = 300.0  # seconds between two tries


class Outcome(Enum):
    FINISHED = "finished"  # everything readable is stored
    DELETED = "deleted"
    DELETION_NOT_WRITTEN = "deletion not written"  # deleted, but the store couldn't remove it
    UNREADABLE = "unreadable"  # nothing removed, not finished; the next run tries again
    FAILED = "failed"  # the source or the store kept failing; the next run goes on from here


@dataclass
class Report:
    channels: dict[int, Outcome] = field(default_factory=dict)
    missing: tuple[int, ...] = ()  # listed IDs the source doesn't have
    deletions_not_written: tuple[int, ...] = ()  # still in the store; the next run tries again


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
        self._not_written: list[int] = []  # deleted channels the store couldn't remove yet

    async def run(self) -> Report:
        try:
            return await self._run()
        finally:
            if self._archive is not None:
                self._archive.forget_cached_keys()
                self._archive.conn.close()

    async def _run(self) -> Report:
        for channel_id in await self._store(Archive.unfinished_deletions):
            await self._mark_deleted(channel_id)
        guild = await self._ask(self.source.guild)
        await self._try_to_store(Archive.ensure_guild, guild.id, guild.name)
        visible = {c.id: c for c in await self._ask(self.source.channels)}
        picked = select(visible.values(), self.listed)
        report = Report(missing=picked.missing)

        chosen = {c.id for c in picked.chosen}
        for channel_id in await self._try_to_store(Archive.open_channels) or ():
            if channel_id not in visible:
                await self._look_for_deleted(channel_id)
            elif channel_id not in chosen:
                await self._try_to_store(Archive.save_channel, visible[channel_id], False)
        for channel in picked.parents:
            await self._try_to_store(Archive.save_channel, channel, False)
        for channel in picked.chosen:
            report.channels[channel.id] = await self._channel(channel)

        again, self._not_written = self._not_written, []
        for channel_id in again:
            if await self._mark_deleted(channel_id) and channel_id in report.channels:
                report.channels[channel_id] = Outcome.DELETED
        report.deletions_not_written = tuple(self._not_written)
        # A thread's name waits until something of its starter's is stored; it may be now.
        for channel in picked.chosen:
            if channel.is_thread and report.channels[channel.id] is Outcome.FINISHED:
                await self._try_to_store(Archive.save_channel, channel, True)
        return report

    # ---------- one channel ----------

    async def _channel(self, channel: Channel) -> Outcome:
        try:
            saved = await self._store(Archive.save_channel, channel, True)
            if saved is ChannelSaved.DELETED:
                return Outcome.DELETED
            if saved is ChannelSaved.PARENT_NOT_STORED:  # storing it failed, just before
                return Outcome.FAILED
            await self._catch_up(channel.id)
            await self._go_back(channel.id)
            await self._catch_up(channel.id)  # posted meanwhile
            await self._missing_files(channel.id)
        except ChannelGoneError as gone:
            if not await self._certainly_deleted(channel.id, gone):
                return Outcome.UNREADABLE
            written = await self._mark_deleted(channel.id)
            return Outcome.DELETED if written else Outcome.DELETION_NOT_WRITTEN
        except ChannelUnreadableError:
            log.warning("channel %s can't be read; nothing removed", channel.id)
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
                page = await self._again(self.source.history_before, channel_id, cursor.oldest)
            if not page:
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
        while True:
            page = await self._ask(self.source.history_after, channel_id, after)
            if not page:
                page = await self._again(self.source.history_after, channel_id, after)
            if not page:
                return
            await self._page(page)
            after = max(m.id for m in page)
            await self._store(Archive.advance_cursor, channel_id, None, after)

    async def _again(
        self, history: Callable[[int, T], Awaitable[Sequence[Message]]], channel_id: int, at: T
    ) -> Sequence[Message]:
        """A page was empty. Make sure the history can be read, then ask for the same page again:
        the permission may have been missing for the first answer and be back by now."""
        if not await self._ask(self.source.can_read_history, channel_id):
            raise ChannelUnreadableError(channel_id)
        return await self._ask(history, channel_id, at)

    async def _page(self, page: Sequence[Message]) -> None:
        """Store the whole page first, then its files: a page gets older with every file, and what
        is deleted meanwhile should already be there to be removed."""
        new = []
        for message in page:
            stored = await self._store(Archive.save_message, message, "backfill")
            await self._profile(message, stored)
            if stored:
                new.append(message)
        for message in new:
            for attachment in message.attachments:
                await self._file(message, attachment)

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
        cap = await self._store(lambda archive: archive.policy.max_attachment_bytes)
        if attachment.size is not None and attachment.size > cap:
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
        except ChannelGoneError as gone:
            if await self._certainly_deleted(channel_id, gone):
                await self._mark_deleted(channel_id)
        except (ChannelUnreadableError, RateLimitedError, SourceUnavailableError):
            log.warning("stored channel %s isn't listed any more; nothing removed", channel_id)

    async def _certainly_deleted(self, channel_id: int, gone: ChannelGoneError) -> bool:
        """Removing a channel can't be undone, so one answer isn't enough: it must be about this
        channel, and a fresh list of channels must not have it either."""
        if gone.channel_id != channel_id:
            log.warning("asked about channel %s, answered about another", channel_id)
            return False
        try:
            listed = channel_id in {c.id for c in await self._ask(self.source.channels)}
        except SourceError as exc:
            log.warning("can't confirm that channel %s was deleted: %s", channel_id, exc)
            return False
        if listed:
            log.warning("channel %s is said to be gone, but it is still listed", channel_id)
        return not listed

    async def _mark_deleted(self, channel_id: int) -> bool:
        """Remove a deleted channel; return whether that was written. A write in flight (a large
        file, say) can hold it off for a while. If it takes too long, or can't work at all, the
        channel is noted for the end of the run."""
        try:
            await self._stored(MARK_TRIES, Archive.redact_channel, channel_id)
        except StoreError as exc:
            log.error("channel %s was deleted, but not from the store: %s", channel_id, exc)
            self._not_written.append(channel_id)
            return False
        return True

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
            self._archive = None
            try:
                self._archive = await asyncio.to_thread(self._open_archive)
            except psycopg.Error as exc:  # its text names the host and the user
                raise StoreError.of(exc) from None
        return self._archive

    async def _store(
        self,
        call: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Call the store in a thread, one call at a time. Retries what may work the next time: a
        lock that was held, a lost connection, a commit nobody confirmed."""
        return await self._stored(MAX_TRIES, call, *args, **kwargs)

    async def _try_to_store(
        self,
        call: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T | None:
        """For what the run can go on without: a failure is logged, and the next run tries again."""
        try:
            return await self._store(call, *args, **kwargs)
        except StoreError as exc:
            log.warning("store: %s; going on without it", exc)
            return None

    async def _stored(
        self,
        tries: int,
        call: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        failures = 0
        while True:
            try:
                archive = await self._ready()
                return await asyncio.to_thread(call, archive, *args, **kwargs)
            except StoreError as exc:
                failures += 1
                temporary = exc.retryable or isinstance(
                    exc, ConnectionLostError | CommitUnknownError
                )
                broken = self._archive is not None and self._archive.conn.closed
                if failures == tries or not (temporary or broken):
                    raise
                log.warning("store: %s; trying again", exc)
                await self._sleep(_wait(failures))


def _wait(failures: int) -> float:
    return min(MAX_WAIT, 2.0 ** min(failures - 1, 30))
