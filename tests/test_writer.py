"""The writer's rules, against a store that only takes notes. The real one: ``test_writer_pg``."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time
import tracemalloc
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from icearchive.capture import writer as writer_module
from icearchive.capture.source import (
    ChannelDeleted,
    Event,
    Gap,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    NotUnderstood,
)
from icearchive.capture.waiting import MAX_NUMBERS, Numbers, Waiting
from icearchive.capture.writer import IN_A_ROW, Writer
from icearchive.store.archive import (
    Archive,
    Cause,
    ChannelNotStoredError,
    CommitUnknownError,
    ConnectionLostError,
    StoreError,
)
from tests.synthetic import ALEX, BOT, GENERAL, SAM, T0, edited_at, message

SECRET = "the planted words"  # of a member
LOCKED = StoreError("database error 55P03", "55P03", retryable=True)
LOST = ConnectionLostError("database connection lost")


class FakeConn:
    """A connection, as far as the writer cares. Reading from it hangs until somebody cuts it."""

    def __init__(self) -> None:
        self._here, self._there = socket.socketpair()
        self.closed = False

    def fileno(self) -> int:
        return self._here.fileno()

    def hang(self) -> None:
        self._here.settimeout(10)
        assert self._here.recv(1) == b""
        self.closed = True

    def close(self) -> None:
        self.closed = True
        self._here.close()
        self._there.close()


class Store:
    """Takes notes. ``fails``: what happens to a call, by its name or by its note."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fails: dict[str, Exception | list[Exception]] = {}
        self.opened = 0
        self.stored = True
        self.forgotten: list[int | None] = []
        self.hangs = ""  # this call, once
        self.hanging = threading.Event()
        self.conns: list[FakeConn] = []

    @property
    def conn(self) -> FakeConn:
        return self.conns[-1]

    def connect(self) -> Any:
        self.opened += 1
        self.conns.append(FakeConn())
        self.call("open")
        return self.conn

    def archive(self, conn: Any) -> Archive:
        self.call("archive")
        return self  # type: ignore[return-value]

    def call(self, name: str, *about: object) -> None:
        note = " ".join([name, *map(str, about)])
        if note == self.hangs:
            self.hangs = ""
            self.hanging.set()
            self.conn.hang()
            raise LOST
        if self.conn.closed:
            raise LOST
        for key in (note, name):
            failure = self.fails.get(key)
            if isinstance(failure, list):
                failure = failure.pop(0) if failure else None
            if failure is not None:
                self.conn.closed = isinstance(failure, ConnectionLostError | CommitUnknownError)
                raise failure
        if note != "archive":
            self.calls.append(note)

    def written(self) -> list[str]:
        """Without what every connection begins with."""
        return [c for c in self.calls if c not in ("open", "remove_who_left")]

    def remove_who_left(self) -> int:
        self.call("remove_who_left")
        return 0

    def save_message(self, msg: Any, source: str) -> bool:
        self.call("save", msg.id)
        return self.stored

    def delete_message(self, mid: int, channel: int) -> bool:
        self.call("delete", mid)
        return True

    def read_profile(self, author: int) -> object:
        return None

    def save_profile(self, author: object) -> bool:
        self.call("profile")
        return True

    def forget_cached_keys(self, author_id: int | None = None) -> None:
        self.forgotten.append(author_id)


class NotedChecks:
    def __init__(self, store: Store) -> None:
        self.store = store

    def owe(self) -> int:
        self.store.call("owe")
        return 1

    def unclear(
        self,
        channel_id: int | None,
        message_ids: Sequence[int],
        cause: Cause = Cause.NOT_UNDERSTOOD,
        more: bool = False,
        authors: dict[int, int] | None = None,
    ) -> bool:
        self.store.call("unclear", *message_ids, cause.value, *([authors] if authors else []))
        return channel_id is not None


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setattr(writer_module, "Checks", NotedChecks)
    return Store()


