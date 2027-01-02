"""What waits to be written: events in their order, and what is left of them when too much waits.

An event holds what a member wrote. So no text waits longer than :data:`MAX_AGE`, and what waits is
bounded. Beyond either, **only the texts are dropped** (``docs/design/live-capture.md``, section 4).
What stays is the numbers of deleted messages, those of changed ones, and that something was lost.
They are written before any later event.

Events are put in by the connection to Discord, which must never wait, and taken out by the thread
that writes. Hence the lock; nothing under it asks a database or a network.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from icearchive.capture.source import (
    ChannelDeleted,
    Event,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    NotUnderstood,
)

MAX_EVENTS = 10_000  # an assumption. A deletion of many counts as many
MAX_BYTES = 64 * 1024 * 1024  # of text; an assumption
# Seconds; an assumption. A minute less than the hour that members are told, because a writer with
# nothing to do looks once a minute. Far below the life of an early marker (EARLY_KEPT).
MAX_AGE = 3540.0
MAX_NUMBERS = 1_000_000  # of deleted and changed messages together
AT_ONCE = 200  # numbers written in one go
_LARGEST = 2**63 - 1  # no ID is larger, and the database takes none that is
_OVERHEAD = 1024  # roughly what an event takes besides its text


def boot_time() -> float:
    """Seconds that also pass while the machine sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Numbers:
    """Rows of a message's number and what belongs to it, 8 bytes each. A million tuples would take
    more than 200 MB."""

    def __init__(self, width: int) -> None:
        self._columns = [array("Q") for _ in range(width)]
        self._done = 0  # rows at the front that were written

    def __len__(self) -> int:
        return len(self._columns[0]) - self._done

    def add(self, *row: int) -> None:
        for column, value in zip(self._columns, row, strict=True):
            column.append(value)

    def first(self, n: int) -> list[tuple[int, ...]]:
        end = self._done + n
        return list(zip(*(c[self._done : end] for c in self._columns), strict=True))

    def drop(self, column: int, value: int) -> None:
        """Forget every row with that value there. Not while the first ones are being written."""
        keep = [
            i for i in range(self._done, len(self._columns[0])) if self._columns[column][i] != value
        ]
        self._columns = [array("Q", (c[i] for i in keep)) for c in self._columns]
        self._done = 0

    def forget(self, n: int) -> None:
        """The first ``n`` are written. Meanwhile others may have been added behind them."""
        self._done += n
        if self._done * 2 >= len(self._columns[0]):
            for column in self._columns:
                del column[: self._done]
            self._done = 0


@dataclass(frozen=True)
class Entry:
    event: Event = field(repr=False)
    arrived: float
    weight: int  # how many messages it names, at least 1
    size: int


@dataclass(frozen=True)
class Deleted:
    """Messages of dropped events that are to be deleted: (message, channel)."""

    rows: Sequence[tuple[int, ...]]


@dataclass(frozen=True)
class Changed:
    """Messages to hide and to ask for: (message, channel, author). 0: the event didn't say."""

    rows: Sequence[tuple[int, ...]]


@dataclass(frozen=True)
class Lost:
    """Something was dropped that no number stands for. Counts as a ``Gap``."""


Task = Entry | Deleted | Changed | Lost


