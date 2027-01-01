"""What every reader of Discord's history needs: patience with Discord and with the store, pages
that can be believed, storing them with their files, and certainty before a channel counts as
deleted.

:mod:`icearchive.capture.backfill` reads what the archive doesn't have yet.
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

from icearchive.capture.channels import is_listed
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
)
from icearchive.crypto import CryptoError
from icearchive.model import Attachment, Message
from icearchive.store.archive import (
    Archive,
    CommitUnknownError,
    ConnectionLostError,
    Edge,
    FileProblem,
    Gap,
    StoreError,
    Stretch,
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
    # A check only: compared to the end, but more messages than the backfill would pass were in a
    # shape nobody understands. The report names how many; stored ones among them aren't shown.
    NOT_UNDERSTOOD = "not understood"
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
    # Channel → how many messages a check found deleted on Discord, and removed.
    messages_deleted: dict[int, int] = field(default_factory=dict)
    # Messages a page left out although they are there. Each was asked for on its own.
    holes: int = 0
    # Pages that were read again because a message in them was blank; three more requests each.
    pages_read_twice: int = 0
    # Not read, because the channel was off the list then (Discord's time). The operator can ask for
    # it to be read after all; until then every report names it.
    passed_over: list[Gap] = field(default_factory=list)
    ended_early: str | None = None  # why the run stopped before it was done


class Reader:
    """``open_archive`` makes an :class:`Archive` on a new connection. A reader keeps one for the
    run and asks for another when it breaks. Only one can read into a store at a time."""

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
        # Per channel, in this run. The stored place to go on from can be further back.
        self._read_up_to: dict[int, int] = {}
        self._not_saved: set[int] = set()  # channels whose row couldn't be written in this run

    async def run(self) -> Report:
        """Always returns the report, which says how far it came and why it ended early."""
        try:
            await self._note_gap()
            # Before anything else is written, whatever kind of reader this is. A backup of the keys
            # can bring back one from before somebody left and returned. Whatever were sealed with
            # it would keep it, and older backups of the archive would stay readable. If this
            # fails, the run ends here.
            await self._store(Archive.remove_who_left)
            await self._run()
        except Exception as exc:
            self.report.ended_early = _said(exc)
            log.error("the run ended early: %s", self.report.ended_early)
        finally:
            self.report.deletions_not_written = tuple(self._not_written)
            if self._archive is not None:
                self._archive.forget_cached_keys()
                with suppress(StoreError):  # so the next run needn't wait for the server to notice
                    self._archive.release_reading()
                self._archive.conn.close()
        return self.report

    async def _note_gap(self) -> None:
        """The very first step, for whoever can have missed something. Only channels and a time."""

    async def _run(self) -> None:
        raise NotImplementedError

    async def _take_off_the_list(self) -> None:
        """Channels that the admin took off."""
        for channel in await self._try_to_store("unlisting", Archive.stored_channels) or ():
            if channel.listed and not is_listed(channel, frozenset(self.listed)):
                await self._try_to_store(f"unlisting {channel.id}", Archive.unlist, channel.id)

    async def _name_refused(self) -> None:
        """Every report names what isn't stored, or not shown, because nobody understands it."""
        self.report.messages_not_stored = (
            await self._try_to_store("refused messages", Archive.refused_messages) or {}
        )
        self.report.messages_outdated = (
            await self._try_to_store("outdated messages", Archive.outdated_messages) or {}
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

    def _note_nameless(self, listing: ChannelList) -> None:
        if listing.nameless and not self._nameless:
            self._nameless = True
            log.warning("the list of channels has an entry without an ID")
            self.report.steps_skipped.append(
                "finding deleted channels: the list of channels has an entry without an ID"
            )

    # ---------- reading ----------

    async def _read_page(
        self,
        history: Callable[[int, T], Awaitable[Page]],
        channel_id: int,
        at: T,
        stop_at_malformed: bool = True,
    ) -> tuple[Page, datetime]:
        """Every page that is stored comes from here. Empty: certainly the end. A blank message in
        it: certainly blank, because the intent was there before and after this page was read. With
        too many malformed messages it isn't given out, so the cursor never passes it.
        ``stop_at_malformed``: False for a check, which moves no cursor and wants the IDs.

        Also returns the store's time from before Discord was asked."""
        read_at = await self._store(Archive.now)
        page = await self._readable_page(history, channel_id, at)
        if _any_blank(page):
            self.report.pages_read_twice += 1
            await self._need_content()
            page = await self._readable_page(history, channel_id, at)
            if _any_blank(page):
                await self._need_content()
        if not stop_at_malformed:
            return page, read_at
        malformed = [m for m in page if isinstance(m, Malformed)]
        # One that was noted before may have been passed by an earlier run, but isn't a place to go
        # on from, so it comes again. In a row across channels it says nothing new.
        known = await self._store(Archive.refused_messages) if malformed else {}
        news = [m for m in page if m.id not in known.get(channel_id, ())]
        longest = 0
        for one in news:
            row = self._malformed_in_a_row + 1 if isinstance(one, Malformed) else 0
            self._malformed_in_a_row, longest = row, max(longest, row)
        if max(len(malformed), longest) > MAX_MALFORMED:
            for message in malformed:
                self._not_understood(channel_id, message)
            # Reading stops here, but a stored one among them has a newer version all the same.
            ids = [m.id for m in malformed]
            await self._store(Archive.note_refused, channel_id, ids, [], read_at, passed=False)
            raise TooManyMalformedError(channel_id, len(malformed))
        return page, read_at

    def _refused(self, channel_id: int) -> None:
        refused = self.report.messages_refused
        refused[channel_id] = refused.get(channel_id, 0) + 1

    def _not_understood(self, channel_id: int, message: Malformed) -> None:
        log.warning("a message in channel %s can't be understood: %s", channel_id, message.problem)
        log.debug("that was message %s", message.id)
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
                log.warning("a message in channel %s can't be stored: %s", channel_id, _said(exc))
                log.debug("that was message %s", message.id)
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
            log.info("a file in channel %s isn't stored: %s", message.channel_id, problem.value)
            log.debug("that was file %s of message %s", attachment.id, message.id)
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
        read_at = await self._store(Archive.now)
        page = await self._ask(self.source.history_before, channel_id, message_id + 1, 1)
        found = page[0] if page else None
        if isinstance(found, Malformed) and found.id == message_id:
            self._not_understood(channel_id, found)
            await self._store(Archive.note_refused, channel_id, [message_id], [], read_at)
        return found if isinstance(found, Message) and found.id == message_id else None

    # ---------- deletions ----------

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


def stretch(page: Page, edge: Edge, read_at: datetime, first_time: bool = False) -> Stretch:
    """A page that was read backwards, for the store to settle the placeholders in it."""
    return Stretch(
        messages=[m for m in page if isinstance(m, Message)],
        unclear=[m.id for m in page if isinstance(m, Malformed)],
        edge=edge,
        low=min((m.id for m in page), default=0),
        read_at=read_at,
        first_time=first_time,
    )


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
