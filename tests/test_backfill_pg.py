"""The backfill, from the fixture source into a real PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from icearchive.capture import reader
from icearchive.capture.backfill import Backfill
from icearchive.capture.reader import Outcome, Report
from icearchive.capture.source import (
    AttachmentGoneError,
    ChannelGoneError,
    RateLimitedError,
    SourceUnavailableError,
)
from icearchive.model import Channel, Guild, Message
from icearchive.policy import CapturePolicy
from icearchive.store.archive import Archive, Keyring, StoreError, snowflake_time
from icearchive.store.blobs import BlobStore
from tests.fixture_source import Crash, FixtureSource
from tests.pg import KEYRING, PAYLOAD, TEST_DSN, Conn, blob_files, count
from tests.raw_source import RawSource
from tests.synthetic import ALEX, BOT, GENERAL, GUILD, MEDIA, ROBIN, SAM, T0, image, message

pytestmark = pytest.mark.pg
GENERAL_CH = Channel(GENERAL, GUILD, "general")
MEDIA_CH = Channel(MEDIA, GUILD, "media")
THREAD = Channel(
    GENERAL + 500, GUILD, "a thread", "thread", GENERAL, private=False, owner_id=ROBIN.id
)
PRIVATE = Channel(MEDIA + 500, GUILD, "a circle", "thread", MEDIA, private=True, owner_id=ROBIN.id)
# With only GENERAL listed: 1 the intent, 2 guild, 3 channels, 4 the first page, 5 what comes after.
FIRST_PAGE = 4


def make_server(*channels: Channel, messages: int = 6) -> FixtureSource:
    server = FixtureSource(Guild(GUILD, "Example Server"), channels or (GENERAL_CH,))
    server.short_pages = 2
    for mid in range(1, messages + 1):
        server.post(message(mid, author=(ALEX, SAM)[mid % 2]))
    return server


class Clock:
    """Instead of waiting: writes down how long, and may do something meanwhile."""

    def __init__(self, then: Callable[[int], object] = lambda n: None) -> None:
        self.waits: list[float] = []
        self._then = then

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        self._then(len(self.waits))


@dataclass
class Runner:
    """Starts the backfill like a new process: a new connection, nothing in memory."""

    blobs: BlobStore
    kind: type[Archive] = Archive

    def open(self) -> Archive:
        return self.kind(psycopg.connect(TEST_DSN), KEYRING, self.blobs)

    def __call__(
        self,
        server: FixtureSource,
        listed: Sequence[int] = (GENERAL,),
        clock: Clock | None = None,
        open_archive: Callable[[], Archive] | None = None,
        at: int = 1000,
    ) -> Report:
        server.now = T0 + timedelta(minutes=at)
        run = Backfill(
            server, open_archive or self.open, listed, clock or Clock(), lambda: server.now
        ).run()
        return asyncio.run(asyncio.wait_for(run, 30))


@pytest.fixture
def start(archive: Archive) -> Runner:
    return Runner(archive.blobs)


def contents(archive: Archive, channel_id: int) -> dict[int, object]:
    return {
        mid: (archive.read_message(mid) or {}).get("content")
        for mid in archive.stored_ids(channel_id)
    }


def assert_complete(archive: Archive, server: FixtureSource, channel_id: int = GENERAL) -> None:
    truth = server.current(channel_id)
    assert contents(archive, channel_id) == {m.id: m.content for m in truth}
    assert archive.files_missing(channel_id) == []
    assert archive.cursor(channel_id).backfill_done


# ---------- first of all ----------


def put_old_keys_back(conn: Conn) -> None:
    """The newest keystore backup is from before Sam left and came back."""
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("DELETE FROM keystore.author_keys")
        conn.execute("INSERT INTO keystore.author_keys SELECT * FROM kept")


@pytest.mark.parametrize("back", [True, False])
def test_an_old_key_goes_before_anything_is_stored(
    archive: Archive, start: Runner, pg_conn: Conn, back: bool
) -> None:
    """Whatever were sealed with it would keep it, and with it older archive backups readable."""
    archive.save_profile(SAM)
    pg_conn.execute("UPDATE keystore.author_keys SET created_at = %s", (T0 - timedelta(days=9),))
    pg_conn.execute("CREATE TEMP TABLE kept AS TABLE keystore.author_keys")
    old = pg_conn.execute("SELECT key_id FROM kept").fetchone()
    archive.opt_out(SAM.id)
    if back:
        archive.opt_in(SAM.id, T0)
    put_old_keys_back(pg_conn)
    start(make_server())
    assert len(archive.stored_ids(GENERAL)) == (6 if back else 3)
    alive = pg_conn.execute(
        "SELECT wrapped_key IS NOT NULL FROM keystore.author_keys WHERE key_id = %s", old
    ).fetchone()
    assert alive == (False,)


def test_nothing_is_stored_before_who_left_is_gone(
    archive: Archive, start: Runner, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(self: Archive) -> int:
        raise StoreError("no")

    monkeypatch.setattr(Archive, "remove_who_left", fails)
    assert start(make_server()).ended_early == "no"
    assert count(pg_conn, "SELECT count(*) FROM messages") == 0
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 0
    assert count(pg_conn, "SELECT count(*) FROM capture_cursors") == 0


# ---------- the plain case ----------


def test_a_whole_channel(archive: Archive, start: Runner) -> None:
    server = make_server()
    pic = image(5001)
    server.post(message(7, attachments=(pic,)), {pic.id: b"P" * 1024})
    report = start(server)
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert_complete(archive, server)
    assert archive.read_attachment(5001) == b"P" * 1024
    assert archive.read_profile(ALEX.id) == ALEX.profile()


def test_a_second_run_catches_up_and_repeats_nothing(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = make_server()
    server.post(message(7, attachments=(image(5001),)))
    start(server)
    asked = len(server.log)
    for mid in (8, 9, 10):
        server.post(message(mid, author=ROBIN))
    start(server)
    assert_complete(archive, server)
    again = server.log[asked:]
    assert not [q for q in again if q.startswith(("before", "file"))]
    assert count(pg_conn, "SELECT count(*) FROM author_profiles") == 3


def test_empty_channel_then_its_first_message(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    assert start(server).channels == {GENERAL: Outcome.FINISHED}
    server.post(message(1))
    start(server)
    assert_complete(archive, server)


def test_threads_and_the_names_of_known_starters(archive: Archive, start: Runner) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(THREAD.id))  # the message the thread was started from
    server.post(message(20, author=ROBIN, channel=THREAD.id))
    start(server)
    assert_complete(archive, server, THREAD.id)
    assert archive.channel_name(THREAD.id) == "a thread"


def test_listed_private_thread_brings_nothing_of_its_channel(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = FixtureSource(Guild(GUILD, "Example Server"), [MEDIA_CH, PRIVATE])
    server.post(message(1, channel=MEDIA))
    server.post(message(2, channel=PRIVATE.id))
    report = start(server, [PRIVATE.id])
    assert report.channels == {PRIVATE.id: Outcome.FINISHED}
    assert_complete(archive, server, PRIVATE.id)
    assert archive.stored_ids(MEDIA) == []
    assert f"before {MEDIA} None" not in server.log
    rows = pg_conn.execute(
        "SELECT channel_id, archived FROM channels WHERE channel_id >= %s ORDER BY 1", (MEDIA,)
    ).fetchall()
    assert rows == [(MEDIA, False), (PRIVATE.id, True)]


def test_missing_and_unlisted_channels(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server()
    assert start(server, [GENERAL, 77]).missing == (77,)
    start(server, [])
    assert archive.stored_ids(GENERAL) != []  # taken off the list: kept, not captured any more
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE archived") == 0


def test_bots_are_left_out_without_asking_for_their_files(archive: Archive, start: Runner) -> None:
    server = make_server()
    server.post(message(7, author=BOT, attachments=(image(5001),)))
    start(server)
    assert 7 not in archive.stored_ids(GENERAL)
    assert not [q for q in server.log if q.startswith("file")]


# ---------- while a page is on its way ----------


def test_deleted_before_its_page_is_stored(archive: Archive, start: Runner) -> None:
    server = make_server()
    msg = server.current(GENERAL)[-1]

    def meanwhile() -> None:
        server.delete(msg)
        archive.delete_message(msg.id, GENERAL)

    server.during(FIRST_PAGE, meanwhile)
    start(server)
    assert_complete(archive, server)


def test_edited_before_its_page_is_stored(archive: Archive, start: Runner) -> None:
    server = make_server()
    msg = server.current(GENERAL)[-1]

    def meanwhile() -> None:
        new = server.edit(msg, "the new words")
        assert new.edited_at is not None
        archive.save_message(new, "live")

    server.during(FIRST_PAGE, meanwhile)
    start(server)
    assert contents(archive, GENERAL)[msg.id] == "the new words"
    assert_complete(archive, server)


def test_edited_and_deleted_before_its_page_is_stored(archive: Archive, start: Runner) -> None:
    server = make_server()
    msg = server.current(GENERAL)[-1]

    def meanwhile() -> None:
        new = server.edit(msg, "the last words")
        assert new.edited_at is not None
        archive.save_message(new, "live")
        server.delete(new)
        archive.delete_message(msg.id, GENERAL)

    server.during(FIRST_PAGE, meanwhile)
    start(server)
    assert archive.read_message(msg.id) is None
    assert_complete(archive, server)


def test_opt_out_in_the_middle(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    for mid in range(1, 7):
        author = (ALEX, SAM)[mid % 2]
        server.post(message(mid, author=author, attachments=(image(5000 + mid),)))
    # Each message of the first page (6 and 5) also asks for its file: requests 5 and 6.
    server.during(6, lambda: archive.opt_out(SAM.id))
    start(server)
    assert archive.stored_ids(GENERAL) == [2, 4, 6]  # 5 was SAM's, and stored before
    assert archive.places(GENERAL) == [0, 2, 4]
    assert "file 5003" not in server.log
    assert "file 5001" not in server.log


def test_erasure_in_the_middle(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server()
    server.during(FIRST_PAGE + 1, lambda: archive.erase(SAM.id))
    start(server)
    assert archive.stored_ids(GENERAL) == [2, 4, 6]
    assert archive.places(GENERAL) == [0, 2, 4]
    assert count(pg_conn, "SELECT count(*) FROM authors WHERE author_id = %s", SAM.id) == 0
    assert archive.read_profile(SAM.id) is None


def test_channel_deleted_halfway(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.during(FIRST_PAGE + 1, lambda: server.delete_channel(GENERAL))
    report = start(server)
    assert report.channels == {GENERAL: Outcome.DELETED, THREAD.id: Outcome.DELETED}
    assert archive.stored_ids(GENERAL) == []
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 4  # the two pages it had


def test_messages_posted_meanwhile(archive: Archive, start: Runner) -> None:
    server = make_server()
    server.during(FIRST_PAGE + 1, lambda: server.post(message(50)))
    start(server)
    assert_complete(archive, server)


def test_a_page_is_stored_before_its_files_are_fetched(archive: Archive, start: Runner) -> None:
    """A page is a snapshot that gets older while files are on their way."""
    server = make_server(messages=0)
    for mid in (1, 2):
        server.post(message(mid, attachments=(image(5000 + mid),)))
    seen: list[list[int]] = []
    server.during(FIRST_PAGE + 1, lambda: seen.append(archive.stored_ids(GENERAL)))
    start(server)
    assert server.log[FIRST_PAGE].startswith("file")
    assert seen == [[1, 2]]
    assert_complete(archive, server)


def test_file_link_expired_or_file_gone(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))
    server.post(message(2, attachments=(image(5002), image(5003))))
    server.during(FIRST_PAGE, server.expire_links)
    start(server)
    assert_complete(archive, server)
    msg = server.post(message(3, attachments=(image(5004),)))
    server.during(server.requests + 4, lambda: server.edit(msg, "without the picture", keep=[]))
    start(server)
    assert archive.read_attachment(5004) is None


# ---------- permissions and deletions ----------


@pytest.mark.parametrize("request_number", [0, FIRST_PAGE + 1])
def test_empty_pages_without_the_permission_finish_nothing(
    archive: Archive, start: Runner, request_number: int
) -> None:
    """Discord answers with an empty page, not an error: before the first page, or later."""
    server = make_server()
    if request_number:
        server.during(request_number, lambda: server.hide_history(GENERAL))
    else:
        server.hide_history(GENERAL)
    assert start(server).channels == {GENERAL: Outcome.UNREADABLE}
    assert not archive.cursor(GENERAL).backfill_done
    server.hide_history(GENERAL, hidden=False)
    assert start(server).channels == {GENERAL: Outcome.FINISHED}
    assert_complete(archive, server)


def test_permission_back_just_after_an_empty_page(archive: Archive, start: Runner) -> None:
    """The page was empty for want of the permission, but it is there again when asked for."""
    server = make_server()

    def lose_it() -> None:
        server.hide_history(GENERAL)

    def get_it_back() -> None:
        server.hide_history(GENERAL, hidden=False)

    server.during(FIRST_PAGE, lose_it)  # the next is empty, then it asks for the permission
    server.during(FIRST_PAGE + 1, get_it_back)
    start(server)
    assert_complete(archive, server)


def test_lost_access_removes_nothing(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server()
    server.during(FIRST_PAGE, lambda: server.lose_access(GENERAL))
    assert start(server).channels == {GENERAL: Outcome.UNREADABLE}
    assert start(server).missing == (GENERAL,)  # not even listed now
    assert archive.stored_ids(GENERAL) == [5, 6]
    assert archive.open_channels() == [GENERAL]
    server.regain_access(GENERAL)
    start(server)
    assert_complete(archive, server)


def test_channel_deleted_while_capture_was_stopped(archive: Archive, start: Runner) -> None:
    server = make_server(GENERAL_CH, MEDIA_CH)
    server.post(message(30, channel=MEDIA))
    start(server, [GENERAL, MEDIA])
    server.delete_channel(GENERAL)
    start(server, [GENERAL, MEDIA])
    assert archive.stored_ids(GENERAL) == []
    assert archive.open_channels() == [MEDIA]
    assert_complete(archive, server, MEDIA)


@pytest.fixture
def held(archive: Archive) -> Iterator[Conn]:
    """A long write in the channel, such as a large file's, that holds a deletion off."""
    conn = psycopg.connect(TEST_DSN)
    try:
        yield conn
    finally:
        conn.close()


