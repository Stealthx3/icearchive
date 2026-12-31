"""The fixture must really produce each awkward case, or the engine's tests prove nothing."""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import AsyncIterator, Sequence
from datetime import datetime

import pytest

from icearchive.capture.source import (
    AttachmentGoneError,
    AttachmentLinkExpiredError,
    ChannelDeleted,
    ChannelGoneError,
    ChannelList,
    ChannelUnreadableError,
    Event,
    Gap,
    Malformed,
    MessageCreated,
    MessageEdited,
    MessageGoneError,
    MessagesDeleted,
    RateLimitedError,
    Source,
    SourceError,
    SourceUnavailableError,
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


async def _page(server: Source, at: int | None, limit: int) -> Sequence[Message | Malformed]:
    return await server.history_before(GENERAL, at, limit)


def drain(server: FixtureSource, events: AsyncIterator[Event]) -> list[Event]:
    """Close the server and collect what its event stream delivered."""
    server.close()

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
    assert drain(server, events) == [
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
    assert [type(e) for e in drain(server, events)] == [
        MessageEdited,
        MessageEdited,
        MessagesDeleted,
    ]
    assert before(server) == [2]


def test_repeated_event(server: FixtureSource) -> None:
    events = server.events()
    a = server.post(message(1))
    server.repeat_last()
    assert drain(server, events) == [MessageCreated(a), MessageCreated(a)]


def test_events_out_of_order(server: FixtureSource) -> None:
    events = server.events()
    with server.held():
        a = server.post(message(1))
        server.delete(a)
    with server.held(order=[1, 0, 2]):
        b = server.post(message(2))
        first = server.edit(b, "first")
        second = server.edit(b, "second")
    assert drain(server, events) == [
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
    assert drain(server, events) == [Gap()]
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
    assert drain(server, events) == [ChannelDeleted(thread.id), ChannelDeleted(GENERAL)]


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
    assert str(ChannelGoneError(GENERAL)) == f"channel {GENERAL} was deleted"


def test_event_handled_before_its_page_arrives(server: FixtureSource) -> None:
    """With a listener running beside the backfill, as the engine will."""
    a, b = server.post(message(1)), server.post(message(2))
    order: list[str] = []

    async def meanwhile() -> None:
        server.delete(a)
        await server.handled()

    async def listen(events: AsyncIterator[Event]) -> None:
        async for event in events:
            await asyncio.sleep(0)  # handling takes a while
            order.append(type(event).__name__)

    async def run() -> None:
        listener = asyncio.create_task(listen(server.events()))
        server.during(1, meanwhile)
        page = await server.history_before(GENERAL, None)
        order.append("page")
        assert list(page) == [b, a]
        server.post(message(3))  # the stream is still open
        await server.handled()
        assert not listener.done()
        server.close()
        await listener

    asyncio.run(asyncio.wait_for(run(), 5))
    assert order == ["MessagesDeleted", "page", "MessageCreated"]


def test_a_short_page_is_not_the_last(server: FixtureSource) -> None:
    for i in range(1, 6):
        server.post(message(i))
    server.short_pages = 2
    assert before(server) == [5, 4]
    assert before(server, 4) == [3, 2]
    assert before(server, 2) == [1]
    assert before(server, 1) == []


def test_lost_access_is_not_a_deletion(server: FixtureSource) -> None:
    server.post(message(1))
    events = server.events()
    server.lose_access(GENERAL)
    with pytest.raises(ChannelUnreadableError):
        before(server)
    server.post(message(2))
    assert GENERAL not in [c.id for c in asyncio.run(server.channels()).channels]
    server.regain_access(GENERAL)
    assert before(server) == [2, 1]
    assert drain(server, events) == []


def test_expired_link_is_renewed_by_reading_again(server: FixtureSource) -> None:
    a = image(5001)
    server.post(message(1, attachments=(a,)))
    server.expire_links()
    with pytest.raises(AttachmentLinkExpiredError):
        asyncio.run(server.fetch_attachment(a))
    (again,) = asyncio.run(server.history_before(GENERAL, 2, 1))
    assert len(asyncio.run(server.fetch_attachment(again.attachments[0]))) == 1024


def test_deleted_channel_may_send_only_its_own_event(server: FixtureSource) -> None:
    server.add_channel(Channel(GENERAL + 500, GUILD, "a thread", "thread", parent_id=GENERAL))
    events = server.events()
    server.delete_channel(GENERAL, thread_events=False)
    assert drain(server, events) == [ChannelDeleted(GENERAL)]
    with pytest.raises(ChannelGoneError):
        asyncio.run(server.history_before(GENERAL + 500, None))


def test_during_works_on_files_and_newer_history(server: FixtureSource) -> None:
    a = image(5001)
    msg = server.post(message(1, attachments=(a,)))
    server.during(1, lambda: server.edit(msg, "edited"))
    (page,) = asyncio.run(server.history_after(GENERAL, 0))
    assert page == msg
    server.during(2, lambda: server.delete(msg))
    assert len(asyncio.run(server.fetch_attachment(a))) == 1024  # already on its way
    assert before(server) == []


def test_crash_with_the_answer_on_its_way(server: FixtureSource) -> None:
    server.post(message(1))

    def crash() -> None:
        raise Crash

    server.during(1, crash)
    with pytest.raises(Crash):
        before(server)
    assert before(server) == [1]


def test_something_can_happen_while_an_error_is_on_its_way(server: FixtureSource) -> None:
    server.lose_access(GENERAL)
    server.during(1, lambda: server.regain_access(GENERAL))
    with pytest.raises(ChannelUnreadableError):
        before(server)
    assert before(server) == []


def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="zone"):
        ChannelList((), datetime(2025, 3, 1))


def test_unavailable_then_back(server: FixtureSource) -> None:
    server.post(message(1))
    server.fail(1, SourceUnavailableError(503))
    with pytest.raises(SourceUnavailableError, match="503"):
        before(server)
    assert before(server) == [1]


SECRET = "https://cdn.example.net/1/a.png?ex=1&hm=signature"


@pytest.mark.parametrize(
    "error",
    [
        RateLimitedError,
        SourceUnavailableError,
        ChannelGoneError,
        ChannelUnreadableError,
        AttachmentGoneError,
        AttachmentLinkExpiredError,
    ],
)
def test_source_errors_refuse_text_and_hide_what_was_underneath(
    error: type[SourceError],
) -> None:
    with pytest.raises(TypeError):
        error(SECRET)

    def fail(careful: bool) -> None:
        try:
            raise RuntimeError(SECRET)
        except RuntimeError:
            if careful:
                raise error(7) from None  # type: ignore[arg-type]
            raise error(7)  # type: ignore[arg-type]  # noqa: B904 (forgotten on purpose)

    for careful in (True, False):
        with pytest.raises(error) as caught:
            fail(careful)
        assert SECRET not in "".join(traceback.format_exception(caught.value))


def test_one_message_is_there_or_gone_or_cannot_be_asked_for(server: FixtureSource) -> None:
    async def run() -> None:
        first, second = server.post(message(1)), server.post(message(2))
        server.left_out = {first.id}
        assert first not in await server.history_before(GENERAL, None)
        assert await server.message(GENERAL, first.id) == first
        server.delete(second)
        with pytest.raises(MessageGoneError):
            await server.message(GENERAL, second.id)
        server.hide_history(GENERAL)
        with pytest.raises(ChannelUnreadableError):
            await server.message(GENERAL, second.id)

    asyncio.run(run())