@pytest.fixture
def writer(store: Store, clock: Clock) -> Writer:
    w = Writer(store.connect, store.archive, Waiting(clock, max_events=50), clock)
    w._profiled.add(SAM.id)  # profiles have a test of their own
    return w


def new(mid: int, words: str = "words") -> MessageCreated:
    return MessageCreated(message(mid, SAM, content=words))


def edit(mid: int, words: str = "words") -> MessageEdited:
    return MessageEdited(edited_at(T0, mid, SAM, words))


def gone(*mids: int) -> MessagesDeleted:
    return MessagesDeleted(GENERAL, mids)


def drain(writer: Writer, steps: int = 200) -> None:
    for _ in range(steps):
        if writer.step() > 0:
            return
    raise AssertionError("it never ends")


def later(writer: Writer, clock: Clock, seconds: float) -> None:
    """Time passes, and Discord's heartbeat is heard all the while."""
    end = clock.now + seconds
    while clock.now < end:
        clock.now = min(end, clock.now + 41)
        writer.heard()


def noted(mid: int, cause: Cause) -> str:
    return f"unclear {mid} {cause.value} {{{mid}: {SAM.id}}}"


# ---------- order ----------


def test_events_are_written_in_their_order(writer: Writer, store: Store) -> None:
    events: list[Event] = [new(1), edit(1), gone(1), new(2), Gap()]
    for event in events:
        writer.put(event)
    drain(writer)
    assert store.written() == ["save 1", "save 1", "delete 1", "save 2", "owe"]
    assert writer.for_reader.catch_up


def test_who_left_goes_first_on_every_connection(writer: Writer, store: Store) -> None:
    store.fails = {"remove_who_left": [LOCKED], "save 2": [LOST]}
    writer.put(new(1))
    assert writer.step() > 0
    assert store.written() == ["owe"]
    writer.put(new(2))
    for _ in range(4):
        writer.step()
    again = ["open", "remove_who_left"]
    assert store.calls == ["open", "owe", *again, "save 1", *again, "save 2"]


def test_a_gap_is_noted_even_if_who_left_can_t_be_removed(
    writer: Writer, store: Store, clock: Clock
) -> None:
    """The program may stop before that works, and then nobody would know of the gap. The note
    holds only channels and a time."""
    store.fails = {"remove_who_left": LOCKED}
    for event in (new(1), gone(2), Gap()):
        writer.put(event)
    for _ in range(3):
        assert writer.step() > 0
    assert store.written() == ["owe"]  # once
    writer.stop()
    run(writer)
    assert store.written() == ["owe"]
    assert writer.for_reader.catch_up


def test_what_is_owed_already_is_noted_first(writer: Writer, store: Store, clock: Clock) -> None:
    clock.now += 301
    writer.step()
    assert store.calls == ["open", "owe", "remove_who_left"]


def test_an_event_after_a_gap_isn_t_caught_up_before_the_check_is_owed(
    writer: Writer, store: Store
) -> None:
    store.fails = {"owe": [LOST]}
    writer.put(Gap())
    writer.step()
    assert not writer.for_reader.catch_up
    writer.step()
    assert writer.for_reader.catch_up
    assert store.written() == ["owe"]


def test_an_unknown_channel(writer: Writer, store: Store) -> None:
    store.fails = {"save": ChannelNotStoredError("no such channel")}
    writer.put(new(1))
    drain(writer)
    assert writer.for_reader.relist
    assert store.written() == []


def test_a_blank_message_is_asked_for(writer: Writer, store: Store) -> None:
    store.stored = False
    writer.put(new(1, ""))
    writer.put(new(2))  # not wanted, and not blank
    drain(writer)
    assert store.written() == ["save 1", noted(1, Cause.NOT_UNDERSTOOD), "save 2"]
    assert writer.for_reader.ask


def test_bots_take_no_room(writer: Writer, store: Store) -> None:
    writer.put(MessageCreated(message(1, BOT)))
    assert len(writer.waiting) == 0


