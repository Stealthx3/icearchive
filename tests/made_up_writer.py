"""The made-up Discord of ``made_up_discord`` with the writer between its events and the archive.

The judge is told of something when the store has committed it, and not when the event came. So that
the writer can't lose one unnoticed, every event is also remembered here: once nothing waits, each
must have been written, or its message noted, or a ``Gap`` stands for it.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime

from icearchive.capture.source import (
    Event,
    Gap,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    NotUnderstood,
)
from icearchive.capture.waiting import Waiting
from icearchive.capture.writer import IN_A_ROW, Writer
from icearchive.model import Message
from icearchive.store.archive import (
    Archive,
    Cause,
    CommitUnknownError,
    ConnectionLostError,
    StoreError,
)
from icearchive.store.checks import Checks
from icearchive.store.connect import connect
from tests import store_model as judge
from tests.made_up_discord import CHANNELS, PEOPLE, ROUNDS, Step, World, plan
from tests.pg import KEYRING, Conn
from tests.store_model import Member, Post

FAULTS = ("lost", "unknown", "locked", "refused", "a mistake")
MORE = {
    "work": 60,
    "fault": 9,
    "faults": 1,  # enough of them for a standstill
    "hour": 2,
    "silence": 1,
    "lost events": 1,
    "crash": 1,
    "stop": 1,
}


def plan_with_writer(chance: random.Random, length: int) -> list[Step]:
    steps = plan(chance, length)
    calm = chance.random() < 0.4  # or a check at the end would make up for too much, in every seed
    for kind in chance.choices(list(MORE), list(MORE.values()), k=length // 2):
        if calm and kind not in ("work", "fault"):
            continue
        what = chance.randrange(len(FAULTS))
        steps.insert(chance.randrange(len(steps)), (kind, (what, chance.randrange(4))))
    return steps


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Watched(Archive):
    """The writer's archive. It fails when the world says so, and tells the judge what it wrote."""

    world: WriterWorld

    @contextmanager
    def may_fail(self, noting: Sequence[int] = ()) -> Iterator[None]:
        fault = self.world.faults.pop(0) if self.world.faults else ""
        if fault:
            self.world.note(f"the writer's next write fails: {fault}")
            self.world.seen[f"fault: {fault}"] += 1
        if fault == "lost":
            self.conn.close()
            raise ConnectionLostError("database connection lost")
        if fault == "locked":
            raise StoreError("database error 55P03", "55P03", retryable=True)
        if fault == "refused":
            self.world.could_not_note(noting)
            raise StoreError("database error 22P05", "22P05", refused=True)
        if fault == "a mistake":
            raise RuntimeError("a mistake")
        yield
        if fault == "unknown":
            self.conn.close()
            raise CommitUnknownError("the commit's outcome is unknown")

    def remove_who_left(self) -> int:
        with self.may_fail():
            return super().remove_who_left()

    def save_message(
        self,
        msg: Message,
        source: str,
        attachment_data: dict[int, bytes] | None = None,
        content_known: bool = False,
        read_at: datetime | None = None,
    ) -> bool:
        with self.may_fail():
            stored = super().save_message(msg, source, attachment_data, content_known, read_at)
            self.world.was_saved(msg)
        return stored

    def delete_message(
        self, message_id: int, channel_id: int, reason: str = "deleted_on_discord"
    ) -> bool:
        with self.may_fail():
            stored = super().delete_message(message_id, channel_id, reason)
            self.world.was_deleted(message_id)
        return stored


class WatchedChecks(Checks):
    def owe(self, channel_ids: Sequence[int] | None = None) -> int:
        if not isinstance(self._archive, Watched):
            return super().owe(channel_ids)
        with self._archive.may_fail():
            owed = super().owe(channel_ids)
            self._archive.world.note("every channel owes a check")
        return owed

    def unclear(
        self,
        channel_id: int | None,
        message_ids: Sequence[int],
        cause: Cause = Cause.NOT_UNDERSTOOD,
        more: bool = False,
        authors: Mapping[int, int] | None = None,
    ) -> bool:
        if not isinstance(self._archive, Watched):
            return super().unclear(channel_id, message_ids, cause, more, authors)
        with self._archive.may_fail(message_ids if cause is Cause.NOT_WRITTEN else ()):
            known = super().unclear(channel_id, message_ids, cause, more, authors)
            for mid in message_ids:
                self._archive.world.was_unclear(mid, cause)
        return known