def _impatient(start: Runner) -> Callable[[], Archive]:
    def open_archive() -> Archive:
        a = start.open()
        a.conn.execute("SET lock_timeout = '50ms'")
        return a

    return open_archive


def _hold(conn: Conn) -> None:
    conn.execute("SELECT 1 FROM channels WHERE channel_id = %s FOR KEY SHARE", (GENERAL,))


def _patient(n: int) -> None:
    assert n < 60, "one deletion must not hold up everything else for good"


def test_a_deletion_that_cannot_be_written_yet_holds_nothing_up(
    archive: Archive, start: Runner, held: Conn
) -> None:
    """A long write holds it off: the other channels are read, then it is tried once more."""
    server = make_server(GENERAL_CH, MEDIA_CH)
    server.post(message(30, channel=MEDIA))

    def meanwhile() -> None:
        _hold(held)
        server.delete_channel(GENERAL)

    server.during(FIRST_PAGE, meanwhile)
    # then: gone; not in a fresh list either; and the next channel's first page
    server.during(FIRST_PAGE + 3, held.rollback)
    report = start(server, [GENERAL, MEDIA], clock=Clock(_patient), open_archive=_impatient(start))
    assert report.channels == {GENERAL: Outcome.DELETED, MEDIA: Outcome.FINISHED}
    assert report.deletions_not_written == ()
    assert archive.open_channels() == [MEDIA]


def test_a_deletion_never_written_is_reported_and_found_again(
    archive: Archive, start: Runner, held: Conn
) -> None:
    server = make_server()

    def meanwhile() -> None:
        _hold(held)
        server.delete_channel(GENERAL)

    server.during(FIRST_PAGE, meanwhile)
    clock = Clock(_patient)
    report = start(server, clock=clock, open_archive=_impatient(start))
    assert report.channels == {GENERAL: Outcome.DELETION_NOT_WRITTEN}
    assert report.deletions_not_written == (GENERAL,)
    assert sum(clock.waits) > 300  # longer than any write may take
    assert len(clock.waits) == reader.MARK_TRIES - 1  # and one single try at the end
    held.rollback()
    start(server)
    assert archive.open_channels() == []


def test_a_permanent_error_is_not_waited_for(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted deletions too: the first one failing doesn't stop the second."""
    server = make_server(GENERAL_CH, MEDIA_CH)
    server.post(message(30, channel=MEDIA))
    start(server, [GENERAL, MEDIA])
    for channel in (GENERAL, MEDIA):
        archive._mark_channel_deleted(channel)
    redact = Archive.redact_channel

    def refuse_general(self: Archive, channel_id: int) -> int | None:
        if channel_id == GENERAL:
            raise StoreError("database error 42501", "42501")
        return redact(self, channel_id)

    monkeypatch.setattr(Archive, "redact_channel", refuse_general)
    clock = Clock(_patient)
    report = start(server, [], clock=clock)
    assert archive.stored_ids(MEDIA) == []
    assert archive.stored_ids(GENERAL) != []
    assert report.deletions_not_written == (GENERAL,)
    assert clock.waits == []


def test_waits_stay_finite() -> None:
    assert reader._wait(5000) == reader.MAX_WAIT


def test_one_wrong_answer_does_not_remove_a_channel(archive: Archive, start: Runner) -> None:
    """ "Gone" from the history, but still in the list of channels."""
    server = make_server()
    server.fail(FIRST_PAGE + 1, ChannelGoneError(GENERAL))
    assert start(server).channels == {GENERAL: Outcome.UNREADABLE}
    assert archive.stored_ids(GENERAL) == [5, 6]
    start(server)
    assert_complete(archive, server)


def test_an_answer_about_another_channel_removes_nothing(archive: Archive, start: Runner) -> None:
    server = make_server(GENERAL_CH, MEDIA_CH)
    server.post(message(30, channel=MEDIA))
    start(server, [MEDIA])
    server.lose_access(MEDIA)  # not in the list of channels
    server.fail(server.requests + FIRST_PAGE + 1, ChannelGoneError(MEDIA))
    start(server)
    assert archive.stored_ids(MEDIA) == [30]


def test_a_restart_before_the_deletion_was_marked(
    archive: Archive, start: Runner, held: Conn
) -> None:
    server = make_server()

    def meanwhile() -> None:
        _hold(held)
        server.delete_channel(GENERAL)

    def stop(n: int) -> None:
        raise Crash

    server.during(FIRST_PAGE, meanwhile)
    with pytest.raises(Crash):
        start(server, clock=Clock(stop), open_archive=_impatient(start))
    assert archive.open_channels() == [GENERAL]  # nothing remembers it
    held.rollback()
    start(server)
    assert archive.open_channels() == []
    assert archive.stored_ids(GENERAL) == []


# ---------- patience ----------


def test_rate_limits_are_waited_out(archive: Archive, start: Runner) -> None:
    server = make_server()
    limits = reader.MAX_TRIES + 3  # a rate limit is not a failure
    for n in range(FIRST_PAGE, FIRST_PAGE + limits):
        server.fail(n, RateLimitedError(7.5))
    clock = Clock()
    assert start(server, clock=clock).channels == {GENERAL: Outcome.FINISHED}
    assert clock.waits == [7.5] * limits
    assert_complete(archive, server)


def test_an_outage_ends_the_channel_for_this_run_only(archive: Archive, start: Runner) -> None:
    server = make_server()
    for n in range(FIRST_PAGE + 1, FIRST_PAGE + 1 + reader.MAX_TRIES):
        server.fail(n, SourceUnavailableError(503))
    clock = Clock()
    assert start(server, clock=clock).channels == {GENERAL: Outcome.FAILED}
    assert clock.waits == [1, 2, 4, 8, 16, 32, 64]
    assert archive.stored_ids(GENERAL) == [5, 6]
    assert start(server).channels == {GENERAL: Outcome.FINISHED}
    assert_complete(archive, server)


def test_a_lost_database_connection_is_replaced(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    opened: list[Archive] = []

    def open_archive() -> Archive:
        opened.append(start.open())
        return opened[-1]

    def cut() -> None:
        pid = opened[-1].conn.info.backend_pid
        pg_conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))

    server = make_server()
    server.during(FIRST_PAGE, cut)
    assert start(server, open_archive=open_archive).channels == {GENERAL: Outcome.FINISHED}
    assert len(opened) == 2
    assert_complete(archive, server)