def test_a_deleted_channel_is_for_the_reader(writer: Writer, store: Store) -> None:
    writer.put(ChannelDeleted(GENERAL))
    drain(writer)
    assert writer.waiting.take_deleted_channels() == {GENERAL}
    assert store.written() == []


def test_names_cost_no_message(writer: Writer, store: Store) -> None:
    writer._profiled.clear()
    store.fails = {"profile": RuntimeError("a mistake")}
    writer.put(new(1))
    drain(writer)
    assert store.written() == ["save 1"]


# ---------- too much waits ----------


def test_when_it_is_full_only_texts_are_dropped(writer: Writer, store: Store) -> None:
    writer.put(edit(1))
    writer.put(gone(2, 3))
    writer.put(edit(3))  # in both sets
    for mid in range(10, 60):
        writer.put(new(mid))
    drain(writer)
    numbers = f"unclear 1 3 dropped {{1: {SAM.id}, 3: {SAM.id}}}"
    assert store.written()[:4] == ["delete 2", "delete 3", numbers, "owe"]
    assert writer.for_reader.catch_up
    assert writer.for_reader.ask
    assert writer.state().texts_dropped > 0


def test_too_much_text(clock: Clock) -> None:
    waiting = Waiting(clock, max_bytes=100_000)
    waiting.put(new(1, "x" * 200_000))
    assert waiting.texts_dropped == 1


@pytest.mark.parametrize("many", [51, 1000])
def test_many_deletions_fill_it_alone(writer: Writer, store: Store, many: int) -> None:
    """Nothing is lost by that, so no check is owed."""
    writer.put(gone(*range(1, many + 1)))
    drain(writer)
    assert store.written() == [f"delete {n}" for n in range(1, many + 1)]
    assert writer.state().texts_dropped == 0


def test_a_text_waits_for_an_hour_at_most(writer: Writer, store: Store, clock: Clock) -> None:
    store.fails = {"save": LOST}
    writer.put(edit(1))
    writer.put(new(2))
    writer.step()  # it is in hand
    later(writer, clock, 3601)
    assert not writer.markers_may_end()
    store.fails = {}
    drain(writer)
    assert writer.markers_may_end()
    assert store.written() == ["owe", noted(1, Cause.DROPPED), "owe"]


def test_more_numbers_than_fit(store: Store, clock: Clock) -> None:
    writer = Writer(
        store.connect, store.archive, Waiting(clock, max_events=1, max_numbers=3), clock
    )
    writer.put(gone(1, 2, 3, 4, 5))
    drain(writer)
    assert store.written() == ["delete 1", "delete 2", "delete 3", "owe"]
    assert writer.state().numbers_dropped == 2


def test_numbers_that_can_t_be_one(writer: Writer, store: Store) -> None:
    for mid in (-1, 2**63, 2**70):
        writer.put(gone(mid, *range(1, 60)))
    drain(writer)
    assert "owe" in store.written()
    assert len(writer.waiting) == 0


def test_the_memory_that_numbers_take() -> None:
    tracemalloc.start()
    try:
        numbers = Numbers(3)
        for n in range(MAX_NUMBERS):
            numbers.add(SAM.id + n, GENERAL + n, SAM.id)
        size = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert size < 64 * 1024 * 1024
    while numbers:  # and takes them out again, in a time that doesn't grow with what is left
        numbers.forget(len(numbers.first(5000)))


# ---------- what goes wrong ----------


@pytest.mark.parametrize("error", [LOST, CommitUnknownError("the commit's outcome is unknown")])
def test_what_is_in_hand_is_written_again(writer: Writer, store: Store, error: StoreError) -> None:
    store.fails = {"save 1": [error]}
    writer.put(new(1))
    writer.put(new(2))
    assert writer.step() > 0
    assert writer.state().database_gone is not None
    drain(writer)
    assert store.written() == ["save 1", "save 2"]
    assert store.opened == 2
    assert writer.state().database_gone is None