class Waiting:
    def __init__(
        self,
        clock: Callable[[], float] = boot_time,
        max_events: int = MAX_EVENTS,
        max_bytes: int = MAX_BYTES,
        max_age: float = MAX_AGE,
        max_numbers: int = MAX_NUMBERS,
        keep_bots: bool = False,
    ) -> None:
        self._clock = clock
        self._max = (max_events, max_bytes, max_age, max_numbers)
        self._keep_bots = keep_bots
        self._lock = threading.Lock()
        self._events: deque[Entry] = deque()
        self._weight = self._size = 0
        self._hand: Entry | None = None  # taken out, and not yet done
        self._deleted = Numbers(2)
        self._changed = Numbers(3)
        self._lost = False
        self._deleted_channels: set[int] = set()
        self.texts_dropped = 0  # since the start, for ``status``
        self.numbers_dropped = 0

    # ---------- from the connection ----------

    def put(self, event: Event) -> None:
        """Never waits, and never fails because too much is waiting."""
        if isinstance(event, ChannelDeleted):  # the reader confirms it; it has no place in the row
            with self._lock:
                self._deleted_channels.add(event.channel_id)
            return
        if isinstance(event, MessageCreated | MessageEdited) and self._unwanted(event):
            return
        entry = Entry(event, self._clock(), _weight(event), _size(event))
        with self._lock:
            self._events.append(entry)
            self._weight += entry.weight
            self._size += entry.size
            if self._weight > self._max[0] or self._size > self._max[1]:
                self._drop_texts()

    def _unwanted(self, event: MessageCreated | MessageEdited) -> bool:
        author = event.message.author
        return (author.is_bot or author.webhook) and not self._keep_bots

    # ---------- to the writer ----------

    def next(self) -> Task | None:
        """What to write now; the same again until it is :meth:`done`. An event in hand is dropped
        like the others when something has waited too long."""
        with self._lock:
            self._expire()
            # Deletions first: whatever else is known of those messages doesn't matter any more.
            if self._deleted:
                return Deleted(self._deleted.first(AT_ONCE))
            if self._changed:
                return Changed(self._changed.first(AT_ONCE))
            if self._lost:
                return Lost()
            if self._hand is None and self._events:
                self._hand = self._events.popleft()
                self._weight -= self._hand.weight
                self._size -= self._hand.size
            return self._hand

    def expire(self) -> bool:
        """Drop the texts if one has waited too long; also while something is being written. Returns
        whether the one in hand was dropped: then whoever writes it still holds it."""
        with self._lock:
            return self._expire()

    def _expire(self) -> bool:
        hand = self._hand
        oldest = hand or (self._events[0] if self._events else None)
        if oldest is None or self._clock() - oldest.arrived <= self._max[2]:
            return False
        if hand is not None:
            self._give_up(hand.event)
            self._hand = None
        self._drop_texts()
        return hand is not None

    def done(self, task: Task) -> None:
        with self._lock:
            if isinstance(task, Deleted):
                self._deleted.forget(len(task.rows))
            elif isinstance(task, Changed):
                self._changed.forget(len(task.rows))
            elif isinstance(task, Lost):
                self._lost = False
            elif self._hand is task:
                self._hand = None

    def only_numbers(self, event: MessagesDeleted | NotUnderstood) -> None:
        """Write this one like a dropped event: some numbers at a time, before the next event."""
        with self._lock:
            self._give_up(event)

    def holds(self, entry: Entry) -> bool:
        """Whether this is still in hand, and wasn't dropped."""
        with self._lock:
            return self._hand is entry

    def drop_texts(self) -> None:
        """For a stop: only numbers are written from now on. Not while something is written."""
        with self._lock:
            if self._hand is not None:
                self._give_up(self._hand.event)
                self._hand = None
            self._drop_texts()

    def forget_member(self, author_id: int) -> None:
        """They left. The numbers of their changed messages go; nothing would be noted for them.
        What they wrote keeps its turn: it is refused then, and leaves its placeholder."""
        with self._lock:
            self._changed.drop(2, author_id)

    def _drop_texts(self) -> None:
        for entry in self._events:
            self._give_up(entry.event)
        self._events.clear()
        self._weight = self._size = 0

    def _give_up(self, event: Event) -> None:
        """Keep the numbers only. Nothing is lost by that if the event held no more."""
        if isinstance(event, MessagesDeleted):
            for mid in event.message_ids:
                self._note(self._deleted, mid, event.channel_id)
            self._lost |= event.incomplete
            return
        if isinstance(event, NotUnderstood) and event.message_ids:
            for mid in event.message_ids:
                self._note(self._changed, mid, event.channel_id or 0, 0)
            return
        self._lost = True
        if isinstance(event, MessageCreated | MessageEdited):
            self.texts_dropped += 1
        if isinstance(event, MessageEdited):  # a new one comes back with catching up
            m = event.message
            self._note(self._changed, m.id, m.channel_id, m.author.id)

    def _note(self, numbers: Numbers, *row: int) -> None:
        if not all(0 <= number <= _LARGEST for number in row):
            self._lost = True  # no message has that number
        elif len(self._deleted) + len(self._changed) < self._max[3]:
            numbers.add(*row)
        else:  # only the check finds these
            self._lost = True
            self.numbers_dropped += 1

    # ---------- for the reader and for ``status`` ----------

    def take_deleted_channels(self) -> set[int]:
        with self._lock:
            found, self._deleted_channels = self._deleted_channels, set()
            return found

    def oldest(self) -> float | None:
        """How many seconds the oldest event has waited, the one in hand included."""
        with self._lock:
            oldest = self._hand or (self._events[0] if self._events else None)
            return None if oldest is None else max(0.0, self._clock() - oldest.arrived)

    def too_old(self) -> bool:
        """Whether something waits that should have been dropped by now. No early marker may end
        then: it could be a text whose deletion is known by that marker only."""
        oldest = self.oldest()
        return oldest is not None and oldest > self._max[2]

    def __len__(self) -> int:
        """Events and numbers that aren't written yet."""
        with self._lock:
            return (
                len(self._events)
                + (self._hand is not None)
                + len(self._deleted)
                + len(self._changed)
                + self._lost
            )


def _weight(event: Event) -> int:
    if isinstance(event, MessagesDeleted | NotUnderstood):
        return max(1, len(event.message_ids))
    return 1


def _size(event: Event) -> int:
    if not isinstance(event, MessageCreated | MessageEdited):
        return _OVERHEAD
    m = event.message
    files = sum(len(a.filename) + len(a.url) + len(a.description or "") for a in m.attachments)
    return _OVERHEAD + sys.getsizeof(json.dumps(m.payload(), ensure_ascii=False)) + files
