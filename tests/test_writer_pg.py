"""The writer with the real store, against the model of ``store_model``."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from icearchive.capture import writer as writer_module
from icearchive.capture.source import MessageCreated, MessageEdited
from icearchive.capture.waiting import Waiting
from icearchive.capture.writer import Writer
from icearchive.store.archive import Archive, Cause
from icearchive.store.checks import Checks
from icearchive.store.connect import LIMITS, connect
from tests.breaking_proxy import BreakingProxy
from tests.made_up_discord import Step, shorten
from tests.made_up_writer import (
    FAULTS,
    Clock,
    WatchedChecks,
    WriterWorld,
    connector,
    plan_with_writer,
)
from tests.pg import TEST_DSN, Conn, empty_database, new_archive
from tests.store_model import Member
from tests.synthetic import GENERAL, SAM, image, message

pytestmark = pytest.mark.pg

SEEDS = range(int(os.environ.get("ICEARCHIVE_SEEDS", "40")))
SHORTEN = float(os.environ.get("ICEARCHIVE_SHORTEN_SECONDS", "90"))
STEPS = 150
_reached: Counter[str] = Counter()
_ran: set[int] = set()
_shortened: list[int] = []


@pytest.fixture(autouse=True)
def watched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writer_module, "Checks", WatchedChecks)


@pytest.fixture
def world(archive: Archive, pg_conn: Conn) -> Iterator[WriterWorld]:
    world = WriterWorld(archive, pg_conn, connector(TEST_DSN))
    world.writer._ready()  # so a fault hits the next event, and not the clearing up before it
    yield world
    world.close()


@pytest.fixture
def sam(world: WriterWorld) -> Member:
    return world.members[0]


def play(steps: list[Step], root: Path) -> tuple[str | None, WriterWorld]:
    empty_database()
    with psycopg.connect(TEST_DSN) as conn:
        archive = new_archive(conn, root / uuid4().hex)
        world = WriterWorld(archive, conn, connector(TEST_DSN))
        try:
            for step in steps:
                world.do(step)
            world.settle()
        except Exception as exc:
            conn.rollback()
            return f"{type(exc).__name__}: {exc}", world
        finally:
            world.close()
    return None, world


@pytest.mark.parametrize("seed", SEEDS)
def test_random_steps(tmp_path: Path, seed: int) -> None:
    if not TEST_DSN:
        pytest.skip("set ICEARCHIVE_TEST_DSN to run PostgreSQL tests")
    _ran.add(seed)
    steps = plan_with_writer(random.Random(seed), STEPS)  # noqa: S311
    mistake, world = play(steps, tmp_path)
    if mistake and len(_shortened) < 3:
        _shortened.append(seed)
        steps = shorten(steps, lambda fewer: play(fewer, tmp_path)[0], SHORTEN)
        mistake, world = play(steps, tmp_path)
    if mistake:
        pytest.fail(f"{mistake}\nWhat happened, in order:{world.story()}", pytrace=False)
    _reached.update({case for case, times in world.seen.items() if times})


def test_the_seeds_reach_every_case() -> None:
    if _ran != set(SEEDS):
        assert not (TEST_DSN and "CI" in os.environ), "not every seed ran"
        pytest.skip("not every seed ran")
    for case, share in {
        "texts were dropped": 5,
        "noted: dropped": 10,
        "noted: not_written": 5,
        "noted: not_understood": 5,
        "an event of somebody who left": 5,
        "shown in the end": 2,
        "a standstill": 20,
        **{f"fault: {fault}": 5 for fault in FAULTS},
    }.items():
        assert _reached[case] >= len(SEEDS) / share, (case, _reached)


# ---------- one scenario for each rule ----------


def noted(world: WriterWorld) -> set[int]:
    rows = world.conn.execute("SELECT message_id FROM refused_messages").fetchall()
    return {int(r[0]) for r in rows}


def test_the_number_of_somebody_who_left_isn_t_noted(world: WriterWorld, sam: Member) -> None:
    """Their edit waits while they leave, and its text is dropped."""
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    world.deliver()
    world.opt_out(sam)
    world.do(("hour", (0, 0)))
    world.drain()
    assert noted(world) == set()
    world.settle()


def test_nor_if_they_came_back(world: WriterWorld, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    world.deliver()
    world.opt_out(sam)
    world.opt_in(sam)
    world.do(("hour", (0, 0)))
    world.drain()
    assert noted(world) == set()
    world.settle()


def test_nor_if_it_couldn_t_be_written(world: WriterWorld, sam: Member) -> None:
    """Instead its channel is checked: a placeholder could be missing."""
    world.opt_out(sam)
    world.write(sam, GENERAL)
    world.faults = ["a mistake"]
    world.catch_up()
    assert noted(world) == set()
    assert Checks(world.archive).state(GENERAL).owed_since is not None
    world.settle()


def test_the_store_knows_whose_message_it_is(archive: Archive) -> None:
    """The event doesn't say so, and they leave while it is noted: then the note goes with them."""
    archive.save_message(message(1, SAM), "live")
    Checks(archive).unclear(None, [1])
    archive.opt_out(SAM.id)
    Checks(archive).unclear(GENERAL, [1], Cause.DROPPED, authors={1: SAM.id})
    row = archive.conn.execute("SELECT count(*) FROM refused_messages").fetchone()
    assert row == (0,)