@pytest.mark.parametrize("state", ["53100", "42501", "42P01", "25006", "57014"])
def test_errors_that_are_the_database_s(writer: Writer, store: Store, state: str) -> None:
    store.fails = {"save 1": [StoreError(f"database error {state}", state)]}
    writer.put(new(1))
    assert writer.step() > 0
    drain(writer)
    assert store.written() == ["save 1"]


def test_one_bad_event_holds_up_nothing(writer: Writer, store: Store) -> None:
    store.fails = {"save 1": RuntimeError("a mistake"), "save 2": LOCKED}
    for mid in (1, 2, 3):
        writer.put(new(mid))
    for _ in range(6):
        writer.step()
    assert store.written() == [
        noted(1, Cause.NOT_WRITTEN),
        noted(2, Cause.NOT_WRITTEN),
        "save 3",
    ]


def test_if_its_number_can_t_be_noted_it_is_the_database(writer: Writer, store: Store) -> None:
    store.fails = {"save 1": RuntimeError("?"), "unclear": [LOCKED]}
    writer.put(new(1))
    assert writer.step() > 0
    assert writer.state().database_gone is not None
    drain(writer)
    assert store.written() == [noted(1, Cause.NOT_WRITTEN)]


def test_if_the_number_itself_is_refused(writer: Writer, store: Store) -> None:
    """The message may be the first of its channel, which then owes no check."""
    refused = StoreError("database error 22003", "22003", refused=True)
    store.fails = {"save 1": refused, "unclear": refused}
    writer.put(new(1))
    drain(writer)
    assert store.written() == ["owe"]
    assert writer.for_reader.catch_up


def test_what_nobody_understood_keeps_its_numbers(writer: Writer, store: Store) -> None:
    store.fails = {"unclear": [RuntimeError("a mistake")]}
    writer.put(NotUnderstood(GENERAL, (1, 2), True, "a field"))
    writer.put(new(1))  # an older event that comes late
    drain(writer)
    assert store.written() == ["unclear 1 2 dropped", "save 1"]


def test_what_names_nothing_is_tried_again(writer: Writer, store: Store) -> None:
    store.fails = {"unclear": [RuntimeError("a mistake")]}
    writer.put(NotUnderstood(GENERAL, (), True, "a field"))
    drain(writer)
    assert store.written() == ["unclear not_understood"]


@pytest.mark.parametrize("error", [RuntimeError("a mistake"), LOCKED])
def test_a_deletion_stays_one(writer: Writer, store: Store, clock: Clock, error: Exception) -> None:
    store.fails = {"delete 1": error}
    writer.put(gone(1, 2))
    writer.put(new(3))
    for _ in range(8):
        writer.step()
    assert store.written() == ["delete 2", "save 3"]
    assert writer.state().deletions_to_retry == 1
    for _ in range(3):  # again and again
        clock.now += 61
        writer.heard()
        writer.step()
    assert writer.state().deletions_to_retry == 1
    store.fails = {}
    clock.now += 61
    writer.heard()
    writer.step()
    assert store.written() == ["delete 2", "save 3", "delete 1"]
    assert writer.state().deletions_to_retry == 0


def test_a_standstill_has_an_end(writer: Writer, store: Store, clock: Clock) -> None:
    """A mistake in our own code fails ordinary events while the database is fine."""
    store.fails = {f"save {n}": RuntimeError("a mistake") for n in range(1, IN_A_ROW + 1)}
    for mid in range(1, IN_A_ROW + 1):
        writer.put(edit(mid))
    while writer.step() == 0:
        pass
    assert writer.state().standing_still is not None  # at once
    assert writer.state().database_gone is None
    given_up = [noted(n, Cause.NOT_WRITTEN) for n in range(1, IN_A_ROW)]
    assert store.written() == given_up
    later(writer, clock, 1800)
    writer.step()
    assert writer.state().standing_still == 1800
    later(writer, clock, 1801)
    writer.put(new(9))  # the texts go, and this one with them
    writer.step()
    writer.put(new(6))
    drain(writer)
    assert writer.state().standing_still is None
    assert store.written() == [
        *given_up,
        noted(IN_A_ROW, Cause.DROPPED),
        "owe",
        "save 6",
        "profile",
    ]