def test_database_down_for_a_moment(archive: Archive, start: Runner) -> None:
    """Connecting fails twice, at the start; then everything works."""
    failures = 2

    def open_archive() -> Archive:
        nonlocal failures
        if failures:
            failures -= 1
            psycopg.connect("host=127.0.0.1 port=1 user=someone connect_timeout=1")
        return start.open()

    server = make_server()
    clock = Clock()
    report = start(server, clock=clock, open_archive=open_archive)
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert clock.waits == [1, 2]


def test_database_that_stays_down_says_nothing_about_itself(start: Runner) -> None:
    def open_archive() -> Archive:
        psycopg.connect("host=127.0.0.1 port=1 user=someone connect_timeout=1")
        raise AssertionError

    report = start(make_server(), open_archive=open_archive)
    assert report.ended_early == "database connection lost"


def test_database_down_on_a_reconnect_in_the_middle(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    opened: list[Archive] = []
    refuse = 0

    def open_archive() -> Archive:
        nonlocal refuse
        if refuse:
            refuse -= 1
            psycopg.connect("host=127.0.0.1 port=1 user=someone connect_timeout=1")
        opened.append(start.open())
        return opened[-1]

    def cut() -> None:
        nonlocal refuse
        refuse = 3
        pid = opened[-1].conn.info.backend_pid
        pg_conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))

    server = make_server()
    server.during(FIRST_PAGE, cut)
    clock = Clock()
    assert start(server, clock=clock, open_archive=open_archive).channels == {
        GENERAL: Outcome.FINISHED
    }
    assert clock.waits == [1, 2, 4, 8]  # the lost connection, then three refused ones
    assert_complete(archive, server)


# ---------- one run at a time, and a report in every case ----------


def test_only_one_run_reads_at_a_time(archive: Archive, start: Runner) -> None:
    server = make_server()
    archive.claim_reading()
    clock = Clock()
    report = start(server, clock=clock)
    assert report.ended_early == "another process is reading into this store"
    assert server.log == []
    archive.release_reading()
    assert start(server).ended_early is None
    assert_complete(archive, server)


def test_a_discord_outage_keeps_the_report(archive: Archive, start: Runner) -> None:
    """A deletion that couldn't be written is named, and tried again, without Discord."""
    server = make_server(GENERAL_CH, MEDIA_CH)
    start(server)
    archive._mark_channel_deleted(GENERAL)
    for n in range(1, reader.MAX_TRIES + 1):
        server.fail(server.requests + n, SourceUnavailableError(503))
    calls = 0
    redact = Archive.redact_channel

    def refuse_once(self: Archive, channel_id: int) -> int | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise StoreError("database error 42501", "42501")
        return redact(self, channel_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Archive, "redact_channel", refuse_once)
        report = start(server)
    assert report.ended_early == "source unavailable (status 503)"
    assert report.deletions_not_written == ()
    assert calls == 2
    assert archive.stored_ids(GENERAL) == []


def test_skipped_steps_are_reported(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Archive) -> object:
        raise StoreError("database error 42501", "42501")

    monkeypatch.setattr(Archive, "stored_channels", broken)
    report = start(make_server())
    assert report.steps_skipped == ["unlisting", "deleted channels"]
    assert report.channels == {GENERAL: Outcome.FINISHED}


def test_a_deletion_that_only_began_says_so(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server()

    def refuse(*args: object) -> int:
        raise StoreError("database error 42501", "42501")

    monkeypatch.setattr(Archive, "_redact_batches", refuse)
    server.during(FIRST_PAGE, lambda: server.delete_channel(GENERAL))
    report = start(server)
    assert report.channels == {GENERAL: Outcome.DELETION_BEGUN}
    assert report.deletions_not_written == (GENERAL,)
    assert archive.stored_ids(GENERAL) != []


def test_threads_of_a_removed_channel_cost_no_requests(archive: Archive, start: Runner) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(20, channel=THREAD.id))
    start(server)
    server.delete_channel(GENERAL)
    asked = len(server.log)
    start(server)
    assert server.log[asked:].count("channels") == 2  # the list, and one to be certain
    assert archive.open_channels() == []


# ---------- one bad message or file ----------


def test_a_message_the_database_refuses_is_passed_and_counted(
    archive: Archive, start: Runner
) -> None:
    server = make_server(messages=0)
    server.post(message(1))
    server.post(message(2, attachments=(replace(image(5002), width=2**40),)))
    server.post(message(3, attachments=(replace(image(5003), content_type="image/\x00"),)))
    server.post(message(4))
    clock = Clock()
    report = start(server, clock=clock)
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert report.messages_refused == {GENERAL: 2}
    assert archive.stored_ids(GENERAL) == [1, 4]
    assert clock.waits == []  # a NUL character is not a lost connection


def _due_now(conn: Conn) -> None:
    conn.execute("UPDATE attachments SET fetch_next_at = now()")


def test_one_bad_file_holds_nothing_up(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))
    server.post(message(2, attachments=(image(5002),)))
    for n in range(FIRST_PAGE + 1, FIRST_PAGE + 1 + reader.FILE_TRIES):
        server.fail(n, SourceUnavailableError(500))
    report = start(server)
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert report.files_missing == {"waiting": 1}
    assert archive.read_attachment(5001) is not None
    asked = len(server.log)
    start(server)
    assert "file 5002" not in server.log[asked:]  # not before an hour has passed
    _due_now(pg_conn)
    assert start(server).files_missing == {}
    assert archive.read_attachment(5002) is not None


def test_a_file_is_asked_for_less_and_less_often(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = make_server(messages=0)
    wrong = replace(image(5001), size=99)  # the size never matches
    server.post(message(1, attachments=(wrong,)), {5001: b"x" * 1024})
    seen = []
    for _ in range(7):
        start(server)
        seen.append(
            pg_conn.execute(
                "SELECT fetch_state, fetch_reason, round(extract(epoch FROM"
                " fetch_next_at - now()) / 3600) FROM attachments"
            ).fetchone()
        )
        _due_now(pg_conn)
    hours = [1, 24, 7 * 24, 30 * 24]
    assert seen[:4] == [("waiting", "wrong_size", h) for h in hours]
    assert [x and x[0] for x in seen[4:]] == ["given_up"] * 3
    assert server.log.count("file 5001") == 5
    assert archive.retry_files(GENERAL) == 1
    start(server)
    assert server.log.count("file 5001") == 6


def test_deleted_and_too_large_files(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server(messages=0)
    unknown = replace(image(5001), size=None)  # nobody knows how large it is
    server.post(message(1, attachments=(unknown,)), {5001: b"x" * 1024})
    msg = server.post(message(2, attachments=(replace(image(5002), size=500),)))
    server.during(FIRST_PAGE, lambda: server.edit(msg, "without it", keep=[]))
    small = Runner(archive.blobs, SmallCapArchive)
    assert small(server).files_missing == {"gone": 1, "too_large": 1}
    _due_now(pg_conn)
    asked = len(server.log)
    small(server)
    assert not [q for q in server.log[asked:] if q.startswith("file")]
    assert start(server).files_missing == {"gone": 1}  # the cap is higher now
    assert archive.read_attachment(5001) == b"x" * 1024


class SmallCapArchive(Archive):
    def __init__(self, conn: Conn, keyring: Keyring, blobs: BlobStore) -> None:
        super().__init__(conn, keyring, blobs, CapturePolicy(max_attachment_bytes=1000))


def test_a_full_disk_is_the_files_problem_only(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))

    def full(sealed: bytes) -> tuple[str, bytes]:
        raise OSError(28, "No space left on device", "/a/path")

    monkeypatch.setattr(archive.blobs, "put", full)
    report = start(server)
    assert report.channels == {GENERAL: Outcome.FINISHED}
    assert report.files_missing == {"waiting": 1}


# ---------- what is never read later ----------


def test_a_channel_back_on_the_list_starts_from_that_moment(
    archive: Archive, start: Runner
) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(7, channel=THREAD.id))
    start(server, at=10)
    start(server, [], at=20)  # taken off
    server.post(message(21))
    server.post(message(22, channel=THREAD.id))
    late = Channel(THREAD.id + 1, GUILD, "new", "thread", GENERAL, private=False)
    server.add_channel(late)
    server.post(message(23, channel=late.id))
    start(server, at=30)  # put back
    for mid, channel in ((31, GENERAL), (32, THREAD.id), (33, late.id)):
        server.post(message(mid, channel=channel))
    start(server, at=40)
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 6, 31]
    assert archive.stored_ids(THREAD.id) == [7, 32]
    assert archive.stored_ids(late.id) == [33]


