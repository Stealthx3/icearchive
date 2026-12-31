"""Backfill: read each chosen channel's history into the store, and resume after a stop.

One run does this, for one server:

1. finish channel deletions that were interrupted, each on its own, and take channels off the list
   that the admin took off, before Discord is asked for anything;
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

**A blank message is stored only if its member certainly left it blank.** Discord sends every
message blank when the bot lacks the message content intent, and the owner can switch that off while
a run reads. So a page with a blank message counts only if the intent was there before *and* after
it was read. If it is missing, the run ends, and the cursor stays in front of the page.

**One message in an unexpected shape doesn't stop a channel.** It is counted and passed, and its ID
is stored in the step that moves the cursor; every report names it until it was read properly. With
three on one page, or in a row across pages and channels, Discord's format has rather changed: the
channel stops in front of that page, and the next channel goes on.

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
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Concatenate, ParamSpec, TypeVar

import psycopg

from icearchive.capture.channels import is_listed, select
from icearchive.capture.source import (
    AttachmentGoneError,
    AttachmentLinkExpiredError,
    AttachmentTooLargeError,
    ChannelGoneError,
    ChannelList,
    ChannelUnreadableError,
    Malformed,
    RateLimitedError,
    Source,
    SourceError,
    SourceUnavailableError,
    UnexpectedDataError,
)
from icearchive.crypto import CryptoError
from icearchive.model import Attachment, Channel, Message
from icearchive.store.archive import (
    Archive,
    ChannelSaved,
    CommitUnknownError,
    ConnectionLostError,
    FileProblem,
    Gap,
    Listing,
    StoredChannel,
    StoreError,
    snowflake_at,
)

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")
Page = Sequence[Message | Malformed]

MAX_TRIES = 8  # in a row, for one request or write; with the waits below, about two minutes
MARK_TRIES = 10  # for a deletion: over eight minutes, longer than any write may hold it off
FILE_TRIES = 3  # for one file, which then waits for a later run
MAX_WAIT = 300.0  # seconds between two tries
# On one page, or in a row across pages and channels. With more, Discord's format rather changed.
MAX_MALFORMED = 2
CLOCKS_APART = timedelta(hours=1)  # Discord's time and this machine's; more is an alarm


class Outcome(Enum):
    FINISHED = "finished"  # everything readable is stored; see also the report's counts
    DELETED = "deleted"
    DELETION_BEGUN = "deletion begun"  # takes nothing new, but messages are still stored
    DELETION_NOT_WRITTEN = "deletion not written"  # deleted, but the store doesn't know yet
    UNREADABLE = "unreadable"  # nothing removed, not finished; the next run tries again
    FAILED = "failed"  # the source or the store kept failing; the next run goes on from here


@dataclass
class Report:
    """What a run did. It exists from the start, and says so when the run ended early."""

    channels: dict[int, Outcome] = field(default_factory=dict)
    missing: tuple[int, ...] = ()  # listed IDs the source doesn't have
    deletions_not_written: tuple[int, ...] = ()  # still in the store; the next run tries again
    steps_skipped: list[str] = field(default_factory=list)  # tried, failed, gone on without
    # Channel → how many messages the store refused, or came in a shape nobody understands.
    messages_refused: dict[int, int] = field(default_factory=dict)
    # Channel → IDs of messages that were passed and never stored, in this run or an earlier one.
    messages_not_stored: dict[int, tuple[int, ...]] = field(default_factory=dict)
    # Channel → IDs of stored messages with a newer version that couldn't be stored. They aren't
    # shown until they were read properly.
    messages_outdated: dict[int, tuple[int, ...]] = field(default_factory=dict)
    channels_malformed: tuple[int, ...] = ()  # listed by Discord in a shape nobody understands
    unknown_fields: set[str] = field(default_factory=set)  # new in Discord's messages: names only
    files_missing: dict[str, int] = field(default_factory=dict)  # state → how many, in the store
    # Pages that were read again because a message in them was blank; three more requests each.
    pages_read_twice: int = 0
    # Not read, because the channel was off the list then (Discord's time). The operator can ask for
    # it to be read after all; until then every report names it.
    passed_over: list[Gap] = field(default_factory=list)
    ended_early: str | None = None  # why the run stopped before it was done


class Backfill:
    """``open_archive`` makes an :class:`Archive` on a new connection. The backfill keeps one for
    the run and asks for another when it breaks. Only one can read into a store at a time."""

    def __init__(
        self,
        source: Source,
        open_archive: Callable[[], Archive],
        listed: Sequence[int],
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        host_time: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.source = source
        self.listed = tuple(listed)
        self.report = Report()
        self._open_archive = open_archive
        self._archive: Archive | None = None
        self._sleep = sleep
        self._host_time = host_time  # only raises an alarm; it never decides what is read
        self._profiled: set[int] = set()  # members whose profile was looked at in this run
        self._not_written: list[int] = []  # deleted channels the store couldn't remove yet
        self._deleted: set[int] = set()  # channels found deleted in this run
        self._malformed_in_a_row = 0  # across pages and channels
        self._nameless = False  # a list of channels had an entry without an ID
        self._not_saved: set[int] = set()  # channels whose row couldn't be written in this run

    async def run(self) -> Report:
        """Always returns the report, which says how far it came and why it ended early."""
        try:
            await self._run()
        except Exception as exc:
            self.report.ended_early = _said(exc)
            log.error("the backfill ended early: %s", self.report.ended_early)
        finally:
            self.report.deletions_not_written = tuple(self._not_written)
            if self._archive is not None:
                self._archive.forget_cached_keys()
                with suppress(StoreError):  # so the next run needn't wait for the server to notice
                    self._archive.release_reading()
                self._archive.conn.close()
        return self.report

    async def _run(self) -> None:
        for channel_id in await self._store(Archive.unfinished_deletions):
            await self._mark_deleted(channel_id)
        # Before Discord is asked, so it counts even if Discord is out.
        for channel in await self._try_to_store("unlisting", Archive.stored_channels) or ():
            if channel.listed and not is_listed(channel, frozenset(self.listed)):
                await self._try_to_store(f"unlisting {channel.id}", Archive.unlist, channel.id)
        failed: Exception | None = None
        try:
            await self._read()
        except Exception as exc:
            failed = exc  # Discord may be out, but writing a deletion down doesn't need it
        again, self._not_written = self._not_written, []
        for channel_id in again:
            await self._mark_deleted(channel_id, tries=1)
        await self._settle_outcomes()
        self.report.passed_over = await self._try_to_store("gaps", Archive.gaps) or []
        self.report.messages_not_stored = (
            await self._try_to_store("refused messages", Archive.refused_messages) or {}
        )
        self.report.messages_outdated = (
            await self._try_to_store("outdated messages", Archive.outdated_messages) or {}
        )
        if failed is not None:
            raise failed

    async def _read(self) -> None:
        report = self.report
        await self._need_content()
        guild = await self._ask(self.source.guild)
        await self._try_to_store("server name", Archive.ensure_guild, guild.id, guild.name)
        listing = await self._ask(self.source.channels)
        # Before anything is saved: a wrong time, once stored, would let in what was posted while a
        # channel was off the list.
        if abs(listing.at - self._host_time()) > CLOCKS_APART:
            raise ClocksDisagreeError
        self._note_nameless(listing)
        visible = {c.id: c for c in listing.channels}
        picked = select(visible.values(), self.listed)
        malformed = {m.id for m in listing.malformed}
        report.channels_malformed = tuple(sorted(malformed))
        for odd in listing.malformed:
            log.warning("channel %s can't be understood: %s", odd.id, odd.problem)
            if odd.id in self.listed:
                report.channels[odd.id] = Outcome.FAILED
        # Their threads can't be judged or stored without them, but Discord shows those too.
        for thread in visible.values():
            if (
                thread.is_thread
                and thread.parent_id in malformed
                and is_listed(thread, frozenset(self.listed))
            ):
                report.channels[thread.id] = Outcome.FAILED
        report.missing = tuple(i for i in picked.missing if i not in report.channels)

        chosen = {c.id for c in picked.chosen}
        stored = await self._try_to_store("deleted channels", Archive.stored_channels)
        for channel in stored or ():
            if channel.id in chosen or (channel.is_thread and channel.parent_id in self._deleted):
                continue
            if channel.id in malformed:
                continue  # it is there
            if channel.id not in visible:
                await self._look_for_deleted(channel)
            elif not is_listed(visible[channel.id], frozenset(self.listed)):
                # (A listed thread whose own channel can't be seen isn't chosen, but stays listed.)
                await self._try_to_store(
                    f"unlisting {channel.id}", Archive.save_channel, visible[channel.id], False
                )
        for parent in picked.parents:
            await self._try_to_store(f"channel {parent.id}", Archive.save_channel, parent, False)
        # All of them first: reading can take hours, and a stop meanwhile must not make the gap of a
        # channel longer that was put back in this run too.
        for channel_now in picked.chosen:
            problem = await self._save(channel_now, listing.at)
            if problem is not None:
                report.channels[channel_now.id] = problem
        for channel_now in picked.chosen:
            if channel_now.id not in report.channels:
                report.channels[channel_now.id] = await self._channel(channel_now)
        await self._asked_for(picked.chosen)
        # A thread's name waits until something of its starter's is stored; it may be now.
        for thread in picked.chosen:
            if thread.is_thread and report.channels[thread.id] is Outcome.FINISHED:
                await self._try_to_store(
                    f"name of thread {thread.id}", Archive.save_channel, thread, True
                )
        report.files_missing = await self._try_to_store("file counts", Archive.file_counts) or {}

    def _note_nameless(self, listing: ChannelList) -> None:
        if listing.nameless and not self._nameless:
            self._nameless = True
            log.warning("the list of channels has an entry without an ID")
            self.report.steps_skipped.append(
                "finding deleted channels: the list of channels has an entry without an ID"
            )

    async def _settle_outcomes(self) -> None:
        """Say of a deleted channel what is true now, at the end of the run."""
        found = {
            c: o
            for c, o in self.report.channels.items()
            if o in (Outcome.DELETED, Outcome.DELETION_BEGUN, Outcome.DELETION_NOT_WRITTEN)
        }
        if not found:
            return
        unknown = await self._try_to_store("deletion states", Archive.open_channels)
        begun = await self._try_to_store("deletion states", Archive.unfinished_deletions)
        for channel_id in found:
            if unknown is None or begun is None or channel_id in unknown:
                self.report.channels[channel_id] = Outcome.DELETION_NOT_WRITTEN
            elif channel_id in begun:
                self.report.channels[channel_id] = Outcome.DELETION_BEGUN
            else:
                self.report.channels[channel_id] = Outcome.DELETED

    # ---------- one channel ----------

    async def _save(self, channel: Channel, seen_at: datetime) -> Outcome | None:
        """Record that the channel is listed. Returns why it can't be read, or None if it can."""
        if channel.is_thread and channel.parent_id in self._not_saved:
            return Outcome.FAILED  # whether it was off the list meanwhile couldn't be noted
        listing = Listing(seen_at, itself=channel.id in self.listed)
        try:
            saved = await self._store(Archive.save_channel, channel, True, listing)
        except StoreError as exc:
            log.warning("channel %s can't be saved: %s", channel.id, exc)
            self._not_saved.add(channel.id)
            return Outcome.FAILED
        if saved is ChannelSaved.STORED:
            return None
        if saved is ChannelSaved.DELETED:
            return Outcome.DELETED
        self._not_saved.add(channel.id)
        if saved is ChannelSaved.TIME_NOT_LATER:
            self.report.steps_skipped.append(
                f"putting channel {channel.id} back: Discord's time isn't later than when it was"
                " last seen listed"
            )
        return Outcome.FAILED  # or storing the thread's channel failed, just before

    async def _channel(self, channel: Channel) -> Outcome:
        if channel.is_thread and channel.parent_id in self._deleted:
            return Outcome.DELETED
        try:
            await self._catch_up(channel.id)
            await self._go_back(channel.id)
            await self._catch_up(channel.id)  # posted meanwhile
            await self._missing_files(channel.id)
        except ChannelGoneError as gone:
            if not await self._certainly_deleted(channel.id, gone):
                return Outcome.UNREADABLE
            await self._mark_deleted(channel.id)
            return Outcome.DELETED  # settled at the end of the run
        except ChannelUnreadableError:
            log.warning("channel %s can't be read; nothing removed", channel.id)
            return Outcome.UNREADABLE
        except (
            RateLimitedError,
            SourceUnavailableError,
            StoreError,
            UnexpectedDataError,
            TooManyMalformedError,
        ) as exc:
            log.warning("channel %s stopped for now: %s", channel.id, exc)
            return Outcome.FAILED
        return Outcome.FINISHED

    async def _go_back(self, channel_id: int) -> None:
        """From the oldest message seen to the channel's first."""
        cursor = await self._store(Archive.cursor, channel_id)
        while not cursor.backfill_done:
            page, read_at = await self._read_page(
                self.source.history_before, channel_id, cursor.oldest
            )
            if not page:
                await self._store(Archive.advance_cursor, channel_id, None, None, True)
                return
            refused, understood = await self._page(channel_id, page, read_at)
            ids = [m.id for m in page]
            # The first page also says where catching up starts.
            newest = max(ids) if cursor.oldest is None else None
            cursor = await self._store(
                Archive.advance_cursor,
                channel_id,
                min(ids),
                newest,
                False,
                refused,
                understood,
                read_at,
            )

    async def _catch_up(self, channel_id: int) -> None:
        """From the newest message seen to the channel's last. Before the first page there is
        nothing to catch up with; a channel that was finished while empty is read from its start."""
        cursor = await self._store(Archive.cursor, channel_id)
        if cursor.newest is None and not cursor.backfill_done:
            return
        after = cursor.newest or 0
        while True:
            page, read_at = await self._read_page(self.source.history_after, channel_id, after)
            if not page:
                return
            refused, understood = await self._page(channel_id, page, read_at)
            after = max(m.id for m in page)
            await self._store(
                Archive.advance_cursor, channel_id, None, after, False, refused, understood, read_at
            )

    async def _read_page(
        self, history: Callable[[int, T], Awaitable[Page]], channel_id: int, at: T
    ) -> tuple[Page, datetime]:
        """Every page that is stored comes from here. Empty: certainly the end. A blank message in
        it: certainly blank, because the intent was there before and after this page was read. With
        too many malformed messages it isn't given out, so the cursor never passes it.

        Also returns the store's time from before Discord was asked."""
        read_at = await self._store(Archive.now)
        page = await self._readable_page(history, channel_id, at)
        if _any_blank(page):
            self.report.pages_read_twice += 1
            await self._need_content()
            page = await self._readable_page(history, channel_id, at)
            if _any_blank(page):
                await self._need_content()
        malformed = [m for m in page if isinstance(m, Malformed)]
        longest = 0
        for one in page:
            row = self._malformed_in_a_row + 1 if isinstance(one, Malformed) else 0
            self._malformed_in_a_row, longest = row, max(longest, row)
        if max(len(malformed), longest) > MAX_MALFORMED:
            for message in malformed:
                self._not_understood(channel_id, message)
            # Reading stops here, but a stored one among them has a newer version all the same.
            ids = [m.id for m in malformed]
            await self._store(Archive.note_refused, channel_id, ids, [], None, passed=False)
            raise TooManyMalformedError(channel_id, len(malformed))
        return page, read_at

    def _refused(self, channel_id: int) -> None:
        refused = self.report.messages_refused
        refused[channel_id] = refused.get(channel_id, 0) + 1

    def _not_understood(self, channel_id: int, message: Malformed) -> None:
        log.warning("message %s can't be understood: %s", message.id, message.problem)
        self._refused(channel_id)

    async def _need_content(self) -> None:
        if not await self._ask(self.source.has_message_content):
            raise NoContentError

    async def _readable_page(
        self, history: Callable[[int, T], Awaitable[Page]], channel_id: int, at: T
    ) -> Page:
        """If the page is empty, make sure the history can be read, then ask for it again: the
        permission may have been missing for the first answer and be back by now."""
        page = await self._ask(history, channel_id, at)
        if page:
            return page
        if not await self._ask(self.source.can_read_history, channel_id):
            raise ChannelUnreadableError(channel_id)
        return await self._ask(history, channel_id, at)

    async def _page(
        self, channel_id: int, page: Page, read_at: datetime
    ) -> tuple[list[int], list[int]]:
        """Store a page from :meth:`_read_page`. All of its messages first, then its files: a
        page gets older with every file, and what is deleted meanwhile should already be there to be
        removed.

        Returns the IDs that couldn't be stored, and those that were read properly. The caller hands
        both to the store in the step that moves past this page."""
        new, refused = [], []
        for message in page:
            if isinstance(message, Malformed):
                self._not_understood(channel_id, message)
                refused.append(message.id)
                continue
            self.report.unknown_fields.update(message.unknown_fields)
            try:
                stored = await self._store(
                    Archive.save_message, message, "backfill", None, True, read_at
                )
            except (StoreError, CryptoError) as exc:
                if isinstance(exc, StoreError) and not exc.refused:
                    raise
                # It would fail in every run (values the database refuses, or a damaged key of this
                # member): go on without it, and say so.
                log.warning("message %s can't be stored: %s", message.id, _said(exc))
                self._refused(channel_id)
                refused.append(message.id)
                continue
            await self._profile(message, stored)
            if stored:
                new.append(message)
        for message in new:
            for attachment in message.attachments:
                await self._file(message, attachment)
        return refused, [m.id for m in page if m.id not in refused]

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
        try:
            if await self._store(Archive.read_profile, author.id) != author.profile():
                await self._store(Archive.save_profile, author)
        except CryptoError:  # a damaged key or profile; the messages may still be fine
            self.report.steps_skipped.append(f"a profile in channel {message.channel_id}")

    # ---------- gaps the operator asked for ----------

    async def _asked_for(self, chosen: Sequence[Channel]) -> None:
        """Read what was passed over, where the operator wants it. The cursors have nothing to do
        with it. A gap goes only when its channel and every thread it covers were read through: the
        ones known to be public, because a private thread is captured only by its own ID."""
        gaps = [
            g for g in await self._try_to_store("gaps asked for", Archive.gaps) or () if g.asked
        ]
        if not gaps:
            return
        stored = await self._try_to_store("gaps asked for", Archive.stored_channels) or []
        for gap in gaps:
            covered = {gap.channel_id} | {
                c.id
                for c in stored
                if c.is_thread and c.parent_id == gap.channel_id and c.private is False
            }
            readable = {c.id for c in chosen if self.report.channels.get(c.id) is Outcome.FINISHED}
            done = [await self._read_gap(c, gap) for c in sorted(covered & readable)]
            if covered <= readable and all(done):
                await self._try_to_store("a gap asked for", Archive.gap_was_read, gap)

    async def _read_gap(self, channel_id: int, gap: Gap) -> bool:
        # The gap's last millisecond belongs to it.
        after, last = snowflake_at(gap.start), snowflake_at(gap.end + timedelta(milliseconds=1))
        try:
            while True:
                page, read_at = await self._read_page(self.source.history_after, channel_id, after)
                inside = [m for m in page if m.id <= last]
                refused, understood = await self._page(channel_id, inside, read_at)
                await self._store(Archive.note_refused, channel_id, refused, understood, read_at)
                if len(inside) < len(page) or not page:
                    return True
                after = max(m.id for m in page)
        except NoContentError:
            raise
        except (SourceError, StoreError) as exc:
            log.warning("a gap in channel %s wasn't read: %s", channel_id, exc)
            return False

    # ---------- files ----------

    async def _file(self, message: Message, attachment: Attachment) -> None:
        """Fetch and store one file. The message is stored first, so a large file never holds it.
        What goes wrong here concerns this file only; the store notes when to ask for it again."""
        cap = await self._store(lambda archive: archive.policy.max_attachment_bytes)
        if attachment.size is not None and attachment.size > cap:
            return  # noted when the message was stored
        if await self._store(Archive.is_excluded, message.author.id):
            return  # opted out or erased since; don't even ask for it
        problem = await self._fetch_and_attach(message, attachment, cap)
        if problem is not None:
            log.info("file %s isn't stored: %s", attachment.id, problem.value)
            await self._store(Archive.file_failed, attachment.id, problem)

    async def _fetch_and_attach(
        self, message: Message, attachment: Attachment, cap: int
    ) -> FileProblem | None:
        fetch = self.source.fetch_attachment
        try:
            try:
                data = await self._asked(FILE_TRIES, fetch, attachment, cap)
            except (AttachmentLinkExpiredError, AttachmentGoneError):
                # Never asking again is final, so the message decides, not one answer about a file.
                fresh = await self._file_now(message.channel_id, message.id, attachment.id)
                if isinstance(fresh, FileProblem):
                    return fresh
                data = await self._asked(FILE_TRIES, fetch, fresh, cap)
        except AttachmentTooLargeError:
            return FileProblem.TOO_LARGE
        except (AttachmentGoneError, AttachmentLinkExpiredError, SourceUnavailableError):
            return FileProblem.UNAVAILABLE
        if attachment.size is not None and len(data) != attachment.size:
            return FileProblem.WRONG_SIZE
        try:
            await self._store(Archive.attach_file, message.id, attachment.id, data)
        except (ConnectionLostError, CommitUnknownError):
            raise
        except (StoreError, CryptoError):
            return FileProblem.NOT_STORED
        return None

    async def _missing_files(self, channel_id: int) -> None:
        """Files from earlier runs that are due: never fetched, or failed a while ago."""
        after = 0
        while missing := await self._store(Archive.files_missing, channel_id, after):
            for message_id, attachment_id in missing:
                after = attachment_id
                author = await self._store(Archive.author_of, message_id)
                if author is None or await self._store(Archive.is_excluded, author):
                    continue  # not asked for while they are opted out, and not a failed try
                message = await self._read_again(channel_id, message_id)
                found = _file_in(message, attachment_id)
                if message is None or isinstance(found, FileProblem):
                    problem = found if isinstance(found, FileProblem) else FileProblem.UNAVAILABLE
                    await self._store(Archive.file_failed, attachment_id, problem)
                else:
                    await self._file(message, found)

    async def _file_now(
        self, channel_id: int, message_id: int, attachment_id: int
    ) -> Attachment | FileProblem:
        return _file_in(await self._read_again(channel_id, message_id), attachment_id)

    async def _read_again(self, channel_id: int, message_id: int) -> Message | None:
        page = await self._ask(self.source.history_before, channel_id, message_id + 1, 1)
        found = page[0] if page else None
        if isinstance(found, Malformed) and found.id == message_id:
            self._not_understood(channel_id, found)
            await self._store(Archive.note_refused, channel_id, [message_id], [])
        return found if isinstance(found, Message) and found.id == message_id else None

    # ---------- deletions ----------

    async def _look_for_deleted(self, channel: StoredChannel) -> None:
        """The source doesn't list a stored channel. Remove it only if that means deleted; if not,
        see that it is off the list when the admin took it off."""
        try:
            await self._ask(self.source.history_before, channel.id, None, 1)
        except ChannelGoneError as gone:
            if await self._certainly_deleted(channel.id, gone):
                await self._mark_deleted(channel.id)
                return
        except (
            ChannelUnreadableError,
            RateLimitedError,
            SourceUnavailableError,
            UnexpectedDataError,
        ):
            log.warning("stored channel %s isn't listed any more; nothing removed", channel.id)
        if channel.listed and not is_listed(channel, frozenset(self.listed)):
            await self._try_to_store(f"unlisting {channel.id}", Archive.unlist, channel.id)

    async def _certainly_deleted(self, channel_id: int, gone: ChannelGoneError) -> bool:
        """Removing a channel can't be undone, so one answer isn't enough: it must be about this
        channel, and a fresh list of channels must not have it either."""
        if gone.channel_id != channel_id:
            log.warning("asked about channel %s, answered about another", channel_id)
            return False
        try:
            now = await self._ask(self.source.channels)
            listed = channel_id in {c.id for c in now.channels} | {c.id for c in now.malformed}
            self._note_nameless(now)
        except SourceError as exc:
            log.warning("can't confirm that channel %s was deleted: %s", channel_id, exc)
            return False
        if listed:
            log.warning("channel %s is said to be gone, but it is still listed", channel_id)
        # The entry without an ID could be this very channel.
        return not listed and not self._nameless

    async def _mark_deleted(self, channel_id: int, tries: int = MARK_TRIES) -> None:
        """Remove a deleted channel. A write in flight (a large file, say) can hold it off for a
        while. If it takes too long, or can't work at all, the channel is noted for one more try at
        the end of the run."""
        self._deleted.add(channel_id)
        try:
            await self._stored(tries, Archive.redact_channel, channel_id)
        except StoreError as exc:
            log.error("channel %s was deleted, but not from the store: %s", channel_id, exc)
            self._not_written.append(channel_id)

    # ---------- asking and storing, with patience ----------

    async def _ask(
        self, request: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Ask the source; wait out rate limits, and retry what is temporary."""
        return await self._asked(MAX_TRIES, request, *args, **kwargs)

    async def _asked(
        self,
        tries: int,
        request: Callable[P, Awaitable[T]],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        failures = 0
        while True:
            try:
                return await request(*args, **kwargs)
            except RateLimitedError as limit:  # as often as it says; it is not a failure
                await self._sleep(limit.retry_after)
            except SourceUnavailableError:
                failures += 1
                if failures == tries:
                    raise
                await self._sleep(_wait(failures))

    async def _ready(self) -> Archive:
        if self._archive is None or self._archive.conn.closed:
            self._archive = None
            try:
                self._archive = await asyncio.to_thread(self._open_archive)
            except psycopg.Error as exc:  # its text names the host and the user
                raise StoreError.of(exc) from None
            await self._claim(self._archive)
        return self._archive

    async def _claim(self, archive: Archive) -> None:
        """One run at a time: two could each move the cursor past what the other hasn't stored.
        Worth waiting for: the server may not have noticed yet that the last one is gone."""
        try:
            await asyncio.to_thread(archive.claim_reading)
        except StoreError:
            archive.conn.close()
            self._archive = None
            raise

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
        step: str,
        call: Callable[Concatenate[Archive, P], T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T | None:
        """For what the run can go on without: a failure is logged, and the next run tries again."""
        try:
            return await self._store(call, *args, **kwargs)
        except (StoreError, CryptoError) as exc:
            log.warning("%s skipped: %s", step, _said(exc))
            self.report.steps_skipped.append(step)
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


class ClocksDisagreeError(SourceError):
    def __init__(self) -> None:
        super().__init__(
            "Discord's time and this machine's clock are more than an hour apart; nothing was read."
            " Check this machine's clock."
        )


class TooManyMalformedError(SourceError):
    def __init__(self, channel_id: int, how_many: int) -> None:
        super().__init__(
            f"channel {channel_id}: too many messages in a row, or on one page, make no sense"
            f" ({how_many} on this page)"
        )


class NoContentError(SourceError):
    """Reading on would store empty messages, and take every file for deleted."""

    def __init__(self) -> None:
        super().__init__("the bot lacks the message content intent; nothing is read without it")


def _any_blank(page: Page) -> bool:
    return any(isinstance(m, Message) and m.is_blank for m in page)


def _file_in(message: Message | None, attachment_id: int) -> Attachment | FileProblem:
    """The file as its message has it now. It was deleted only if the message is there, with
    content, and doesn't have it any more."""
    if message is None or message.is_blank:
        return FileProblem.UNAVAILABLE
    found = [a for a in message.attachments if a.id == attachment_id]
    return found[0] if found else FileProblem.DELETED


def _said(exc: Exception) -> str:
    """What may be said about an error. The source's and the store's own errors hold only numbers
    and IDs; of any other only the type, because its text could be anything."""
    return str(exc) if isinstance(exc, SourceError | StoreError) else type(exc).__name__


def _wait(failures: int) -> float:
    return min(MAX_WAIT, 2.0 ** min(failures - 1, 30))