def test_a_standstill_ends_when_it_can_be_written(writer: Writer, store: Store) -> None:
    store.fails = {"save": RuntimeError("a mistake")}
    for mid in range(1, 8):
        writer.put(new(mid))
    for _ in range(10):
        writer.step()
    assert writer.state().standing_still is not None
    store.fails = {}
    drain(writer)
    assert writer.state().standing_still is None
    assert store.written()[-3:] == ["save 5", "save 6", "save 7"]


def test_a_full_queue_doesn_t_end_a_standstill(writer: Writer, store: Store) -> None:
    store.fails = {"save": RuntimeError("a mistake")}
    for mid in range(1, 6):
        writer.put(new(mid))
    for _ in range(10):
        writer.step()
    for mid in range(100, 160):
        writer.put(edit(mid))
    for _ in range(4):
        writer.step()
    assert writer.state().standing_still is not None
    assert "owe" in store.written()  # the numbers needn't wait for it


def test_no_second_standstill_for_the_same_mistake(
    writer: Writer, store: Store, clock: Clock
) -> None:
    store.fails = {"save": RuntimeError("a mistake")}
    for mid in range(1, 6):
        writer.put(new(mid))
    while writer.step() == 0:
        pass
    later(writer, clock, 3601)
    writer.step()
    for mid in range(11, 31):
        writer.put(new(mid))
    # None of these says that messages can be written again.
    writer.put(gone(1))
    writer.put(Gap())
    writer.put(NotUnderstood(GENERAL, (2,), False, "a field"))
    for mid in range(31, 41):
        writer.put(new(mid))
    drain(writer)
    assert writer.state().standing_still is None
    assert store.written()[-1] == noted(40, Cause.NOT_WRITTEN)


def test_it_goes_on_saying_that_events_fail(writer: Writer, store: Store, clock: Clock) -> None:
    """Also after the standstill, when nothing stands still any more: until a message is stored."""
    store.fails = {"save": RuntimeError("a mistake")}
    for mid in range(1, 6):
        writer.put(new(mid))
    while writer.step() == 0:
        pass
    assert (writer.state().failing, writer.state().failed) == (0, 5)
    for _ in range(3):  # tried again, but it is the same one
        writer.step()
    assert writer.state().failed == 5
    later(writer, clock, 3601)
    writer.step()
    for mid in range(11, 14):
        writer.put(new(mid))
    writer.put(gone(1))
    writer.waiting.only_numbers(gone(2))  # numbers aren't an event
    store.fails["delete 1"] = RuntimeError("a mistake")
    drain(writer)
    assert writer.state().standing_still is None
    assert (writer.state().failing, writer.state().failed) == (3601, 9)
    store.fails = {}
    store.stored = False
    writer.put(gone(3))
    writer.put(new(4))  # not wanted, so it says nothing either
    drain(writer)
    assert (writer.state().failing, writer.state().failed) == (3601, 9)
    store.stored = True
    writer.put(new(20))
    drain(writer)
    assert (writer.state().failing, writer.state().failed) == (None, 0)


def test_a_stored_message_allows_a_standstill_again(
    writer: Writer, store: Store, clock: Clock
) -> None:
    store.fails = {"save": RuntimeError("a mistake")}
    for mid in range(1, 6):
        writer.put(new(mid))
    while writer.step() == 0:
        pass
    later(writer, clock, 3601)
    writer.step()
    store.fails = {}
    writer.put(new(10))
    drain(writer)
    store.fails = {"save": RuntimeError("another mistake")}
    for mid in range(11, 16):
        writer.put(new(mid))
    while writer.step() == 0:
        pass
    assert writer.state().standing_still is not None


# ---------- who left ----------


