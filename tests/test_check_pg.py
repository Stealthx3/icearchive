"""The check after a stop: everything stored is compared with the server (``docs/design``)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import timedelta
from functools import partial

import pytest

from icearchive.capture import check as check_module
from icearchive.capture.check import Check
from icearchive.capture.reader import MAX_TRIES, Outcome, Report
from icearchive.capture.source import RateLimitedError, SourceUnavailableError
from icearchive.model import Channel
from icearchive.store.archive import Archive
from icearchive.store.checks import Checks
from tests.fixture_source import Crash, FixtureSource
from tests.pg import Conn
from tests.synthetic import ALEX, GENERAL, GUILD, MEDIA, ROBIN, SAM, T0, image, message
from tests.test_backfill_pg import (
    GENERAL_CH,
    MEDIA_CH,
    THREAD,
    Clock,
    Runner,
    StoppingArchive,
    _reset,
    contents,
    make_server,
    odd_id,
    raw_server,
    spoil,
)

pytestmark = pytest.mark.pg
FIRST_PAGE = 3  # the requests of a check: intent, channels, the newest page


@pytest.fixture
def start(archive: Archive) -> Runner:
    """The backfill, to fill the archive."""
    return Runner(archive.blobs)


class CheckRunner(Runner):
    def __call__(
        self,
        server: FixtureSource,
        listed: Sequence[int] = (GENERAL,),
        clock: Clock | None = None,
        open_archive: Callable[[], Archive] | None = None,
        at: int = 1000,
    ) -> Report:
        server.now = T0 + timedelta(minutes=at)
        run = Check(server, open_archive or self.open, listed, clock or Clock()).run()
        return asyncio.run(asyncio.wait_for(run, 30))


@pytest.fixture
def check(archive: Archive) -> CheckRunner:
    return CheckRunner(archive.blobs)


def truth(server: FixtureSource, channel_id: int = GENERAL) -> dict[int, object]:
    return {m.id: m.content for m in server.current(channel_id)}


def remove(server: FixtureSource, *ids: int, channel_id: int = GENERAL) -> None:
    server.delete(*[m for m in server.current(channel_id) if m.id in ids])


def owed(archive: Archive, channel_id: int = GENERAL) -> bool:
    return Checks(archive).state(channel_id).owed_since is not None


# ---------- what happened during a stop ----------


@pytest.mark.parametrize(
    "gone", [(1,), (6,), (3,), (4, 5), (1, 6), (2, 3, 4, 5), (1, 2, 3, 4, 5, 6)]
)
@pytest.mark.parametrize("page", [1, 2, 100])
def test_deletions_during_a_stop(
    archive: Archive, start: Runner, check: CheckRunner, gone: tuple[int, ...], page: int
) -> None:
    server = make_server()
    start(server)
    remove(server, *gone)
    server.short_pages = page
    report = check(server)
    assert report.ended_early is None
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert report.messages_deleted == {GENERAL: len(gone)}
    assert contents(archive, GENERAL) == truth(server)
    assert not owed(archive)


@pytest.mark.parametrize("page", [2, 3])
@pytest.mark.parametrize("gone", [*((n,) for n in range(1, 8)), *((n, n + 1) for n in range(1, 7))])
def test_a_deletion_at_the_edge_of_a_page(
    archive: Archive, start: Runner, check: CheckRunner, page: int, gone: tuple[int, ...]
) -> None:
    """Pages don't overlap. Each message is once the last of a page or the first of the next, and
    so is each pair. What lies below the newest page is deleted while that page is on its way."""
    server = make_server(messages=7)
    start(server)
    server.short_pages = page
    if max(gone) < 8 - page:  # the lowest of the newest page
        server.during(server.requests + FIRST_PAGE, lambda: remove(server, *gone))
    else:
        remove(server, *gone)
    report = check(server)
    assert report.messages_deleted == {GENERAL: len(gone)}
    assert contents(archive, GENERAL) == truth(server)


def test_edits_and_new_messages_during_a_stop(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    server = make_server()
    pic, other = image(5001), image(5002)
    seven = server.post(message(7, attachments=(pic, other)))
    start(server)
    server.edit(server.current(GENERAL)[0], "the first, edited")
    server.edit(seven, "one file less", keep=[5002])
    server.post(message(8, author=ROBIN))
    check(server)
    assert contents(archive, GENERAL) == truth(server)
    assert archive.read_attachment(5001) is None
    assert archive.read_attachment(5002) is not None


def test_nothing_happened(archive: Archive, start: Runner, check: CheckRunner) -> None:
    """Then it only reads pages: it asks for no single message."""
    server = make_server()
    start(server)
    asked = len(server.log)
    report = check(server)
    assert report.messages_deleted == {}
    assert not [q for q in server.log[asked:] if q.startswith("message")]
    assert contents(archive, GENERAL) == truth(server)


def test_more_stored_messages_than_are_read_at_once(
    archive: Archive, start: Runner, check: CheckRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server(messages=12)
    start(server)
    monkeypatch.setattr(check_module, "STORED_AT_ONCE", 3)
    remove(server, 1, 2, 3, 4, 5, 6, 7, 11)
    server.short_pages = 100
    report = check(server)
    assert report.messages_deleted == {GENERAL: 8}
    assert contents(archive, GENERAL) == truth(server)


def test_a_check_ends_where_the_backfill_has_not_been(archive: Archive, check: CheckRunner) -> None:
    """What was never read isn't missing. The backfill brings it."""
    server = make_server()
    archive.save_message(server.current(GENERAL)[5], "live")
    remove(server, 6)
    assert check(server).messages_deleted == {GENERAL: 1}
    assert not owed(archive)
    assert not archive.cursor(GENERAL).backfill_done