def test_words_from_before_a_return_are_never_read(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    server.post(message(1, author=ALEX))
    start(server)
    back = T0 + timedelta(days=9)
    archive.opt_out(SAM.id)
    archive.opt_in(SAM.id, back)
    during = back - timedelta(hours=1)
    for mid, when in ((2, during), (3, back), (4, back + timedelta(seconds=1))):
        server.post(replace(message(mid, author=SAM), created_at=when))
    server.post(replace(message(5, author=ALEX), created_at=during))
    start(server)
    assert archive.stored_ids(GENERAL) == [1, 4, 5]
    assert archive.places(GENERAL) == [1]


def _outage(server: FixtureSource, request: int) -> None:
    """Discord stops answering at that request of the next run."""
    for n in range(reader.MAX_TRIES):
        server.fail(server.requests + request + n, SourceUnavailableError(503))


def test_a_thread_listed_itself_has_no_gap(archive: Archive, start: Runner) -> None:
    """Its channel was off the list for a while; the thread never was."""
    server = make_server(MEDIA_CH, PRIVATE, messages=0)
    server.post(message(1, channel=MEDIA))
    server.post(message(2, channel=PRIVATE.id))
    start(server, [MEDIA, PRIVATE.id], at=10)
    start(server, [PRIVATE.id], at=20)
    server.post(message(21, channel=MEDIA))
    server.during(
        server.requests + FIRST_PAGE, lambda: server.post(message(22, channel=PRIVATE.id))
    )
    start(server, [MEDIA, PRIVATE.id], at=30)
    start(server, [MEDIA, PRIVATE.id], at=40)
    assert archive.stored_ids(MEDIA) == [1]
    assert archive.stored_ids(PRIVATE.id) == [2, 22]


def test_what_was_unread_before_the_gap_is_still_read(archive: Archive, start: Runner) -> None:
    """A channel with nothing of its own, such as a forum: its threads hold everything."""
    server = make_server(GENERAL_CH, THREAD, messages=0)
    server.post(message(5, channel=THREAD.id))
    # The empty channel takes six requests, three of them for what came meanwhile; then the thread.
    server.during(FIRST_PAGE, lambda: _outage(server, 1 + 5))
    start(server, at=10)
    assert archive.stored_ids(THREAD.id) == []
    start(server, [], at=20)
    server.post(message(25, channel=THREAD.id))
    start(server, at=30)
    server.post(message(35, channel=THREAD.id))
    start(server, at=40)
    assert archive.stored_ids(THREAD.id) == [5, 35]


def test_a_channel_taken_off_before_its_first_page(archive: Archive, start: Runner) -> None:
    server = make_server(messages=5)
    _outage(server, FIRST_PAGE)
    start(server, at=10)
    assert archive.stored_ids(GENERAL) == []
    start(server, [], at=20)
    server.post(message(25))
    start(server, at=30)
    server.post(message(35))
    start(server, at=40)
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 35]


def test_put_back_and_stopped_at_any_write(archive: Archive, pg_conn: Conn) -> None:
    """Once the channel counts as put back, a stop must not make the gap longer."""
    stopping = Runner(archive.blobs, StoppingArchive)
    for nth in range(1, 40):
        _reset(pg_conn, archive)
        pg_conn.execute("TRUNCATE rights.capture_gaps, rights.off_list")
        server = make_server()
        stopping(server, at=10)
        stopping(server, [], at=20)
        StoppingArchive.writes, StoppingArchive.stop = 0, (nth, "after")
        try:
            stopping(server, at=30)
        except Crash:
            begun = count(pg_conn, "SELECT count(*) FROM rights.capture_gaps") > 0
        else:
            assert nth == 3  # the server's name, then the channel with its gap in one
            break
        StoppingArchive.stop = None
        server.post(message(35))
        stopping(server, at=40)
        assert (35 in archive.stored_ids(GENERAL)) == begun, f"write {nth}"


def test_a_stop_while_reading_makes_no_gap_longer(archive: Archive, start: Runner) -> None:
    """Several channels are put back together. The process stops while it reads the first."""
    server = make_server(GENERAL_CH, THREAD, MEDIA_CH, messages=0)
    channels = (GENERAL, THREAD.id, MEDIA)
    listed = [GENERAL, MEDIA]
    for n, channel in enumerate(channels):
        server.post(message(1 + n, channel=channel))
    start(server, listed, at=10)
    start(server, [], at=20)
    for n, channel in enumerate(channels):
        server.post(message(21 + n, channel=channel))
    server.fail(server.requests + FIRST_PAGE, Crash())
    with pytest.raises(Crash):
        start(server, listed, at=30)
    for n, channel in enumerate(channels):
        server.post(message(35 + n, channel=channel))
    start(server, listed, at=60)
    for n, channel in enumerate(channels):
        assert archive.stored_ids(channel) == [1 + n, 35 + n]


@pytest.mark.parametrize("hours", [-2, 2])
def test_clocks_that_disagree_end_the_run(archive: Archive, start: Runner, hours: int) -> None:
    server = make_server()

    def here() -> datetime:
        return server.now + timedelta(hours=hours)

    report = asyncio.run(Backfill(server, start.open, [GENERAL], Clock(), here).run())
    assert report.ended_early is not None
    assert "more than an hour apart" in report.ended_early
    assert server.log == ["may see content", "guild", "channels"]
    assert archive.stored_ids(GENERAL) == []
    assert archive.gaps() == []
    assert not any(c.listed and c.id != GENERAL for c in archive.stored_channels())


def test_a_time_that_is_not_later_puts_nothing_back(archive: Archive, start: Runner) -> None:
    """One answer said it was a day later than it was."""
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(7, channel=THREAD.id))
    day = 24 * 60
    start(server, at=10 + day)
    start(server, [], at=20)
    server.post(message(25))
    server.post(message(26, channel=THREAD.id))
    report = start(server, at=30)
    assert report.channels == {GENERAL: Outcome.FAILED, THREAD.id: Outcome.FAILED}
    assert any("time" in step for step in report.steps_skipped)
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 6]
    assert archive.stored_ids(THREAD.id) == [7]
    server.post(message(day + 15, minutes=day + 15))
    report = start(server, at=20 + day)
    assert report.channels == {GENERAL: Outcome.FINISHED, THREAD.id: Outcome.FINISHED}
    gap = report.passed_over[0]
    assert (gap.start, gap.end) == (
        T0 + timedelta(minutes=10 + day),
        T0 + timedelta(minutes=20 + day, seconds=1),
    )


def test_threads_wait_when_putting_their_channel_back_fails(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server(GENERAL_CH)
    start(server, at=10)
    start(server, [], at=20)
    server.add_channel(THREAD)
    server.post(message(25, channel=THREAD.id))

    real = Archive.save_channel

    def refuse_general(self: Archive, channel: Channel, *args: Any) -> object:
        if channel.id == GENERAL:
            raise StoreError("database error 42501", "42501")
        return real(self, channel, *args)

    monkeypatch.setattr(Archive, "save_channel", refuse_general)
    report = start(server, at=30)
    assert report.channels == {GENERAL: Outcome.FAILED, THREAD.id: Outcome.FAILED}
    monkeypatch.undo()
    start(server, at=40)
    assert archive.stored_ids(THREAD.id) == []


def test_a_public_thread_stays_listed_while_its_channel_is_unseen(
    archive: Archive, start: Runner
) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(7, channel=THREAD.id))
    start(server, at=10)
    server.lose_access(GENERAL)
    start(server, at=20)
    server.post(message(25, channel=THREAD.id))
    server.regain_access(GENERAL)
    start(server, at=30)
    assert archive.stored_ids(THREAD.id) == [7, 25]


def test_a_thread_started_during_an_opt_out_has_no_name(archive: Archive, start: Runner) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(THREAD.id))
    server.post(message(7, author=ROBIN, channel=THREAD.id))
    archive.opt_out(ROBIN.id)
    archive.opt_in(ROBIN.id, snowflake_time(THREAD.id) + timedelta(hours=1))
    start(server)
    assert archive.stored_ids(THREAD.id) == [7]  # written later
    assert archive.channel_name(THREAD.id) is None


# ---------- before any real data ----------


def test_nothing_is_read_without_the_content_intent(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))
    server.content_intent = False
    report = start(server)
    assert report.ended_early is not None
    assert "message content intent" in report.ended_early
    assert server.log == ["may see content"]
    assert archive.stored_ids(GENERAL) == []
    server.content_intent = True
    start(server)
    assert_complete(archive, server)