class WriterWorld(World):
    def __init__(self, archive: Archive, conn: Conn, connect: Callable[[], Conn]) -> None:
        self.faults: list[str] = []
        self.clock = Clock()
        self.put: list[tuple[str, Post, int]] = []  # events the writer was given
        self.saved: set[tuple[int, int]] = set()  # post and version
        self._connect = connect
        self._connections: list[Conn] = []
        super().__init__(archive, conn)
        self.writer = self._new_writer()

    def close(self) -> None:
        for conn in self._connections:
            conn.close()

    def _new_writer(self) -> Writer:
        self.put.clear()
        self.saved.clear()
        return Writer(self._open, self._archive_on, Waiting(self.clock, max_events=8), self.clock)

    def _open(self) -> Conn:
        conn = self._connect()
        self._connections.append(conn)
        return conn

    def _archive_on(self, conn: Conn) -> Archive:
        archive = Watched(conn, KEYRING, self.archive.blobs)
        archive.answers_lag = self.archive.answers_lag
        archive.world = self
        return archive

    # ---------- steps ----------

    def do(self, step: Step) -> None:
        kind, (n, *more) = step
        if kind == "work":
            self.work()
        elif kind == "fault":
            self.faults.append(FAULTS[n])
        elif kind == "faults":
            # Each fails, and then its number can be noted.
            self.faults += ["a mistake", ""] * IN_A_ROW + ["a mistake"] * more[0]
        elif kind == "hour":
            for _ in range(13):
                self.clock.now += 277
                self.writer.heard()
            self.note("an hour passes")
        elif kind == "silence":
            self.silence(noticed=n % 2 == 0)
        elif kind == "lost events":
            self.lose_events()
        elif kind == "crash":
            self.crash()
        elif kind == "stop":
            self.stop()
        elif kind == "expire" and not self._done():
            return  # something older waits
        else:
            super().do(step)

    def _done(self) -> bool:
        return not len(self.writer.waiting) and not self.writer.state().deletions_to_retry

    def work(self, heard: bool = True) -> None:
        """The writer does one thing."""
        if heard:
            self.writer.heard()
        before = self.writer.state()
        wait = self.writer.step()
        self.clock.now += wait
        after = self.writer.state()
        if after.standing_still is not None and before.standing_still is None:
            self.note("the writer stands still")
            self.seen["a standstill"] += 1
        if after.texts_dropped > before.texts_dropped:
            self.note("texts are dropped")
            self.seen["texts were dropped"] += 1
        self.look()

    def drain(self) -> None:
        """Until nothing waits. Then nothing may be lost."""
        for _ in range(ROUNDS * 5):
            if self._done():
                break
            self.work()
        else:
            raise AssertionError("the writer never comes to an end")
        self._look_at_what_came()
        self._learn_what_is_owed()

    def _look_at_what_came(self) -> None:
        for kind, post, version in self.put:
            if kind == "deletion":
                assert post.told_deleted, self._say(post, "was deleted, and that got lost")
            elif kind == "version" and not (
                (post.number, version) in self.saved
                or post.told >= version
                or post.someone
                # New to the archive, or not taken: catching up brings it, if it is wanted.
                or (post.allowed < 0 and self.writer.for_reader.catch_up)
            ):
                raise AssertionError(self._say(post, f"lost version {version}"))

    def _learn_what_is_owed(self) -> None:
        checks = Checks(self.archive)
        owed = {c for c in CHANNELS if checks.state(c).owed_since is not None}
        self.needs_check |= owed

    def catch_up_events(self) -> None:
        super().catch_up_events()
        self.drain()

    def settle(self) -> None:
        self.faults.clear()
        super().settle()

    def lose_events(self) -> None:
        """The connection broke, and Discord can't send again what was missed."""
        self.note(f"{len(self.events)} events are lost")
        self.events.clear()
        self.delivered.clear()
        self.needs_check |= set(CHANNELS)
        self.writer.put(Gap())

    def silence(self, noticed: bool) -> None:
        """The connection is dead, and nobody says so. That events are lost is known here only by
        the check that the writer owes. ``noticed``: it looks before the silence ends."""
        self.note(f"nothing is heard for five minutes; {len(self.events)} events are lost")
        self.events.clear()
        self.delivered.clear()
        self.clock.now += 301
        self.work(heard=not noticed)

    def _left(self, member: Member) -> None:
        super()._left(member)
        self.writer.forget(PEOPLE[member.name].id)

    def crash(self) -> None:
        self.note("the program dies, and starts again")
        self._start_anew()

    def stop(self) -> None:
        """An orderly one. What was given to the writer may be lost only if something fails."""
        self.note("the program stops, and starts again")
        self.writer._finish()
        self.look()
        if self._done():
            self._look_at_what_came()
        self._start_anew()

    def _start_anew(self) -> None:
        """Everything that was on its way is lost, and every channel owes a check."""
        self.events.clear()
        self.delivered.clear()
        Checks(self.archive).owe()
        self.needs_check |= set(CHANNELS)
        self.writer = self._new_writer()

    def restore(self) -> None:
        for conn in self._connections:
            conn.close()
        self.writer = self._new_writer()
        super().restore()

    # ---------- events ----------

    def _deliver(self, kind: str, post: Post, version: int) -> None:
        self.note(f"the writer gets the event: {kind} of message {post.number}")
        self.put.append((kind, post, version))
        self.writer.put(self._event(kind, post, version))
        self.writer.heard()

    def _event(self, kind: str, post: Post, version: int) -> Event:
        message_id, channel = self.ids[post.number]
        if kind == "version":
            message = self.message(post, version)
            return MessageEdited(message) if version else MessageCreated(message)
        if kind == "deletion":
            return MessagesDeleted(channel, (message_id,))
        return NotUnderstood(channel, (message_id,), kind == "malformed deletion", "a field")

    def _post(self, message_id: int) -> Post:
        return next(p for p in self.posts.values() if self.ids[p.number][0] == message_id)

    def was_saved(self, message: Message) -> None:
        post = self._post(message.id)
        times = [v.at for v in post.versions]
        version = times.index(message.edited_at) if message.edited_at else 0
        channel = self.ids[post.number][1]
        self.note(f"the writer writes version {version} of message {post.number}")
        judge.told_version(post, version, channel in self.listed, event=True)
        self.saved.add((post.number, version))
        self.seen["an event of somebody who left"] += post.someone

    def was_deleted(self, message_id: int) -> None:
        post = self._post(message_id)
        self.note(f"the writer deletes message {post.number}")
        judge.told_deleted(post)

    def could_not_note(self, message_ids: Sequence[int]) -> None:
        """The database refuses even the number, so the writer owes every check instead. Its own
        tests see to that."""
        for post in map(self._post, message_ids):
            if post.allowed >= 0:  # of a new one, catching up is demanded
                self.saved |= {(post.number, v) for _, p, v in self.put if p is post}

    def was_unclear(self, message_id: int, cause: Cause) -> None:
        """What the store was told is only that there is something newer: at most the last that came
        here."""
        post = self._post(message_id)
        channel = self.ids[post.number][1]
        came = [(kind, v) for kind, p, v in self.put if p is post]
        deletion = "malformed deletion" in {k for k, _ in came}
        self.note(f"the writer notes message {post.number}: {cause.value}")
        if judge.noted_nowhere(post, channel in self.listed):
            self.needs_check.add(channel)
            self.saved |= {(post.number, v) for _, v in came}  # not taken, and not missed
        judge.told_unclear(post, max(v for _, v in came), deletion, channel in self.listed)
        self.seen[f"noted: {cause.value}"] += 1


def connector(dsn: str) -> Callable[[], Conn]:
    return lambda: connect(dsn)