# ---------- what isn't a deletion ----------


def test_a_page_with_a_hole(archive: Archive, start: Runner, check: CheckRunner) -> None:
    server = make_server()
    start(server)
    server.left_out = {1, 4}
    server.edit(server.current(GENERAL)[3], "edited, and left out")
    report = check(server)
    assert report.messages_deleted == {}
    assert report.holes == 2
    assert contents(archive, GENERAL) == truth(server)
    assert not owed(archive)


@pytest.mark.parametrize("how", ["lose_access", "hide_history"])
@pytest.mark.parametrize("request_no", [FIRST_PAGE, FIRST_PAGE + 1])
def test_the_permission_goes_before_or_after_the_question(
    archive: Archive, start: Runner, check: CheckRunner, how: str, request_no: int
) -> None:
    server = make_server()
    start(server)
    before = contents(archive, GENERAL)
    remove(server, 6)
    server.short_pages = 100
    server.during(server.requests + request_no, lambda: getattr(server, how)(GENERAL))
    report = check(server)
    assert report.channels == {GENERAL: Outcome.UNREADABLE}
    assert contents(archive, GENERAL) == before
    assert owed(archive)
    assert Checks(archive).state(GENERAL).unreadable_since is not None
    server.regain_access(GENERAL)
    server.hide_history(GENERAL, hidden=False)
    assert check(server).messages_deleted == {GENERAL: 1}
    assert contents(archive, GENERAL) == truth(server)
    assert Checks(archive).state(GENERAL).unreadable_since is None


def test_an_outage_removes_nothing(archive: Archive, start: Runner, check: CheckRunner) -> None:
    server = make_server()
    start(server)
    before = contents(archive, GENERAL)
    remove(server, 6)
    for n in range(MAX_TRIES):
        server.fail(server.requests + FIRST_PAGE + 1 + n, SourceUnavailableError(503))
    assert check(server).channels == {GENERAL: Outcome.FAILED}
    assert contents(archive, GENERAL) == before
    assert owed(archive)
    server.fail(server.requests + FIRST_PAGE + 1, RateLimitedError(3))
    assert check(server).messages_deleted == {GENERAL: 1}