def test_intent_lost_in_the_middle_deletes_nothing(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    """A stored text, and a file still to be fetched, survive messages that come without content."""
    server = make_server(messages=0)
    msg = server.post(message(1, attachments=(image(5001),)))
    archive.save_message(msg, "live")
    server.edit(msg, "newer words")

    def lose_it() -> None:
        server.content_intent = False

    server.during(FIRST_PAGE - 1, lose_it)
    start(server)
    assert contents(archive, GENERAL) == {1: msg.content}
    assert archive.file_counts() == {"waiting": 1}
    blank = replace(msg, content="", attachments=(), edited_at=T0 + timedelta(days=1))
    assert blank.edited_at is not None
    assert not archive.save_message(blank, "live")
    assert not archive.save_message(message(2, content=""), "live")
    assert archive.save_message(blank, "live", content_known=True)
    assert contents(archive, GENERAL) == {1: ""}


def _switch(server: FixtureSource, request: int, on: bool) -> None:
    """The owner switches the intent, just after the server has answered that request."""
    server.during(request, lambda: setattr(server, "content_intent", on))


def test_intent_lost_at_any_moment(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    """Nothing new is stored empty, no cursor passes it, and a gap isn't taken for read."""
    nth, requests, ended = 0, 1, 0
    while nth < requests:
        nth += 1
        _reset(pg_conn, archive)
        pg_conn.execute("TRUNCATE rights.capture_gaps, rights.off_list")
        server, _, ids = _with_a_gap(start)
        for channel, posted in ids.items():
            posted += [_post_at(server, minute, channel) for minute in (45, 46, 47)]
        archive.read_passed_over(GENERAL)
        asked = server.requests
        _switch(server, asked + nth, False)
        report = start(server, at=50)
        requests = max(requests, server.requests - asked)
        for channel in ids:
            assert all(contents(archive, channel).values()), f"stored empty, request {nth}"
        if report.ended_early is not None:
            assert "message content intent" in report.ended_early
            ended += 1
        server.content_intent = True
        assert start(server, at=60).ended_early is None
        assert _listed_messages(archive, ids) == ids, f"passed over, request {nth}"
        assert archive.gaps() == []
    assert ended > 10


def test_intent_back_before_anyone_asked(archive: Archive, start: Runner) -> None:
    """The page came empty, but the answer about the intent is yes: the page is read once more."""
    server = make_server()
    _switch(server, FIRST_PAGE - 1, False)
    _switch(server, FIRST_PAGE, True)
    assert start(server).ended_early is None
    assert_complete(archive, server)


def test_an_edit_that_leaves_only_a_poll(archive: Archive, start: Runner) -> None:
    """Not blank for the backfill, so nobody asked about the intent; nor for the store."""
    archive.save_message(message(1, content="old words"), "live")
    new = replace(message(1, content=""), left_out=("poll",), edited_at=T0 + timedelta(days=1))
    assert new.edited_at is not None
    assert not new.is_blank
    assert archive.save_message(new, "live")
    assert (archive.read_message(1) or {}).get("content") == ""


def test_joins_cost_no_extra_requests(archive: Archive, start: Runner) -> None:
    """A welcome channel: Discord's own messages, blank by nature."""
    server = make_server(messages=0)
    for mid in (1, 2, 3):
        server.post(replace(message(mid, content=""), kind="user_join"))
    start(server)
    assert_complete(archive, server)
    assert server.log.count("may see content") == 1


def test_what_was_left_out_is_kept_as_a_word(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    server.post(replace(message(1, content=""), left_out=("poll",)))
    start(server)
    assert (archive.read_message(1) or {}).get("left_out") == ["poll"]


def test_intent_lost_twice(archive: Archive, start: Runner) -> None:
    """The second look comes empty as well, because the intent went again after the answer."""
    server = make_server()
    _switch(server, FIRST_PAGE - 1, False)
    _switch(server, FIRST_PAGE, True)
    _switch(server, FIRST_PAGE + 1, False)
    assert start(server).ended_early is not None
    assert archive.stored_ids(GENERAL) == []
    server.content_intent = True
    start(server)
    assert_complete(archive, server)


def test_permission_lost_before_the_second_look(archive: Archive, start: Runner) -> None:
    server = make_server()
    _switch(server, FIRST_PAGE - 1, False)
    _switch(server, FIRST_PAGE, True)
    server.during(FIRST_PAGE + 1, lambda: server.hide_history(GENERAL))
    assert start(server).channels == {GENERAL: Outcome.UNREADABLE}
    server.hide_history(GENERAL, False)
    start(server)
    assert_complete(archive, server)


def test_a_member_empties_a_message(archive: Archive, start: Runner) -> None:
    """They took the words and the file away and left a sticker, say: the archive follows."""
    server = make_server(messages=0)
    msg = server.post(message(1, attachments=(image(5001),)))
    archive.save_message(msg, "live", {5001: b"P" * 1024})
    server.edit(msg, "", keep=[])
    assert start(server).pages_read_twice == 1
    assert contents(archive, GENERAL) == {1: ""}
    assert archive.read_attachment(5001) is None


def test_one_answer_that_a_file_is_gone_is_not_enough(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))
    server.fail(FIRST_PAGE + 1, AttachmentGoneError(5001))
    start(server)
    assert_complete(archive, server)
    assert archive.read_attachment(5001) is not None


def test_a_file_said_to_be_gone_that_its_message_still_has(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    server.post(message(1, attachments=(image(5001),)))
    for n in (FIRST_PAGE + 1, FIRST_PAGE + 3):  # before and after reading the message again
        server.fail(n, AttachmentGoneError(5001))
    assert start(server).files_missing == {"waiting": 1}


def test_taken_off_the_list_while_discord_is_out(archive: Archive, start: Runner) -> None:
    server = make_server()
    start(server, at=10)
    _outage(server, 1)
    assert start(server, [], at=20).ended_early is not None
    server.post(message(25))
    start(server, at=30)
    server.post(message(35))
    start(server, at=40)
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 6, 35]


def test_an_old_archive_with_the_newest_rights(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    """A restored backup from before the channel was taken off says it is still listed."""
    server = make_server()
    start(server, at=10)
    old = pg_conn.execute(
        "SELECT archived, listed_at, listed_itself FROM channels WHERE channel_id = %s", (GENERAL,)
    ).fetchone()
    assert old is not None

    def restore() -> None:
        pg_conn.execute(
            "UPDATE channels SET archived = %s, listed_at = %s, listed_itself = %s"
            " WHERE channel_id = %s",
            (*old, GENERAL),
        )
        pg_conn.execute("UPDATE capture_cursors SET newest_message_id = 6")

    start(server, [], at=20)
    server.post(message(25))
    restore()
    start(server, at=30)  # put back: the archive never knew it was off
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 6]
    restore()  # and once more, from the same old backup
    start(server, at=40)
    assert archive.stored_ids(GENERAL) == [1, 2, 3, 4, 5, 6]


def test_nothing_is_read_without_discords_time(archive: Archive, start: Runner) -> None:
    server = make_server()
    server.sends_time = False
    assert start(server).ended_early == "source unavailable"
    assert archive.stored_ids(GENERAL) == []
    server.sends_time = True
    start(server)
    assert_complete(archive, server)


def test_a_stored_message_in_a_gap_still_takes_edits(archive: Archive, start: Runner) -> None:
    """A gap starts with the last run that saw the channel, and that run read on."""
    server = make_server()
    server.during(FIRST_PAGE, lambda: server.post(message(12)))
    start(server, at=10)
    assert 12 in archive.stored_ids(GENERAL)
    start(server, [], at=20)
    start(server, at=30)
    newer = replace(message(12, content="changed"), edited_at=T0 + timedelta(minutes=25))
    assert archive.save_message(newer, "backfill")
    assert contents(archive, GENERAL)[12] == "changed"
    assert not archive.save_message(message(13), "backfill")


def test_a_private_thread_taken_off_while_unseen(archive: Archive, start: Runner) -> None:
    """Its channel stays listed, which says nothing about a private thread."""
    server = make_server(MEDIA_CH, PRIVATE, messages=0)
    server.post(message(1, channel=PRIVATE.id))
    both = [MEDIA, PRIVATE.id]
    start(server, both, at=10)
    server.lose_access(PRIVATE.id)
    start(server, [MEDIA], at=20)
    server.post(message(25, channel=PRIVATE.id))
    server.regain_access(PRIVATE.id)
    start(server, both, at=30)
    server.post(message(35, channel=PRIVATE.id))
    start(server, both, at=40)
    assert archive.stored_ids(PRIVATE.id) == [1, 35]


def test_a_public_thread_listed_twice_loses_nothing(archive: Archive, start: Runner) -> None:
    """Its own ID is taken off, but its channel still covers it."""
    server = make_server(GENERAL_CH, THREAD, messages=0)
    server.post(message(1, channel=THREAD.id))
    start(server, [GENERAL, THREAD.id], at=10)
    server.post(message(15, channel=THREAD.id))
    start(server, [GENERAL], at=20)
    assert archive.stored_ids(THREAD.id) == [1, 15]
    assert archive.gaps() == []


def _post_at(server: FixtureSource, minute: int, channel: int = GENERAL) -> int:
    """With an ID that really carries its time, as Discord's do."""
    ms = int((T0 + timedelta(minutes=minute)).timestamp() * 1000) - 1_420_070_400_000
    mid = (ms << 22) + (channel - GENERAL)
    return server.post(message(mid, channel=channel, minutes=minute)).id


def _listed_messages(archive: Archive, ids: dict[int, list[int]]) -> dict[int, list[int]]:
    return {channel: archive.stored_ids(channel) for channel in ids}


def _with_a_gap(start: Runner) -> tuple[FixtureSource, Channel, dict[int, list[int]]]:
    """A channel, a thread from before and a new one, each with a message in the gap 10 to 30."""
    server = make_server(GENERAL_CH, THREAD, messages=0)
    late = Channel(THREAD.id + 1, GUILD, "new", "thread", GENERAL, private=False)
    ids = {c: [_post_at(server, 5, c)] for c in (GENERAL, THREAD.id)}
    start(server, at=10)
    start(server, [], at=20)
    server.add_channel(late)
    for channel in (GENERAL, THREAD.id, late.id):
        ids.setdefault(channel, []).append(_post_at(server, 25, channel))
    start(server, at=30)
    for channel in ids:
        ids[channel].append(_post_at(server, 35, channel))
    start(server, at=40)
    return server, late, ids


def test_what_was_passed_over_can_be_asked_for(archive: Archive, start: Runner) -> None:
    server, late, ids = _with_a_gap(start)
    for channel, posted in ids.items():
        assert len(archive.stored_ids(channel)) == len(posted) - 1
    assert archive.read_passed_over(GENERAL) == 2  # its own gap, and the older thread's
    assert archive.stored_ids(GENERAL) != ids[GENERAL]  # only marked
    report = start(server, at=50)
    assert report.passed_over == []
    for channel, posted in ids.items():
        assert archive.stored_ids(channel) == posted
    assert late.id in ids
    assert archive.read_passed_over(GENERAL) == 0


def test_a_gap_stays_until_it_was_really_read(archive: Archive, start: Runner) -> None:
    server, late, ids = _with_a_gap(start)
    server.lose_access(late.id)
    archive.read_passed_over(GENERAL)
    report = start(server, at=50)
    assert [g.asked for g in report.passed_over] == [True]
    assert archive.stored_ids(GENERAL) == ids[GENERAL]
    server.regain_access(late.id)
    assert start(server, at=60).passed_over == []
    assert archive.stored_ids(late.id) == ids[late.id]


def test_asking_while_a_run_is_reading(archive: Archive, start: Runner) -> None:
    server, _, ids = _with_a_gap(start)
    asked: list[int] = []
    server.during(server.requests + 4, lambda: asked.append(archive.read_passed_over(GENERAL)))
    start(server, at=50)
    start(server, at=60)
    assert asked == [2]
    assert archive.stored_ids(GENERAL) == ids[GENERAL]
    assert archive.gaps() == []


def test_a_gap_beside_a_private_thread_that_is_off(archive: Archive, start: Runner) -> None:
    """The channel's gap doesn't wait for a private thread nobody listed."""
    server = make_server(MEDIA_CH, PRIVATE, messages=0)
    start(server, [MEDIA, PRIVATE.id], at=10)
    start(server, [], at=20)
    mid = _post_at(server, 25, MEDIA)
    start(server, [MEDIA], at=30)
    assert archive.read_passed_over(MEDIA) == 1
    assert start(server, [MEDIA], at=40).passed_over == []
    assert archive.stored_ids(MEDIA) == [mid]


def test_asking_for_a_channel_says_nothing_of_a_private_thread(
    archive: Archive, start: Runner
) -> None:
    server = make_server(MEDIA_CH, PRIVATE, messages=0)
    both = [MEDIA, PRIVATE.id]
    start(server, both, at=10)
    start(server, [MEDIA], at=20)
    _post_at(server, 25, PRIVATE.id)
    start(server, both, at=30)  # the thread's own gap
    start(server, [MEDIA], at=40)
    assert archive.read_passed_over(MEDIA) == 0
    start(server, both, at=50)
    assert archive.stored_ids(PRIVATE.id) == []


def test_a_public_thread_listed_itself_since_the_gap(archive: Archive, start: Runner) -> None:
    server, late, ids = _with_a_gap(start)
    both = [GENERAL, late.id]
    start(server, both, at=50)
    archive.read_passed_over(GENERAL)
    assert start(server, both, at=60).passed_over == []
    assert _listed_messages(archive, ids) == ids


def test_a_threads_gap_is_asked_for_with_its_channel(archive: Archive, start: Runner) -> None:
    """Alone it would be taken for read, while the channel's gap still holds its messages back."""
    _with_a_gap(start)
    with pytest.raises(ValueError, match="channel"):
        archive.read_passed_over(THREAD.id)
    assert not any(gap.asked for gap in archive.gaps())


def test_a_deleted_channel_has_no_gaps(archive: Archive, start: Runner) -> None:
    server, _, _ = _with_a_gap(start)
    assert len(archive.gaps()) == 2
    server.delete_channel(GENERAL)
    assert start(server, at=50).passed_over == []


def test_the_last_millisecond_of_a_gap(archive: Archive, start: Runner) -> None:
    server = make_server(messages=0)
    start(server, at=10)
    start(server, [], at=20)
    start(server, at=30)
    (gap,) = archive.gaps()
    ms = int(gap.end.timestamp() * 1000) - 1_420_070_400_000
    server.post(replace(message((ms << 22) + 7), created_at=gap.end))
    start(server, at=40)
    assert archive.stored_ids(GENERAL) == []
    archive.read_passed_over(GENERAL)
    start(server, at=50)
    assert archive.stored_ids(GENERAL) == [(ms << 22) + 7]


# ---------- a report, whatever happens ----------


def test_one_damaged_key_ends_nothing(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = make_server(messages=2)  # 1 is SAM's, 2 is ALEX's
    start(server)
    pg_conn.execute(
        "UPDATE keystore.author_keys SET wrapped_key = set_byte(wrapped_key, 20,"
        " (get_byte(wrapped_key, 20) + 1) %% 256) WHERE author_id = %s",
        (SAM.id,),
    )
    server.post(message(3, author=SAM))
    server.post(message(4, author=ALEX))
    report = start(server)
    assert report.ended_early is None
    assert report.messages_refused == {GENERAL: 1}
    assert archive.stored_ids(GENERAL) == [1, 2, 4]


def test_an_unforeseen_error_still_gives_a_report(
    archive: Archive, start: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> object:
        raise ValueError("words of a member")

    monkeypatch.setattr(Archive, "cursor", broken)
    assert start(make_server()).ended_early == "ValueError"


def test_gaps_are_in_the_report(archive: Archive, start: Runner) -> None:
    server = make_server()
    start(server, at=10)
    start(server, [], at=20)
    report = start(server, at=30)
    (gap,) = report.passed_over
    assert gap.channel_id == GENERAL
    assert (gap.start, gap.end) == (
        T0 + timedelta(minutes=10),
        T0 + timedelta(minutes=30, seconds=1),
    )
    assert start(server, at=40).passed_over == report.passed_over  # until the operator acts


def test_an_unseen_channel_can_be_taken_off_the_list(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = make_server(GENERAL_CH, THREAD)
    server.post(message(THREAD.id))
    server.post(message(20, author=ROBIN, channel=THREAD.id))
    start(server)
    for channel in (GENERAL, THREAD.id):
        server.lose_access(channel)
    start(server)  # still listed: nothing changes
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE archived") == 2
    assert archive.channel_name(THREAD.id) == "a thread"
    start(server, [])
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE archived") == 0
    assert archive.channel_name(THREAD.id) is None
    assert archive.stored_ids(GENERAL) != []


def test_a_listed_thread_keeps_its_name_while_its_channel_is_unseen(
    archive: Archive, start: Runner
) -> None:
    server = FixtureSource(Guild(GUILD, "Example Server"), [MEDIA_CH, PRIVATE])
    server.post(message(PRIVATE.id, channel=MEDIA))
    server.post(message(2, author=ROBIN, channel=PRIVATE.id))
    start(server, [MEDIA, PRIVATE.id])
    assert archive.channel_name(PRIVATE.id) == "a circle"
    server.lose_access(MEDIA)
    assert set(start(server, [MEDIA, PRIVATE.id]).missing) == {MEDIA, PRIVATE.id}
    assert archive.channel_name(PRIVATE.id) == "a circle"


# ---------- a stop at every step ----------


class StoppingArchive(Archive):
    """Stops the process at one write: before it, inside it, or just after its commit."""

    writes = 0
    stop: tuple[int, str] | None = None

    @contextmanager
    def _write(self) -> Iterator[None]:
        cls = type(self)
        cls.writes += 1
        if cls.stop == (cls.writes, "before"):
            raise Crash
        with super()._write():
            yield
            if cls.stop == (cls.writes, "inside"):
                raise Crash
        if cls.stop == (cls.writes, "after"):
            raise Crash


LISTED = (GENERAL, PRIVATE.id)


def _busy_server() -> FixtureSource:
    server = make_server(GENERAL_CH, THREAD, MEDIA_CH, PRIVATE, messages=3)
    server.post(message(4, attachments=(image(5001),)))
    server.post(message(THREAD.id))
    server.post(message(5, author=ROBIN, channel=THREAD.id))
    server.post(message(6, author=ROBIN, channel=PRIVATE.id, content=""))  # a sticker, say
    return server


def _reset(conn: Conn, archive: Archive) -> None:
    conn.execute("TRUNCATE guilds, authors, redactions, early_deletions, blob_garbage CASCADE")
    for path in blob_files(archive.blobs.root):
        path.unlink()
    StoppingArchive.writes, StoppingArchive.stop = 0, None


def _result(conn: Conn, archive: Archive) -> object:
    """What a finished backfill leaves, without the store's own times and random keys."""
    archive.sweep()  # as the periodic run does
    channels = archive.open_channels()
    return {
        "messages": {c: contents(archive, c) for c in channels},
        "names": {c: archive.channel_name(c) for c in channels},
        "cursors": {c: archive.cursor(c) for c in channels},
        "places": {c: archive.places(c) for c in channels},
        "files": conn.execute(
            "SELECT attachment_id, message_id, fetch_state, fetch_reason FROM attachments"
            " ORDER BY 1"
        ).fetchall(),
        "file contents": [archive.read_attachment(a) for a in (5001, 5002)],
        "on disk": {str(p.relative_to(archive.blobs.root)) for p in blob_files(archive.blobs.root)}
        == {r[0] for r in conn.execute("SELECT blob_path FROM attachments") if r[0]},
        "authors": conn.execute(
            "SELECT m.message_id, m.author_id, m.edited_at, k.author_id FROM messages m"
            " JOIN message_revisions r USING (message_id)"
            " JOIN keystore.author_keys k USING (key_id) ORDER BY 1"
        ).fetchall(),
        "left over": count(
            conn,
            "SELECT (SELECT count(*) FROM blob_garbage) + (SELECT count(*) FROM early_deletions)",
        ),
        "listed": conn.execute("SELECT channel_id, archived FROM channels ORDER BY 1").fetchall(),
        "profiles": conn.execute("SELECT author_id FROM author_profiles ORDER BY 1").fetchall(),
        "revisions": count(conn, "SELECT count(*) FROM message_revisions"),
        "redactions": count(conn, "SELECT count(*) FROM redactions"),
    }


def _nothing_claimed_falsely(archive: Archive, server: FixtureSource) -> None:
    for channel in archive.open_channels():
        if channel in server.channel_ids and archive.cursor(channel).backfill_done:
            stored = archive.stored_ids(channel)
            read = archive.cursor(channel).newest or 0
            claimed = {
                m.id
                for m in server.current(channel)
                if m.id <= read and not archive.is_excluded(m.author.id)
            }
            assert claimed <= set(stored)  # more may be stored: noting it comes after


def _crash() -> None:
    raise Crash


def _stop_everywhere(
    conn: Conn, archive: Archive, prepare: Callable[[Runner], FixtureSource]
) -> None:
    """``prepare`` gives a server and the state a run starts from. Stop that run at every request
    and every write, start again, and compare with a run nobody disturbed."""
    start = Runner(archive.blobs, StoppingArchive)

    def fresh() -> tuple[FixtureSource, int]:
        _reset(conn, archive)
        server = prepare(start)
        StoppingArchive.writes = 0
        return server, server.requests

    server, asked = fresh()
    start(server, LISTED)
    expected = _result(conn, archive)
    requests, writes = server.requests - asked, StoppingArchive.writes
    assert requests > 10
    assert writes > 10

    def stop_and_start_again(server: FixtureSource, where: str) -> None:
        with pytest.raises(Crash):
            start(server, LISTED)
        _nothing_claimed_falsely(archive, server)
        StoppingArchive.stop = None
        start(server, LISTED)
        assert _result(conn, archive) == expected, where

    for n in range(1, requests + 1):
        for answered in (False, True):
            server, asked = fresh()
            if answered:
                server.during(asked + n, _crash)
            else:
                server.fail(asked + n, Crash())
            stop_and_start_again(server, f"request {n}, answered: {answered}")
    for n in range(1, writes + 1):
        for moment in ("before", "inside", "after"):
            server, _ = fresh()
            StoppingArchive.stop = (n, moment)
            stop_and_start_again(server, f"write {n}, {moment}")


def test_a_stop_at_every_request_and_every_write(archive: Archive, pg_conn: Conn) -> None:
    _stop_everywhere(pg_conn, archive, lambda start: _busy_server())


def test_a_stop_at_every_step_while_somebody_is_out(archive: Archive, pg_conn: Conn) -> None:
    """What was settled before the stop isn't forgotten, nor settled twice."""
    archive.opt_out(SAM.id)
    _stop_everywhere(pg_conn, archive, lambda start: _busy_server())
    assert archive.places(GENERAL) != []


def test_a_stop_at_every_step_of_a_second_run(archive: Archive, pg_conn: Conn) -> None:
    """After a first run, while nothing was running: a deleted thread, new messages with a file,
    expired links, a file from the first run still missing, and one that is gone for good."""

    def second_run(start: Runner) -> FixtureSource:
        server = _busy_server()
        with_two = server.post(message(7, attachments=(image(5002), image(5003))))
        start(server, LISTED)
        pg_conn.execute(
            "UPDATE attachments SET fetch_state = 'waiting', blob_path = NULL, blob_sha256 = NULL"
            " WHERE attachment_id IN (5002, 5003)"
        )
        archive.sweep_orphans(timedelta(0))
        with server.disconnected():
            server.delete_channel(THREAD.id)
            server.edit(with_two, with_two.content, at=with_two.created_at, keep=[5002])
            server.post(message(THREAD.id + 1, author=SAM, attachments=(image(5004),)))
            server.post(message(THREAD.id + 2, author=ROBIN, channel=PRIVATE.id))
        server.expire_links()
        return server

    _stop_everywhere(pg_conn, archive, second_run)


def test_stopped_again_and_again_it_still_finishes(archive: Archive, start: Runner) -> None:
    """Every start gets a little further, on the same database."""
    server = make_server(messages=40)
    starts, finished = 0, False
    while not finished and starts < 30:
        starts += 1
        server.fail(server.requests + 14, Crash())
        with suppress(Crash):
            start(server)
            finished = True
    assert finished
    assert starts > 2
    assert_complete(archive, server)


def test_retention_is_respected(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))
    now = datetime.now(UTC)
    server = make_server(messages=0)
    for mid, days in ((1, 90), (2, 40), (3, 20), (4, 1)):
        old: Message = replace(message(mid), created_at=now - timedelta(days=days))
        server.post(old)
    start(server)
    assert archive.stored_ids(GENERAL) == [3, 4]
    assert archive.cursor(GENERAL).backfill_done


def test_newer_words_from_a_page_win(archive: Archive, start: Runner) -> None:
    """The store has an older version, from before a stop; the page has the newer one."""
    server = make_server(messages=1)
    (msg,) = server.current(GENERAL)
    archive.save_message(msg, "live")
    server.edit(msg, str(PAYLOAD["content"]))
    start(server)
    assert_complete(archive, server)


# ---------- what Discord sends isn't as documented ----------


def odd_id(channel_id: int, n: int) -> int:
    return channel_id % 100 * 100 + n


def raw_server(*channels: Channel, messages: int = 6) -> RawSource:
    server = RawSource(Guild(GUILD, "Example Server"), channels or (GENERAL_CH, MEDIA_CH))
    for channel in channels or (GENERAL_CH, MEDIA_CH):
        for n in range(1, messages + 1):
            if not channel.is_thread:
                server.post(message(odd_id(channel.id, n), channel=channel.id))
    return server


def spoil(server: RawSource, channel_id: int, *which: int) -> list[int]:
    ids = [odd_id(channel_id, n) for n in which]
    server.spoiled.update(ids)
    return ids


def test_one_odd_message_is_counted_and_passed(archive: Archive, start: Runner) -> None:
    server = raw_server()
    odd = spoil(server, GENERAL, 2, 5)
    report = start(server, (GENERAL, MEDIA))
    assert report.ended_early is None
    assert report.channels == {GENERAL: Outcome.FINISHED, MEDIA: Outcome.FINISHED}
    assert report.messages_refused == {GENERAL: 2}
    everything = {m.id for m in server.current(GENERAL)}
    assert set(archive.stored_ids(GENERAL)) == everything - set(odd)
    assert_complete(archive, server, MEDIA)


def test_three_odd_messages_on_a_page_stop_the_channel(
    archive: Archive, start: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    """Then it is rather Discord's format that changed, and the cursor would pass everything."""
    server = raw_server()
    odd = spoil(server, GENERAL, 1, 3, 5)
    with caplog.at_level("INFO"):
        report = start(server, (GENERAL, MEDIA))
    why = f"a message in channel {GENERAL} can't be understood: no mentions"
    assert caplog.text.count(why) == 3
    assert not any(str(mid) in caplog.text for mid in odd)  # a number can lead to who wrote it
    caplog.clear()
    with caplog.at_level("DEBUG"):
        start(server, (GENERAL, MEDIA))
    assert all(str(mid) in caplog.text for mid in odd)
    assert report.ended_early is None
    assert report.channels == {GENERAL: Outcome.FAILED, MEDIA: Outcome.FINISHED}
    assert report.messages_refused == {GENERAL: 3}
    assert archive.stored_ids(GENERAL) == []
    assert archive.cursor(GENERAL).oldest is None
    server.spoiled.clear()
    start(server, (GENERAL, MEDIA))
    assert_complete(archive, server)


def test_three_odd_messages_while_catching_up(archive: Archive, start: Runner) -> None:
    server = raw_server(GENERAL_CH)
    start(server)
    before = archive.cursor(GENERAL)
    for n in (7, 8, 9, 10):
        server.post(message(odd_id(GENERAL, n)))
    spoil(server, GENERAL, 7, 8, 9)
    assert start(server).channels == {GENERAL: Outcome.FAILED}
    assert archive.cursor(GENERAL) == before
    server.spoiled.clear()
    start(server)
    assert_complete(archive, server)


def test_an_odd_message_in_a_channel_no_longer_listed(archive: Archive, start: Runner) -> None:
    """Whether later channels were deleted is still found."""
    server = raw_server()
    start(server, (GENERAL, MEDIA))
    server.hide_from_list.add(GENERAL)
    server.delete_channel(MEDIA)
    spoil(server, GENERAL, 6)
    report = start(server, (GENERAL, MEDIA))
    assert report.ended_early is None
    assert archive.stored_ids(MEDIA) == []
    assert len(archive.stored_ids(GENERAL)) == 6


def test_an_odd_channel_in_the_list(archive: Archive, start: Runner) -> None:
    """It is there, so it isn't deleted, and the others go on."""
    server = raw_server()
    start(server, (GENERAL, MEDIA))
    server.spoiled.add(GENERAL)
    server.post(message(odd_id(MEDIA, 7), channel=MEDIA))
    report = start(server, (GENERAL, MEDIA))
    assert report.ended_early is None
    assert report.channels == {GENERAL: Outcome.FAILED, MEDIA: Outcome.FINISHED}
    assert report.missing == ()
    assert len(archive.stored_ids(GENERAL)) == 6
    assert_complete(archive, server, MEDIA)


@pytest.mark.parametrize("listed", [(GENERAL, MEDIA), (MEDIA, THREAD.id)])
def test_the_threads_of_an_odd_channel(start: Runner, listed: tuple[int, ...]) -> None:
    """Discord shows them, so they aren't missing; without their channel they can't be stored."""
    server = raw_server(GENERAL_CH, MEDIA_CH, THREAD, PRIVATE)
    server.spoiled.add(GENERAL)
    report = start(server, listed)
    assert report.missing == ()
    odd = {GENERAL, THREAD.id} & {*listed, THREAD.id}
    assert report.channels == {MEDIA: Outcome.FINISHED, **dict.fromkeys(odd, Outcome.FAILED)}


def test_a_gone_channel_that_is_oddly_listed_stays(archive: Archive, start: Runner) -> None:
    """An answer says "deleted", but the fresh list has it, if in a form nobody understands."""
    server = raw_server()
    start(server, (GENERAL, MEDIA))
    server.spoiled.add(GENERAL)
    server.hide_from_list.add(GENERAL)
    server.says_gone.add(GENERAL)
    server.shown_again_after = server.lists + 1  # the first list lacks it, the fresh one has it
    start(server, (GENERAL, MEDIA))
    assert len(archive.stored_ids(GENERAL)) == 6


def test_new_fields_reach_the_report(start: Runner) -> None:
    server = raw_server()
    server.new_field = "hologram"
    assert start(server).unknown_fields == {"hologram"}


# ---------- what was refused is remembered ----------


def missed(archive: Archive) -> dict[int, tuple[int, ...]]:
    return archive.refused_messages()


def test_refused_messages_are_named_until_they_are_stored(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    server = raw_server(GENERAL_CH)
    odd = spoil(server, GENERAL, 2, 5)
    assert start(server).messages_not_stored == {GENERAL: tuple(odd)}
    again = start(server)
    assert again.messages_refused == {}  # nobody read them again
    assert again.messages_not_stored == {GENERAL: tuple(odd)}
    server.spoiled.remove(odd[0])
    pg_conn.execute("DELETE FROM capture_cursors")  # read everything once more
    assert start(server).messages_not_stored == {GENERAL: (odd[1],)}
    server.spoiled.clear()
    pg_conn.execute("DELETE FROM capture_cursors")
    assert start(server).messages_not_stored == {}
    assert_complete(archive, server)


def test_a_stop_right_after_a_refused_message(archive: Archive, start: Runner) -> None:
    """The report of that run is lost. The next one still knows."""
    server = raw_server(GENERAL_CH)
    odd = spoil(server, GENERAL, 3)
    server.fail(FIRST_PAGE + 1, Crash())
    with pytest.raises(Crash):
        start(server)
    assert archive.cursor(GENERAL).oldest == odd_id(GENERAL, 1)  # it was passed
    assert start(server).messages_not_stored == {GENERAL: tuple(odd)}


def test_a_message_the_database_refuses_is_remembered(archive: Archive, start: Runner) -> None:
    server = make_server(messages=1)
    server.post(message(2, attachments=(replace(image(5002), width=2**40),)))
    start(server)
    assert start(server).messages_not_stored == {GENERAL: (2,)}


def test_a_member_who_is_out_ends_the_wait(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    """Read at last, and not wanted: nothing is missing any more. The same for a bot's message."""
    server = raw_server(GENERAL_CH, messages=0)
    server.post(message(1, author=SAM))
    server.post(message(2, author=ALEX))
    server.spoiled.update((1, 2))
    assert start(server).messages_not_stored == {GENERAL: (1, 2)}
    archive.opt_out(SAM.id)
    server.spoiled.clear()
    pg_conn.execute("DELETE FROM capture_cursors")
    assert start(server).messages_not_stored == {}
    assert archive.stored_ids(GENERAL) == [2]
    assert archive.places(GENERAL) == [0]


def test_what_is_deleted_is_not_missed(archive: Archive, start: Runner) -> None:
    server = raw_server()
    odd = spoil(server, GENERAL, 2, 5)
    spoil(server, MEDIA, 1)
    archive.delete_message(odd[0], GENERAL)  # the event came before the page
    start(server, (GENERAL, MEDIA))
    assert missed(archive) == {GENERAL: (odd[1],), MEDIA: (odd_id(MEDIA, 1),)}
    archive.delete_message(odd[1], GENERAL)
    archive.redact_channel(MEDIA)
    assert missed(archive) == {}


def test_what_is_older_than_the_retention_is_not_missed(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    """By its ID, the only thing known about it."""
    server = raw_server(GENERAL_CH)
    spoil(server, GENERAL, 2)
    start(server)
    pg_conn.execute("UPDATE channels SET retention_days = 30")
    archive.apply_retention()
    assert missed(archive) == {}
    pg_conn.execute("DELETE FROM capture_cursors")
    assert start(server).messages_not_stored == {}


def test_a_refused_message_in_a_gap(archive: Archive, start: Runner) -> None:
    """Passed over with the gap, so nobody misses it; once the gap is read after all, it counts."""
    server = raw_server(GENERAL_CH, messages=0)
    start(server, at=10)
    start(server, [], at=20)
    start(server, at=30)
    (gap,) = archive.gaps()
    ms = int(gap.end.timestamp() * 1000) - 1_420_070_400_000
    mid = (ms << 22) + 7
    server.post(replace(message(mid), created_at=gap.end))
    server.spoiled.add(mid)
    assert start(server, at=40).messages_not_stored == {}
    archive.read_passed_over(GENERAL)
    report = start(server, at=50)
    assert report.passed_over == []
    assert report.messages_not_stored == {GENERAL: (mid,)}


def test_odd_messages_that_were_passed_count_once(archive: Archive, start: Runner) -> None:
    """Each is its channel's newest, so every run reads it again. Together they'd look like a new
    format, and stop these channels for ever."""
    quiet = [Channel(GENERAL + n, GUILD, f"quiet-{n}") for n in range(20, 24)]
    server = raw_server(*quiet, messages=2)
    server.spoiled.update(odd_id(c.id, 2) for c in quiet)
    ids = tuple(c.id for c in quiet)
    for _ in range(3):
        report = start(server, ids)
        assert set(report.channels.values()) == {Outcome.FINISHED}
        assert report.messages_not_stored == {c: (odd_id(c, 2),) for c in ids}


def test_odd_messages_in_a_row_across_channels(archive: Archive, start: Runner) -> None:
    """Quiet channels: one new message each, and Discord's format has changed."""
    quiet = [Channel(GENERAL + n, GUILD, f"quiet-{n}") for n in range(20, 25)]
    server = raw_server(*quiet, messages=1)
    server.spoiled.update(odd_id(c.id, 1) for c in quiet)
    ids = [c.id for c in quiet]
    report = start(server, ids)
    assert [report.channels[i] for i in ids] == [Outcome.FINISHED] * 2 + [Outcome.FAILED] * 3
    assert archive.cursor(ids[2]).oldest is None
    server.spoiled.remove(odd_id(ids[3], 1))  # one that is as it should be ends the row
    report = start(server, ids)
    assert [report.channels[i] for i in ids[2:]] == [Outcome.FINISHED] * 3


def test_a_listed_channel_without_an_id(archive: Archive, start: Runner) -> None:
    """Any channel that is missing could be this one, so none counts as deleted in this run."""
    other = Channel(MEDIA + 1, GUILD, "other")
    server = raw_server(GENERAL_CH, MEDIA_CH, other)
    listed = (GENERAL, MEDIA, other.id)
    start(server, listed)
    server.nameless.add(GENERAL)
    server.delete_channel(MEDIA)
    server.post(message(odd_id(other.id, 7), channel=other.id))
    report = start(server, listed)
    assert report.ended_early is None
    assert any("without an ID" in step for step in report.steps_skipped)
    assert report.channels == {other.id: Outcome.FINISHED}
    assert_complete(archive, server, other.id)
    assert len(archive.stored_ids(GENERAL)) == len(archive.stored_ids(MEDIA)) == 6
    server.nameless.clear()
    start(server, listed)
    assert archive.stored_ids(MEDIA) == []
    assert len(archive.stored_ids(GENERAL)) == 6


def test_a_newer_version_nobody_understands(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = raw_server()
    start(server, (GENERAL, MEDIA))
    odd = spoil(server, GENERAL, 2)
    pg_conn.execute("DELETE FROM capture_cursors")
    report = start(server, (GENERAL, MEDIA))
    assert report.messages_outdated == {GENERAL: tuple(odd)}
    assert report.messages_not_stored == {}
    assert contents(archive, GENERAL)[odd[0]] is None
    # It was just asked for, so asking again would bring the same.
    assert count(pg_conn, "SELECT count(*) FROM refused_messages WHERE asked_at IS NULL") == 0
    assert count(pg_conn, "SELECT count(*) FROM capture_checks WHERE owed_since IS NOT NULL") == 0
    server.spoiled.clear()
    pg_conn.execute("DELETE FROM capture_cursors")
    assert start(server, (GENERAL, MEDIA)).messages_outdated == {}
    assert_complete(archive, server)


def test_newer_versions_on_a_page_that_stops_the_channel(
    archive: Archive, start: Runner, pg_conn: Conn
) -> None:
    """The cursor stays in front of the page, but what is stored from it is out of date."""
    server = raw_server(GENERAL_CH)
    start(server)
    server.post(message(odd_id(GENERAL, 7)))
    odd = spoil(server, GENERAL, 1, 2, 3, 7)
    pg_conn.execute("DELETE FROM capture_cursors")
    report = start(server)
    assert report.channels == {GENERAL: Outcome.FAILED}
    assert report.messages_outdated == {GENERAL: tuple(odd[:3])}
    assert report.messages_not_stored == {}  # 7 is read again: nothing passed it


def test_a_message_read_again_for_its_file(archive: Archive, start: Runner, pg_conn: Conn) -> None:
    server = raw_server(GENERAL_CH, messages=1)
    start(server)
    (mid,) = spoil(server, GENERAL, 1)
    pg_conn.execute(
        "INSERT INTO attachments (attachment_id, message_id, size_bytes, key_id, sealed_meta)"
        " SELECT 5001, message_id, 1024, key_id, sealed FROM message_revisions"
    )
    assert start(server).messages_outdated == {GENERAL: (mid,)}


def test_a_refusal_that_arrives_while_a_page_is_read(
    archive: Archive, second: Archive, start: Runner, pg_conn: Conn
) -> None:
    """The page may have been put together before the edit nobody understands."""
    server = raw_server(GENERAL_CH)
    start(server)
    pg_conn.execute("DELETE FROM capture_cursors")
    mid = odd_id(GENERAL, 1)
    asked = server.requests
    server.during(asked + FIRST_PAGE, lambda: second.note_refused(GENERAL, [mid], []))
    assert start(server).messages_outdated == {GENERAL: (mid,)}
    assert contents(archive, GENERAL)[mid] is None