def test_who_left_is_forgotten_at_once(writer: Writer, store: Store, clock: Clock) -> None:
    """Also if nothing more is written. And if they come back, their name is stored again."""
    writer._profiled.clear()
    writer.put(new(1))
    drain(writer)
    writer.forget(SAM.id)
    writer.step()
    assert SAM.id not in writer._profiled
    assert store.forgotten == [SAM.id]
    writer.put(new(2))
    drain(writer)
    assert store.written() == ["save 1", "profile", "save 2", "profile"]


def test_who_left_leaves_no_number_that_waits(writer: Writer, store: Store, clock: Clock) -> None:
    """Without the database, what is left of their edits would wait for as long as it is gone."""
    store.fails = {"save": LOST}
    writer.put(edit(1))
    writer.put(MessageEdited(edited_at(T0, 2, ALEX, "words")))
    writer.step()
    later(writer, clock, 3601)
    store.fails = {"open": LOST}
    writer.step()
    writer.forget(SAM.id)
    writer.step()
    store.fails = {}
    drain(writer)
    assert f"unclear 2 dropped {{2: {ALEX.id}}}" in store.written()
    assert not [c for c in store.written() if str(SAM.id) in c]


def test_who_left_elsewhere_is_forgotten_within_the_hour(
    writer: Writer, store: Store, clock: Clock
) -> None:
    """The operator's command is another program, and can't tell the writer."""
    writer.put(new(1))
    drain(writer)
    later(writer, clock, 3600)
    writer.step()
    assert not writer._profiled
    assert store.forgotten == [None]


# ---------- silence ----------


def test_five_minutes_of_silence_owe_every_check(
    writer: Writer, store: Store, clock: Clock
) -> None:
    """When it begins, and again when it ends: a check may have come to its end meanwhile."""
    clock.now += 301
    for _ in range(3):
        writer.step()
    assert store.written() == ["owe"]
    writer.heard()
    for _ in range(3):
        writer.step()
    assert store.written() == ["owe", "owe"]


def test_a_silence_that_ends_before_anybody_looked(
    writer: Writer, store: Store, clock: Clock
) -> None:
    """The machine slept, and the first to wake is the connection."""
    clock.now += 301
    writer.heard()
    writer.step()
    assert store.written() == ["owe"]


