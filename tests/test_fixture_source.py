"""The fixture must really produce each awkward case, or the engine's tests prove nothing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence

import pytest

from icearchive.capture.source import (
    AttachmentGoneError,
    ChannelDeleted,
    ChannelGoneError,
    Event,
    Gap,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    RateLimitedError,
    Source,
)
from icearchive.model import Channel, Guild, Message
from tests.fixture_source import Crash, FixtureSource
from tests.synthetic import GENERAL, GUILD, MEDIA, image, message


@pytest.fixture
def server() -> FixtureSource:
    return FixtureSource(
        Guild(GUILD, "Example Server"),
        [Channel(GENERAL, GUILD, "general"), Channel(MEDIA, GUILD, "media")],
    )


def before(server: Source, at: int | None = None, limit: int = 100) -> list[int]:
    return [m.id for m in asyncio.run(_page(server, at, limit))]


async def _page(server: Source, at: int | None, limit: int) -> Sequence[Message]:
    return await server.history_before(GENERAL, at, limit)


def drain(events: AsyncIterator[Event]) -> list[Event]:
    async def run() -> list[Event]:
        return [e async for e in events]

    return asyncio.run(run())


def test_history_pages_both_ways(server: FixtureSource) -> None:
    for i in range(1, 6):
        server.post(message(i))
    assert before(server, None, 2) == [5, 4]
    assert before(server, 4, 2) == [3, 2]
    assert before(server, 1) == []
    after = asyncio.run(server.history_after(GENERAL, 2, 2))
    assert [m.id for m in after] == [3, 4]


def test_events_follow_changes(server: FixtureSource) -> None:
    events = server.events()
    a, b = server.post(message(1)), server.post(message(2))
    edited = server.edit(a, "new words")
    server.delete(a, b)
    assert drain(events) == [
        MessageCreated(a),
        MessageCreated(b),
        MessageEdited(edited),
        MessagesDeleted(GENERAL, (1, 2)),
    ]


def test_delete_and_edit_before_their_messages_are_returned(server: FixtureSource) -> None:
    a, b = server.post(message(1)), server.post(message(2))
    events = server.events()

    def meanwhile() -> None:
        server.edit(b, "newer")
        server.edit(a, "edited, then deleted")
        server.delete(a)

    server.during(1, meanwhile)
    page = asyncio.run(server.history_before(GENERAL, None))
    assert list(page) == [b, a]  # as they were before the edits and the deletion
    assert [type(e) for e in drain(events)] == [MessageEdited, MessageEdited, MessagesDeleted]
    assert before(server) == [2]


def test_repeated_event(server: FixtureSource) -> None:
    events = server.events()
    a = server.post(message(1))
    server.repeat_last()
    assert drain(events) == [MessageCreated(a), MessageCreated(a)]


def test_events_out_of_order(server: FixtureSource) -> None:
    events = server.events()
    with server.held():
        a = server.post(message(1))
        server.delete(a)
    with server.held(order=[1, 0, 2]):
        b = server.post(message(2))
        first = server.edit(b, "first")
        second = server.edit(b, "second")
    assert drain(events) == [
        MessagesDeleted(GENERAL, (1,)),
        MessageCreated(a),
        MessageEdited(first),
        MessageCreated(b),
        MessageEdited(second),
    ]


def test_gap_loses_events_and_says_so(server: FixtureSource) -> None:
    a = server.post(message(1))
    events = server.events()
    with server.disconnected():
        server.delete(a)
        server.post(message(2))
    assert drain(events) == [Gap()]
    assert before(server) == [2]


def test_channel_deleted_halfway(server: FixtureSource) -> None:
    thread = Channel(GENERAL + 500, GUILD, "a thread", "thread", parent_id=GENERAL)
    server.add_channel(thread)
    for i in (1, 2, 3):
        server.post(message(i))
    events = server.events()
    server.during(1, lambda: server.delete_channel(GENERAL))
    assert before(server, None, 2) == [3, 2]  # the first page still arrives
    with pytest.raises(ChannelGoneError):
        before(server, 2, 2)
    assert drain(events) == [ChannelDeleted(thread.id), ChannelDeleted(GENERAL)]


def test_rate_limit_does_nothing_and_passes(server: FixtureSource) -> None:
    server.post(message(1))
    server.fail(1, RateLimitedError(2.5))
    with pytest.raises(RateLimitedError) as caught:
        before(server)
    assert caught.value.retry_after == 2.5
    assert before(server) == [1]


def test_a_member_can_act_in_the_middle_of_a_backfill(server: FixtureSource) -> None:
    """The opt-out and erasure cases call the store from ``during``; here, that it runs in time."""
    for i in (1, 2, 3):
        server.post(message(i))
    acted: list[int] = []
    server.during(2, lambda: acted.append(server.requests))
    assert before(server, None, 1) == [3]
    assert acted == []
    assert before(server, 3, 1) == [2]
    assert acted == [2]


def test_a_crash_at_every_request(server: FixtureSource) -> None:
    server.post(message(1))
    for n in (1, 2):
        server.fail(n, Crash())
        with pytest.raises(Crash):
            before(server)
    assert before(server) == [1]
    assert not issubclass(Crash, Exception)


def test_files_go_with_their_message(server: FixtureSource) -> None:
    a, b = image(5001), image(5002)
    msg = server.post(message(1, attachments=(a, b)), {a.id: b"x" * 1024})
    assert asyncio.run(server.fetch_attachment(a)) == b"x" * 1024
    server.edit(msg, "one picture fewer", keep=[b.id])
    with pytest.raises(AttachmentGoneError):
        asyncio.run(server.fetch_attachment(a))
    server.delete(msg)
    with pytest.raises(AttachmentGoneError):
        asyncio.run(server.fetch_attachment(b))


def test_an_edit_event_needs_its_time() -> None:
    with pytest.raises(ValueError, match="edited_at"):
        MessageEdited(message(1))


def test_source_errors_and_events_show_no_content(server: FixtureSource) -> None:
    assert "synthetic message" not in repr(MessageCreated(message(1)))
    assert str(ChannelGoneError(GENERAL)) == f"channel {GENERAL} is gone"
