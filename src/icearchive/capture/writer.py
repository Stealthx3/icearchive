"""The writer: writes live events to the store, one at a time, in the order they came
(``docs/design/live-capture.md``, sections 1, 4 and 11).

It never asks Discord anything and never moves a cursor. What it can't settle itself it leaves to
the reader: a message to ask for, a channel list to read again, channels to catch up.

**What goes wrong is one of three things:**

* the database: nothing can be written. The event stays in hand, and everything waits;
* bad luck, such as a lock that isn't free: a few more tries;
* this one event: its number is noted, so that Discord is asked for the message, and the next one
  follows. A **deletion** is never given up: it is tried again until it is written.

Which one it is can't be listed completely. So if the number can't be noted either, it is the
database. And if :data:`IN_A_ROW` events fail one after the other, it is none of them: the writer
stands still. That ends when the event in hand can be written, or when it has waited for an hour and
its text is dropped; after that, nothing stands still again until a message was stored.

**And it may hang.** A thread can't be ended from outside, but it ends when its connection is cut.
:meth:`Writer.run` does that when a text has waited for too long, or at a stop.

No event's content is in any message, log or traceback from here: an error is named by its kind.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

import psycopg

from icearchive.capture.source import (
    Event,
    Gap,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    NotUnderstood,
)
from icearchive.capture.waiting import (
    AT_ONCE,
    MAX_AGE,
    MAX_NUMBERS,
    Changed,
    Deleted,
    Entry,
    Lost,
    Numbers,
    Task,
    Waiting,
    boot_time,
)
from icearchive.model import Message
from icearchive.store.archive import (
    Archive,
    Cause,
    ChannelNotStoredError,
    CommitUnknownError,
    ConnectionLostError,
    RightsNotReadyError,
    StoreError,
)
from icearchive.store.checks import Checks

log = logging.getLogger(__name__)

IN_A_ROW = 5  # so many failed events are no coincidence; an assumption
TRIES = 3  # for a lock that isn't free
MAX_WAIT = 60.0  # seconds between two tries
SILENCE = 300.0  # seconds without Discord or the database, after which every channel owes a check
STOPPING = 5.0  # seconds for what is in hand at a stop, and again for what is left
WATCH = 1.0  # seconds between two looks at a step that takes long
# Classes of SQLSTATE that say something about the database, not about the values: no such schema or
# table, no permission, read-only, disk full, too many connections, stopping, broken files.
_DATABASE = ("08", "25", "28", "3D", "3F", "42", "53", "55", "57", "58", "F0", "XX")


T = TypeVar("T")
Conn = psycopg.Connection[tuple[Any, ...]]


class Fault(Enum):
    DATABASE = "the database"
    LUCK = "bad luck"
    EVENT = "this event"


def fault(exc: Exception) -> Fault:
    if isinstance(exc, ConnectionLostError | CommitUnknownError | RightsNotReadyError):
        return Fault.DATABASE
    if isinstance(exc, StoreError):
        if exc.retryable:
            return Fault.LUCK
        if (exc.sqlstate or "").startswith(_DATABASE):
            return Fault.DATABASE
    return Fault.EVENT


def _said(exc: Exception) -> str:
    """Only the store's own errors hold nothing but codes. Any other text could be a member's."""
    return str(exc) if isinstance(exc, StoreError) else type(exc).__name__


@dataclass
class ForReader:
    """What the reader has to do because of events. A crash may forget it: every start reads the
    list and owes every check."""

    ask: bool = False  # messages were noted: ``Checks.to_ask``
    relist: bool = False  # an event from a channel the store doesn't know
    catch_up: bool = False  # events were lost; the checks are owed already


@dataclass(frozen=True)
class State:
    """For ``status``."""

    waiting: int
    oldest: float | None  # seconds the oldest event has waited
    texts_dropped: int
    numbers_dropped: int  # more than that were changed or deleted, and only the check finds them
    standing_still: float | None  # seconds, if too many events failed in a row
    failing: float | None  # seconds since an event failed, if no message was stored since
    failed: int  # events since then; also those after a standstill
    database_gone: float | None  # seconds
    deletions_to_retry: int


class Writer:
    """``connect`` opens a connection of its own (:func:`icearchive.store.connect.connect`), and
    ``archive`` makes an :class:`Archive` on it.

    :meth:`put` and :meth:`heard` are for the connection to Discord. :meth:`step` does one thing and
    never raises; :meth:`run` calls it in a thread until :meth:`stop`."""

    def __init__(
        self,
        connect: Callable[[], Conn],
        archive: Callable[[Conn], Archive],
        waiting: Waiting | None = None,
        clock: Callable[[], float] = boot_time,
    ) -> None:
        self.waiting = Waiting(clock) if waiting is None else waiting
        self.for_reader = ForReader()
        self._connect = connect
        self._make_archive = archive
        self._clock = clock
        self._archive: Archive | None = None
        self._line: socket.socket | None = None  # its connection, to cut it from outside
        self._owe = False  # every channel, before anything else is written
        self._heard = clock()
        self._silence_counted = False
        self._gone_since: float | None = None
        self._gone_counted = False
        self._waiting_noted = False
        self._standing: tuple[float, Entry] | None = None
        self._may_stand = True
        self._in_a_row = 0
        self._failing_since: float | None = None
        self._failed_since = 0
        self._tries = 0  # of what is in hand
        self._retry = Numbers(2)  # deletions that failed: message, channel
        self._retry_at = 0.0
        self._profiled: set[int] = set()
        self._forget_at = clock() + MAX_AGE
        self._left: deque[int] = deque()  # members who left, for the next step
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()

    # ---------- for the connection ----------

    def put(self, event: Event) -> None:
        self.waiting.put(event)
        self._wake.set()

    def heard(self) -> None:
        """Any sign of life from Discord, the connection's own heartbeat included."""
        now = self._clock()
        if now - self._heard > SILENCE:
            # Also if it was counted when it began: a check may have come to its end meanwhile.
            self._owe = True
            self._wake.set()
        self._heard = now
        self._silence_counted = False

    def forget(self, author_id: int) -> None:
        """A member left the archive (``Archive.opt_out`` is through). The next step, a minute from
        now at most, forgets their ID and key. If another program did it, they go within the
        hour."""
        self._left.append(author_id)
        self._wake.set()

    # ---------- running ----------

    async def run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            wait = await self._watched(self.step)
            if wait > 0 and not self._stop.is_set():
                # After a failed try, something new changes nothing.
                alarm = self._wake if self._idle else self._stop
                with suppress(TimeoutError):
                    await asyncio.wait_for(alarm.wait(), wait)
        await self._watched(self._finish)

    async def _watched(self, work: Callable[[], T]) -> T:
        """Do it in a thread, and cut the connection if it hangs on a text that has waited for too
        long, or for :data:`STOPPING` seconds at a stop."""
        thread = asyncio.ensure_future(asyncio.to_thread(work))
        overdue, stopping = False, 0.0
        while not (await asyncio.wait({thread}, timeout=WATCH))[0]:
            overdue |= self.waiting.expire()
            stopping += WATCH if self._stop.is_set() else 0.0
            line = self._line
            if line is not None and (overdue or stopping > STOPPING):
                with suppress(OSError):  # closed meanwhile
                    line.shutdown(socket.SHUT_RDWR)
        return thread.result()

    def stop(self) -> None:
        """Write what is left of the events that wait, for a few seconds at most. What isn't written
        then is found by the next start, which owes every check."""
        self._stop.set()
        self._wake.set()

    def _finish(self) -> None:
        self.waiting.drop_texts()
        end = self._clock() + STOPPING
        self._retry_at = 0.0
        while (len(self.waiting) or self._owe or self._retry) and self._clock() < end:
            if self.step() > 0:
                break  # the database is gone, or a deletion fails again
        if left := len(self.waiting) + len(self._retry):
            log.warning("stopped with %s numbers not written; the next start checks", left)
        if self._archive is not None:
            self._archive.forget_cached_keys()
            self._hang_up(self._archive.conn)

    @property
    def _idle(self) -> bool:
        return self._gone_since is None and self._standing is None and self._tries == 0

    def state(self) -> State:
        now = self._clock()
        return State(
            waiting=len(self.waiting),
            oldest=self.waiting.oldest(),
            texts_dropped=self.waiting.texts_dropped,
            numbers_dropped=self.waiting.numbers_dropped,
            standing_still=None if self._standing is None else now - self._standing[0],
            failing=None if self._failing_since is None else now - self._failing_since,
            failed=self._failed_since,
            database_gone=None if self._gone_since is None else now - self._gone_since,
            deletions_to_retry=len(self._retry),
        )

    def markers_may_end(self) -> bool:
        """For ``Archive.expire_early``: no text waits that could be older than a marker."""
        return not self.waiting.too_old()

    # ---------- one thing at a time ----------

    def step(self) -> float:
        """Do the next thing; return how many seconds to wait before the one after it."""
        try:
            return self._step()
        except Exception as exc:  # a mistake in here; it mustn't end the writer, nor be quoted
            return self._database_is_gone(exc)

    def _step(self) -> float:
        now = self._clock()
        self._forget_members(now)
        if now - self._heard > SILENCE and not self._silence_counted:
            self._owe = self._silence_counted = True
        if (
            self._gone_since is not None
            and now - self._gone_since > SILENCE
            and not self._gone_counted
        ):
            self._owe = self._gone_counted = True
        task = self.waiting.next()
        if self._standing is not None and not self.waiting.holds(self._standing[1]):
            log.warning("the writer goes on; the texts that waited too long were dropped")
            self._standing, self._in_a_row = None, 0
            self._tries = 0
        retry = bool(self._retry) and now >= self._retry_at
        if task is None and not self._owe and not retry:
            return min(MAX_WAIT, max(0.1, self._retry_at - now)) if self._retry else MAX_WAIT
        try:
            archive = self._ready()
            self._note_what_is_owed(archive)
        except Exception as exc:
            return self._database_is_gone(exc)
        if retry:
            self._retry_deletions(archive)
        if task is None:
            self._database_is_back()
            return 0.0
        try:
            stored = self._write(archive, task)
        except Exception as exc:
            return self._failed(archive, task, exc)
        self._written(task, stored)
        return 0.0

    def _forget_members(self, now: float) -> None:
        while self._left:
            author_id = self._left.popleft()
            self.waiting.forget_member(author_id)
            self._profiled.discard(author_id)
            if self._archive is not None:
                self._archive.forget_cached_keys(author_id)
        if now >= self._forget_at:
            self._profiled.clear()
            if self._archive is not None:
                self._archive.forget_cached_keys()
            self._forget_at = now + MAX_AGE

    def _ready(self) -> Archive:
        if self._archive is None or self._archive.conn.closed:
            if self._archive is not None:
                self._hang_up(self._archive.conn)
            try:
                conn = self._connect()
            except psycopg.Error as exc:  # its text names the host and the user
                raise StoreError.of(exc) from None
            try:
                # A handle of our own: the connection's could be closed while another thread uses
                # it, and its number be somebody else's by then.
                self._line = socket.socket(fileno=os.dup(conn.fileno()))
                archive = self._make_archive(conn)
                self._note_what_is_owed(archive)
                # Before anything else is written: see ``Reader.run``. Also on every new connection,
                # because a database that was gone may have been restored.
                try:
                    archive.remove_who_left()
                except Exception:
                    # What waits is known only here, and the program may stop before this works.
                    if not self._waiting_noted:
                        self._owe_all(archive)
                        self._waiting_noted = True
                    raise
            except BaseException:
                self._hang_up(conn)
                raise
            self._archive = archive
        return self._archive

    def _hang_up(self, conn: Conn) -> None:
        self._archive = None
        with suppress(Exception):
            conn.close()
        if self._line is not None:
            self._line.close()
            self._line = None

    def _database_is_gone(self, exc: Exception) -> float:
        if self._gone_since is None:
            self._gone_since = self._clock()
            log.error("events can't be written for now: %s", _said(exc))
        self._tries += 1
        return min(MAX_WAIT, 2.0 ** min(self._tries - 1, 30))

    def _database_is_back(self) -> None:
        if self._gone_since is not None:
            self._gone_since, self._gone_counted, self._waiting_noted = None, False, False
            log.warning("events are written again")
        self._tries = 0

    def _written(self, task: Task, stored: bool) -> None:
        self.waiting.done(task)
        self._database_is_back()
        if isinstance(task, Entry):
            self._standing, self._in_a_row = None, 0
        if stored:  # nothing else says that messages can be written again
            self._may_stand = True
            self._failing_since, self._failed_since = None, 0

    def _failed(self, archive: Archive, task: Task, exc: Exception) -> float:
        kind = fault(exc)
        if kind is Fault.LUCK and self._tries + 1 < TRIES:
            self._tries += 1
            return 1.0
        if kind is Fault.DATABASE or isinstance(task, Lost):
            return self._database_is_gone(exc)
        if isinstance(task, Deleted | Changed):
            return self._one_by_one(archive, task)
        if self._standing is not None or (self._may_stand and self._in_a_row + 1 >= IN_A_ROW):
            return self._stand_still(task, exc)
        # Only the kind: an error's text or traceback could quote the message.
        log.warning("an event in %s can't be written: %s", _where(task.event), _said(exc))
        try:
            self._give_up(archive, task.event)
        except Exception as again:  # the number can't be noted either
            return self._database_is_gone(again)
        self.waiting.done(task)
        self._database_is_back()
        self._in_a_row += 1
        self._one_more_failed()
        return 0.0

    def _stand_still(self, entry: Entry, exc: Exception) -> float:
        if self._standing is None:
            self._standing = (self._clock(), entry)
            self._may_stand = False
            self._one_more_failed()
            self._tries = 0
            log.error("%s failed events in a row, so the writer waits: %s", IN_A_ROW, _said(exc))
        self._tries += 1
        return min(MAX_WAIT, 2.0 ** min(self._tries - 1, 30))

    def _one_more_failed(self) -> None:
        if self._failing_since is None:
            self._failing_since = self._clock()
        self._failed_since += 1

    # ---------- writing ----------

    def _write(self, archive: Archive, task: Task) -> bool:
        """Returns whether a message was stored."""
        if isinstance(task, Deleted):
            for mid, channel in task.rows:
                archive.delete_message(mid, channel)
        elif isinstance(task, Changed):
            self._note(archive, task.rows, Cause.DROPPED)
        elif isinstance(task, Lost):
            self._owe_all(archive)
        elif isinstance(task.event, MessageCreated | MessageEdited):
            return self._message(archive, task.event.message)
        else:
            self._event(archive, task.event)
        return False

    def _note_what_is_owed(self, archive: Archive) -> None:
        if self._owe:
            self._owe = False  # first: the connection's thread may set it again meanwhile
            try:
                self._owe_all(archive)
            except BaseException:
                self._owe = True
                raise

    def _owe_all(self, archive: Archive) -> None:
        """A channel with nothing in it owes no check, so catching up has to follow."""
        Checks(archive).owe()
        self.for_reader.catch_up = True

    def _event(self, archive: Archive, event: Event) -> None:
        if isinstance(event, MessagesDeleted):
            if len(event.message_ids) > AT_ONCE:
                self.waiting.only_numbers(event)
                return
            for mid in event.message_ids:
                archive.delete_message(mid, event.channel_id)
            if event.incomplete:
                self._unclear(archive, event.channel_id, [], more=True)
        elif isinstance(event, NotUnderstood):
            ids = event.message_ids
            for at in range(0, max(1, len(ids)), AT_ONCE):
                self._unclear(archive, event.channel_id, ids[at : at + AT_ONCE])
        elif isinstance(event, Gap):
            self._owe_all(archive)

    def _message(self, archive: Archive, message: Message) -> bool:
        try:
            stored = archive.save_message(message, "live")
        except ChannelNotStoredError:
            # The channel is saved first and then read, so this message isn't missed.
            self.for_reader.relist = True
            return False
        if not stored and message.is_blank:
            # Nobody knows whether its member left it blank, or the bot can't see the content.
            self._unclear(
                archive, message.channel_id, [message.id], authors={message.id: message.author.id}
            )
        elif stored:
            self._profile(archive, message)
        return stored

    def _profile(self, archive: Archive, message: Message) -> None:
        """The member's names, once an hour at most and only if they changed. The message is stored,
        so an error here costs no more than the names."""
        if message.author.id in self._profiled:
            return
        try:
            if archive.read_profile(message.author.id) != message.author.profile():
                archive.save_profile(message.author)
        except Exception as exc:
            log.warning("a member's names can't be stored: %s", _said(exc))
            if archive.conn.closed:
                raise
        self._profiled.add(message.author.id)

    def _unclear(
        self,
        archive: Archive,
        channel_id: int | None,
        message_ids: list[int] | tuple[int, ...],
        cause: Cause = Cause.NOT_UNDERSTOOD,
        more: bool = False,
        authors: dict[int, int] | None = None,
    ) -> None:
        if not Checks(archive).unclear(channel_id, message_ids, cause, more, authors):
            self.for_reader.relist = True
        self.for_reader.ask = True

    def _note(self, archive: Archive, rows: Sequence[tuple[int, ...]], cause: Cause) -> None:
        """Numbers of changed messages, by channel."""
        by_channel: dict[int, dict[int, int]] = {}
        for mid, channel, author in rows:
            by_channel.setdefault(channel, {})[mid] = author
        for channel, found in sorted(by_channel.items()):
            authors = {mid: author for mid, author in found.items() if author}
            self._unclear(archive, channel or None, sorted(found), cause, authors=authors)

    # ---------- what can't be written ----------

    def _give_up(self, archive: Archive, event: Event) -> None:
        """This event fails, the database doesn't."""
        if isinstance(event, MessagesDeleted):
            self.waiting.only_numbers(event)  # one by one, if it must be
        elif isinstance(event, MessageCreated | MessageEdited):
            m = event.message
            try:
                self._note(archive, [(m.id, m.channel_id, m.author.id)], Cause.NOT_WRITTEN)
            except StoreError as exc:
                if not exc.refused:
                    raise
                self._owe_all(archive)  # the number itself can't be one
        elif isinstance(event, NotUnderstood) and event.message_ids:
            self.waiting.only_numbers(event)
        else:
            self._event(archive, event)  # it names none, so all there is to do is that

    def _one_by_one(self, archive: Archive, task: Deleted | Changed) -> float:
        """One of them is bad, not all. Each is written by itself."""
        for row in task.rows:
            try:
                if isinstance(task, Deleted):
                    archive.delete_message(row[0], row[1])
                else:
                    self._note(archive, [row], Cause.DROPPED)
            except Exception as exc:
                if fault(exc) is Fault.DATABASE or isinstance(task, Changed):
                    return self._database_is_gone(exc)
                log.warning("a deletion in channel %s can't be written: %s", row[1], _said(exc))
                self._try_later(row)
        self.waiting.done(task)
        self._database_is_back()
        return 0.0

    def _try_later(self, row: tuple[int, ...]) -> None:
        if len(self._retry) >= MAX_NUMBERS:
            self._owe = True  # only the check finds it
            return
        if not self._retry:
            self._retry_at = self._clock() + MAX_WAIT
        self._retry.add(*row)

    def _retry_deletions(self, archive: Archive) -> None:
        """Also while other events go on. Nothing is lost by the wait: whatever version is stored
        meanwhile goes with the deletion."""
        rows = self._retry.first(AT_ONCE)
        failed = []
        for mid, channel in rows:
            try:
                archive.delete_message(mid, channel)
            except Exception:  # said already, when it failed the first time
                failed.append((mid, channel))
        for row in failed:  # behind the others, and before the old places go
            self._retry.add(*row)
        self._retry.forget(len(rows))
        self._retry_at = self._clock() + (MAX_WAIT if failed else 0.0)


def _where(event: Event) -> str:
    channel = (
        event.message.channel_id
        if isinstance(event, MessageCreated | MessageEdited)
        else getattr(event, "channel_id", None)
    )
    return f"channel {channel}" if channel else "an unknown channel"