def test_an_answer_about_another_message(
    archive: Archive, start: Runner, check: CheckRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server()
    start(server)
    before = contents(archive, GENERAL)
    remove(server, 3, 6)
    ask = server.message
    monkeypatch.setattr(server, "message", lambda channel_id, _: ask(channel_id, 3))
    assert check(server).channels == {GENERAL: Outcome.FAILED}
    assert contents(archive, GENERAL) == before


@pytest.mark.parametrize("request_no", [None, 1, 2, FIRST_PAGE, FIRST_PAGE + 1])
def test_without_the_intent_nothing_is_lost(
    archive: Archive, start: Runner, check: CheckRunner, request_no: int | None
) -> None:
    """Every message looks as if it had been emptied, and every file as if it had been removed."""
    server = make_server()
    server.post(message(7, attachments=(image(5001),)))
    start(server)
    before = contents(archive, GENERAL)
    server.edit(server.current(GENERAL)[6], "edited")
    server.left_out = {7}  # so that it is asked for on its own
    if request_no is None:
        server.content_intent = False
    else:
        server.during(
            server.requests + request_no, lambda: setattr(server, "content_intent", False)
        )
    assert check(server).ended_early is not None
    assert contents(archive, GENERAL) in (before, {**before, 7: "edited"})
    assert archive.read_attachment(5001) is not None
    assert owed(archive)


def test_the_intent_comes_back_only_for_the_question(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    """Blank, then the intent is there, then blank again without it: still not emptied."""
    server = make_server()
    server.post(message(7, attachments=(image(5001),)))
    start(server)
    before = contents(archive, GENERAL)
    server.edit(server.current(GENERAL)[6], "edited")
    server.left_out = {7}
    # After the newest page: the message, the intent, the message again, the intent again.
    for n, there in ((0, False), (1, True), (2, False)):
        server.during(
            server.requests + FIRST_PAGE + n,
            partial(setattr, server, "content_intent", there),
        )
    asked = len(server.log)
    assert check(server).ended_early is not None
    one, intent = f"message {GENERAL} 7", "may see content"
    assert server.log[asked + FIRST_PAGE :] == [one, intent, one, intent]
    assert contents(archive, GENERAL) == before
    assert archive.read_attachment(5001) is not None


def test_a_message_that_was_really_emptied(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    server = make_server()
    start(server)
    server.edit(server.current(GENERAL)[2], "")
    server.edit(server.current(GENERAL)[3], "")
    server.left_out = {4}
    check(server)
    assert contents(archive, GENERAL) == truth(server)


# ---------- messages nobody understands ----------


def test_malformed_messages_are_there(archive: Archive, start: Runner, check: CheckRunner) -> None:
    """Three on a page stop the backfill. A check goes on: older deletions must still be found."""
    server = raw_server(GENERAL_CH, messages=6)
    start(server)
    server.short_pages = 3
    odd = spoil(server, GENERAL, 4, 5, 6)
    remove(server, odd_id(GENERAL, 1))
    report = check(server)
    assert report.channels == {GENERAL: Outcome.NOT_UNDERSTOOD}
    assert report.messages_refused == {GENERAL: 3}
    assert report.messages_outdated == {GENERAL: tuple(odd)}
    assert report.messages_deleted == {GENERAL: 1}
    assert [archive.read_message(mid) for mid in odd] == [
        {"withheld": True, "until_understood": True}
    ] * 3
    assert owed(archive)  # one more check, since these were noticed in this one
    again = check(server)
    assert again.channels == {GENERAL: Outcome.NOT_UNDERSTOOD}  # also if that is known already
    assert not owed(archive)  # but it must come to an end
    server.spoiled.clear()
    assert check(server).channels == {GENERAL: Outcome.FINISHED}
    assert archive.outdated_messages() == {}
    assert contents(archive, GENERAL) == truth(server)


def test_three_in_a_row_across_pages_count_too(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    server = raw_server(GENERAL_CH, messages=6)
    start(server)
    server.short_pages = 1
    spoil(server, GENERAL, 3, 4)
    assert check(server).channels == {GENERAL: Outcome.FINISHED}
    spoil(server, GENERAL, 5)
    assert check(server).channels == {GENERAL: Outcome.NOT_UNDERSTOOD}


def test_a_check_does_not_let_the_backfill_pass_them(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    """Reading what is new still stops in front of them, also after a check has seen them."""
    server = raw_server(GENERAL_CH, messages=3)
    start(server)
    newest = archive.cursor(GENERAL).newest
    for n in (4, 5, 6):
        server.post(message(odd_id(GENERAL, n)))
    odd = spoil(server, GENERAL, 4, 5, 6)
    report = check(server)
    assert report.channels == {GENERAL: Outcome.NOT_UNDERSTOOD}
    assert report.messages_not_stored == {GENERAL: tuple(odd)}
    assert archive.cursor(GENERAL).newest == newest
    assert start(server).channels == {GENERAL: Outcome.FAILED}
    assert archive.cursor(GENERAL).newest == newest


def test_a_message_that_was_passed_is_read_again(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    server = raw_server(GENERAL_CH, messages=6)
    two, five = spoil(server, GENERAL, 2, 5)
    start(server)
    assert archive.refused_messages() == {GENERAL: (two, five)}
    server.spoiled.clear()
    server.left_out = {two}  # asked for by its ID
    remove(server, five)
    check(server)
    assert archive.refused_messages() == {}
    assert contents(archive, GENERAL) == truth(server)


# ---------- the channel ----------


def test_a_channel_off_the_list(archive: Archive, start: Runner, check: CheckRunner) -> None:
    """It loses what was deleted and gets newer versions, but nothing the archive doesn't have."""
    server = make_server()
    start(server)
    stored = archive.stored_ids(GENERAL)
    remove(server, 2)
    server.edit(server.current(GENERAL)[0], "edited")
    server.post(message(8))
    assert check(server, ()).messages_deleted == {GENERAL: 1}
    now = contents(archive, GENERAL)
    assert sorted(now) == [mid for mid in stored if mid != 2]
    assert now[1] == "edited"


def test_a_deleted_channel(archive: Archive, start: Runner, check: CheckRunner) -> None:
    server = make_server(GENERAL_CH, MEDIA_CH)
    start(server, (GENERAL, MEDIA))
    server.delete_channel(GENERAL)
    report = check(server, (GENERAL, MEDIA))
    assert report.channels.get(GENERAL) is Outcome.DELETED
    assert archive.stored_ids(GENERAL) == []


def test_a_channel_that_cannot_be_read_holds_up_no_other(
    archive: Archive, start: Runner, check: CheckRunner
) -> None:
    server = make_server(GENERAL_CH, MEDIA_CH)
    server.post(message(21, channel=MEDIA))
    server.post(message(22, channel=MEDIA))
    start(server, (GENERAL, MEDIA))
    server.lose_access(GENERAL)
    remove(server, 21, channel_id=MEDIA)
    report = check(server, (GENERAL, MEDIA))
    assert report.channels == {GENERAL: Outcome.UNREADABLE, MEDIA: Outcome.FINISHED}
    assert archive.stored_ids(MEDIA) == [22]
    assert len(archive.stored_ids(GENERAL)) == 6


# ---------- after a restore ----------


@pytest.mark.parametrize("now", ["renamed", "the same", "not in the list"])
def test_a_threads_name_after_a_restore(
    archive: Archive, start: Runner, check: CheckRunner, now: str
) -> None:
    server = raw_server(GENERAL_CH, THREAD)
    server.post(message(odd_id(THREAD.id, 50), author=ROBIN, channel=THREAD.id))
    start(server, (GENERAL,))
    start(server, (GENERAL,))
    assert archive.channel_name(THREAD.id) == "a thread"
    Checks(archive).restored()
    assert archive.channel_name(THREAD.id) is None
    if now == "renamed":
        server._channels[THREAD.id] = Channel(
            THREAD.id, GUILD, "Lunch", "thread", GENERAL, private=False, owner_id=ROBIN.id
        )
    elif now == "not in the list":
        server.hide_from_list = {THREAD.id}
    check(server)
    expected = {"renamed": "Lunch", "the same": "a thread", "not in the list": None}
    assert archive.channel_name(THREAD.id) == expected[now]
    assert not owed(archive, THREAD.id)  # its messages are shown all the same
    assert None not in contents(archive, THREAD.id).values()


# ---------- a stop in the middle ----------


def test_a_gap_inside_a_check(archive: Archive, start: Runner, check: CheckRunner) -> None:
    """It neither restarts the check nor counts as covered: one more full check follows."""
    server = make_server()
    start(server)
    asked = len(server.log)

    def gap() -> None:
        remove(server, 6)  # above the position by now
        Checks(archive).owe()

    server.during(server.requests + FIRST_PAGE + 1, gap)
    check(server)
    pages = [q for q in server.log[asked:] if q.startswith("before")]
    assert len(pages) == len(set(pages)) + 1  # only the last, empty one twice
    assert 6 in archive.stored_ids(GENERAL)
    assert owed(archive)
    check(server)
    assert contents(archive, GENERAL) == truth(server)
    assert not owed(archive)


def _after_a_stop(conn: Conn, archive: Archive, start: Runner) -> FixtureSource:
    """An archive that is behind its server in every way a check has to find."""
    _reset(conn, archive)
    server = make_server()
    server.post(message(7, author=SAM, attachments=(image(5001), image(5002))))
    start(server)
    remove(server, 1, 4)
    server.edit(server.current(GENERAL)[0], "edited")
    server.edit(server.current(GENERAL)[-1], "one file less", keep=[5002])
    server.post(message(8, author=ALEX))
    server.left_out = {3}
    return server


def test_a_stop_at_every_request_and_every_write(archive: Archive, pg_conn: Conn) -> None:
    start, check = Runner(archive.blobs), CheckRunner(archive.blobs, StoppingArchive)
    StoppingArchive.stop, StoppingArchive.writes = None, 0

    def finished(server: FixtureSource, where: str) -> None:
        StoppingArchive.stop = None
        in_the_middle = Checks(archive).state(GENERAL).running
        report = check(server)
        assert report.channels == {GENERAL: Outcome.FINISHED}, where
        assert contents(archive, GENERAL) == truth(server), where
        assert archive.read_attachment(5001) is None, where
        assert archive.read_attachment(5002) is not None, where
        # The stop was a gap of its own, so a check it interrupted is followed by one more.
        assert owed(archive) == in_the_middle, where
        if in_the_middle:
            check(server)
            assert not owed(archive), where
            assert contents(archive, GENERAL) == truth(server), where

    server = _after_a_stop(pg_conn, archive, start)
    asked = server.requests
    finished(server, "undisturbed")
    requests, writes = server.requests - asked, StoppingArchive.writes
    assert requests > 8
    assert writes > 8
    for n in range(1, requests + 1):
        server = _after_a_stop(pg_conn, archive, start)
        server.fail(server.requests + n, Crash())
        with pytest.raises(Crash):
            check(server)
        assert owed(archive), f"request {n}"
        finished(server, f"request {n}")
    for n in range(1, writes + 1):
        for moment in ("before", "inside", "after"):
            server = _after_a_stop(pg_conn, archive, start)
            StoppingArchive.stop, StoppingArchive.writes = (n, moment), 0
            with pytest.raises(Crash):
                check(server)
            finished(server, f"write {n}, {moment}")


def test_a_backfill_and_a_check_do_not_run_at_once(archive: Archive, check: CheckRunner) -> None:
    """Each would store what the other is just comparing."""
    archive.claim_reading()
    server = make_server()
    assert check(server).ended_early == "another process is reading into this store"
    assert server.log == []