def test_a_silence_ends_while_a_check_is_being_owed(
    writer: Writer, store: Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection and the writer are two threads."""
    owe = NotedChecks.owe

    def and_heard(self: NotedChecks) -> int:
        n = owe(self)
        if store.written() == ["owe"]:
            writer.heard()
        return n

    monkeypatch.setattr(NotedChecks, "owe", and_heard)
    clock.now += 301
    for _ in range(3):
        writer.step()
    assert store.written() == ["owe", "owe"]


def test_a_quiet_night_owes_nothing(writer: Writer, store: Store, clock: Clock) -> None:
    for _ in range(100):
        clock.now += 41
        writer.heard()
        writer.step()
    assert store.calls == []


def test_five_minutes_without_the_database(writer: Writer, store: Store, clock: Clock) -> None:
    store.fails = {"open": LOST}
    writer.put(new(1))
    for _ in range(40):
        writer.step()
        clock.now += 10
        writer.heard()
    store.fails = {}
    drain(writer)
    assert store.written() == ["owe", "save 1"]


# ---------- start and stop ----------


def run(writer: Writer, during: float = 0.0) -> float:
    """Until it has stopped. How long that took."""

    async def go() -> float:
        task = asyncio.create_task(writer.run())
        await asyncio.sleep(during)
        begin = time.monotonic()
        writer.stop()
        await asyncio.wait_for(task, 5)
        return time.monotonic() - begin

    return asyncio.run(go())


def test_it_runs(writer: Writer, store: Store) -> None:
    writer.put(new(1))
    run(writer, 0.2)
    assert store.written() == ["save 1"]


def test_a_stop_leaves_numbers_only(writer: Writer, store: Store) -> None:
    for event in (new(1), edit(2), gone(3)):
        writer.put(event)
    writer.stop()
    run(writer)
    assert store.written() == ["delete 3", noted(2, Cause.DROPPED), "owe"]


def test_a_stop_while_it_waits(writer: Writer, store: Store, caplog: Any) -> None:
    store.fails = {"open": LOST}
    writer.put(edit(1))
    assert run(writer, 0.2) < 2
    assert "the next start checks" in caplog.text


@pytest.fixture
def impatient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writer_module, "WATCH", 0.02)
    monkeypatch.setattr(writer_module, "STOPPING", 0.2)


HANGS = ["archive", "remove_who_left", "save 1"]


@pytest.mark.parametrize("where", HANGS)
@pytest.mark.usefixtures("impatient")
def test_a_hanging_database_keeps_no_text(
    writer: Writer, store: Store, clock: Clock, where: str
) -> None:
    store.hangs = where
    writer.put(new(1))
    writer.put(edit(2))

    async def go() -> None:
        task = asyncio.create_task(writer.run())
        await asyncio.to_thread(store.hanging.wait, 5)
        await asyncio.sleep(0.1)
        assert writer.state().database_gone is None  # it hangs, and nobody has noticed
        later(writer, clock, 3601)
        async with asyncio.timeout(5):
            while writer.state().database_gone is None:
                await asyncio.sleep(0.01)
        assert writer.state().oldest is None
        assert writer.state().texts_dropped == 2
        writer.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert store.written() == [noted(2, Cause.DROPPED), "owe"]


@pytest.mark.parametrize("where", HANGS)
@pytest.mark.usefixtures("impatient")
def test_a_hanging_database_holds_up_no_stop(writer: Writer, store: Store, where: str) -> None:
    store.hangs = where
    writer.put(edit(1))
    assert run(writer, 0.2) < 2
    assert store.written() == [noted(1, Cause.DROPPED), "owe"]


@pytest.mark.usefixtures("impatient")
def test_nor_if_it_hangs_at_the_stop(writer: Writer, store: Store) -> None:
    store.hangs = "owe"
    writer.put(new(1))
    writer.stop()
    assert run(writer) < 2


def test_connections_are_closed(writer: Writer, store: Store) -> None:
    """Also if something fails before there is an archive on it."""
    before = len(os.listdir("/proc/self/fd"))
    store.fails = {"archive": [LOST] * 5, "remove_who_left": [LOCKED] * 5, "save": [LOST] * 5}
    writer.put(new(1))
    for _ in range(20):
        writer.step()
    writer.stop()
    writer._finish()
    assert store.opened == 16
    assert len(os.listdir("/proc/self/fd")) == before


# ---------- nothing of an event is said ----------


@pytest.mark.parametrize("step", ["open", "remove_who_left", "save", "profile", "unclear", "owe"])
def test_nothing_of_an_event_is_in_the_log(
    writer: Writer, store: Store, clock: Clock, caplog: Any, step: str
) -> None:
    caplog.set_level(logging.DEBUG)
    writer._profiled.clear()
    bad = f"can't encode {SECRET!r}"
    store.fails = {step: RuntimeError(bad)}
    if step in ("unclear", "owe"):
        store.fails["save"] = ValueError(bad)
    for event in (new(1, SECRET), edit(2, SECRET), new(3, SECRET), Gap()):
        writer.put(event)
        assert SECRET not in repr(writer.waiting.next())
    writer.put(NotUnderstood(GENERAL, (4,), False, "a field"))
    for _ in range(12):
        writer.step()
    clock.now += 3601
    for _ in range(5):
        writer.step()
    run(writer)
    assert caplog.text
    assert SECRET not in caplog.text
    assert str(SAM.id) not in caplog.text
    assert SAM.username not in caplog.text


def test_an_edit_says_when(writer: Writer) -> None:
    with pytest.raises(ValueError, match="edited_at"):
        MessageEdited(replace(message(1), edited_at=None))