def test_a_dropped_edit_hides_the_old_words(world: WriterWorld, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    world.deliver()
    world.do(("hour", (0, 0)))
    world.drain()
    assert world._shown(post) is None
    world.settle()
    assert world._shown(post) == post.versions[-1].words


def test_deleted_and_dropped(world: WriterWorld, sam: Member) -> None:
    """Its number is in both sets."""
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    world.delete(post)
    world.deliver()
    world.deliver()
    world.do(("hour", (0, 0)))
    world.drain()
    assert noted(world) == set()
    assert world.archive.read_message(world.ids[post.number][0]) is None
    world.settle()


@pytest.mark.parametrize("fault", ["lost", "unknown"])
def test_the_connection_breaks_around_a_commit(world: WriterWorld, sam: Member, fault: str) -> None:
    post = world.write(sam, GENERAL)
    world.faults = [fault]
    world.catch_up()
    assert world._shown(post) == post.versions[0].words
    assert len(world._connections) == 2
    world.settle()


def test_leaving_between_the_commit_and_its_repetition(world: WriterWorld, sam: Member) -> None:
    world.write(sam, GENERAL)
    world.faults = ["unknown"]
    world.deliver()
    world.work()
    world.opt_out(sam)
    world.settle()


def test_a_page_while_an_edit_waits(world: WriterWorld, sam: Member) -> None:
    """The page has the new words already; the event changes nothing."""
    post = world.write(sam, GENERAL)
    world.edit(post)
    world.deliver()
    world.deliver()
    world.wait()
    world.ask_page(GENERAL)
    while world.page is not None:
        world.write_row()
    world.settle()


@pytest.mark.parametrize("noticed", [True, False])
def test_what_is_lost_in_a_silence(world: WriterWorld, sam: Member, noticed: bool) -> None:
    """``noticed``: the writer looks while it is quiet, and not only afterwards."""
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    world.silence(noticed)
    world.settle()
    assert world._shown(post) == post.versions[-1].words


def test_a_check_that_ends_within_a_silence(world: WriterWorld, sam: Member) -> None:
    """It can't know of what is lost after it."""
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.silence(noticed=True)
    world.check(GENERAL)
    world.needs_check.clear()
    world.edit(post)
    world.events.clear()
    world.drain()
    world.settle()
    assert world._shown(post) == post.versions[-1].words


@pytest.mark.parametrize("why", ["an hour", "a stop"])
def test_a_server_that_hangs(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, caplog: Any, why: str
) -> None:
    """The connection is there, and nothing comes. No time limit of TCP's sees that."""
    monkeypatch.setattr(writer_module, "WATCH", 0.05)
    monkeypatch.setattr(writer_module, "STOPPING", 0.5)
    proxy = BreakingProxy(TEST_DSN)
    clock = Clock()
    writer = Writer(
        proxy.connect,
        lambda conn: Archive(conn, archive.keyring, archive.blobs),
        Waiting(clock),
        clock,
    )

    async def go() -> float:
        task = asyncio.create_task(writer.run())
        writer.put(MessageCreated(message(1, SAM)))
        while archive.read_message(1) is None:
            await asyncio.sleep(0.05)
        proxy.frozen = True
        writer.put(MessageCreated(message(2, SAM, content="the planted words")))
        assert await asyncio.to_thread(proxy.took.wait, 10)
        if why == "an hour":
            for _ in range(13):
                clock.now += 277
                writer.heard()
            while writer.state().database_gone is None:
                await asyncio.sleep(0.05)
            assert writer.state().oldest is None
        proxy.frozen = False
        begin = time.monotonic()
        writer.stop()
        await task
        return time.monotonic() - begin

    try:
        assert asyncio.run(asyncio.wait_for(go(), 30)) < 5
    finally:
        proxy.close()
    assert archive.read_message(2) is None
    assert Checks(archive).state(GENERAL).owed_since is not None
    assert "the planted words" not in caplog.text


def test_a_server_that_doesn_t_let_us_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(LIMITS, "connect_timeout", 2)
    with socket.create_server(("127.0.0.1", 0)) as server:
        begin = time.monotonic()
        with pytest.raises(psycopg.OperationalError):
            connect(f"host=127.0.0.1 port={server.getsockname()[1]} user=someone")
    assert time.monotonic() - begin < 10


def test_every_connection_of_the_writer_has_its_limits(archive: Archive) -> None:
    with connect(TEST_DSN) as conn:
        found = conn.info.get_parameters()
    assert {name: found.get(name) for name in LIMITS if name != "keepalives"} == {
        name: str(value) for name, value in LIMITS.items() if name != "keepalives"
    }


def test_a_value_the_database_refuses_isn_t_quoted(
    world: WriterWorld, sam: Member, caplog: Any
) -> None:
    """No file has such a number. Nothing of the message is in the log."""
    caplog.set_level(logging.DEBUG)
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.edit(post)
    event = world._event("version", post, 1)
    assert isinstance(event, MessageEdited)
    bad = replace(event.message, attachments=(image(2**70),), content="the planted words")
    world.put.append(("version", post, 1))
    world.writer.put(MessageEdited(bad))
    world.events.clear()
    world.drain()
    assert "can't be written" in caplog.text
    assert "the planted words" not in caplog.text
    assert str(world.ids[post.number][0]) not in caplog.text
    world.settle()
