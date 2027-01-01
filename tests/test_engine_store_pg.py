"""What the capture engine needs from the store (migration 0003), against a real PostgreSQL."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from icearchive.capture.channels import select
from icearchive.crypto import open_sealed
from icearchive.model import Author, Channel, Message
from icearchive.policy import CapturePolicy
from icearchive.store import archive as store
from icearchive.store.archive import (
    Archive,
    ChannelNotStoredError,
    ChannelSaved,
    CommitUnknownError,
    Cursor,
    Gap,
    Listing,
    StoreError,
    SweepRefusedError,
)
from tests.breaking_proxy import BreakingProxy
from tests.pg import KEYRING, Conn, blob_files, blocked, count, in_thread
from tests.synthetic import (
    ALEX,
    BOT,
    GENERAL,
    GUILD,
    MEDIA,
    ROBIN,
    SAM,
    T0,
    edited_at,
    image,
    message,
)

pytestmark = pytest.mark.pg
THREAD = Channel(
    GENERAL + 500,
    GUILD,
    "a very private title",
    "thread",
    parent_id=GENERAL,
    private=False,
    owner_id=ROBIN.id,
)


def know(archive: Archive, *members: Author) -> None:
    """Make members known as people, as their first stored item does."""
    for member in members:
        assert archive.save_profile(member, T0)


def start_thread(archive: Archive, *threads: int) -> None:
    """Store the message a thread was started from. Without it, a thread has no name."""
    for thread in threads:
        assert archive.save_message(message(thread), "live")


def dump(conn: Conn) -> str:
    """Every value of every channel row, as text."""
    return str(conn.execute("SELECT * FROM channels").fetchall())


def with_file(mid: int, aid: int, author: Author = ALEX) -> tuple[Message, dict[int, bytes]]:
    return message(mid, author=author, attachments=(image(aid),)), {aid: b"D" * 1024}


def make_old(path: Path) -> None:
    then = time.time() - 7200
    os.utime(path, (then, then))


# ---------- thread names ----------


def test_thread_name_is_sealed(archive: Archive, pg_conn: Conn) -> None:
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(THREAD, archived=True)
    assert "private title" not in dump(pg_conn)
    assert archive.channel_name(THREAD.id) == THREAD.name
    assert archive.channel_name(GENERAL) == "general"
    archive.save_channel(replace(THREAD, name="renamed"))
    assert archive.channel_name(THREAD.id) == "renamed"


def test_thread_name_goes_with_its_owner(archive: Archive, pg_conn: Conn) -> None:
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(THREAD)
    assert archive.channel_name(THREAD.id) is not None
    archive.erase(ROBIN.id)
    assert archive.channel_name(THREAD.id) is None
    row = pg_conn.execute(
        "SELECT owner_id, sealed_name, name_key_id FROM channels WHERE channel_id = %s",
        (THREAD.id,),
    ).fetchone()
    assert row == (None, None, None)
    archive.save_channel(THREAD)  # seen again after the erasure
    assert archive.channel_name(THREAD.id) is None
    assert str(ROBIN.id) not in dump(pg_conn)


def test_thread_name_left_out_when_the_owner_is_unknown_or_opted_out(
    archive: Archive, pg_conn: Conn
) -> None:
    know(archive, SAM)
    start_thread(archive, THREAD.id, THREAD.id + 1)
    archive.save_channel(replace(THREAD, owner_id=None))
    assert archive.channel_name(THREAD.id) is None
    archive.opt_out(SAM.id)
    other = replace(THREAD, id=THREAD.id + 1, owner_id=SAM.id)
    archive.save_channel(other)
    assert archive.channel_name(other.id) is None
    assert count(pg_conn, "SELECT count(*) FROM channels") == 3


def test_database_refuses_a_thread_name_in_clear(archive: Archive, pg_conn: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO channels (channel_id, guild_id, kind, name) VALUES (5, %s, 'thread', 'x')",
            (GUILD,),
        )
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(THREAD)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "UPDATE channels SET sealed_name = 'a title in clear, long enough to pass'"
            " WHERE channel_id = %s",
            (THREAD.id,),
        )


def test_no_name_until_the_starter_is_known_as_a_person(archive: Archive) -> None:
    """A ticket bot's thread "help-sam" is about Sam, and would outlive Sam's erasure."""
    start_thread(archive, THREAD.id, THREAD.id + 1)
    archive.save_channel(replace(THREAD, name="help-sam", owner_id=BOT.id))
    assert archive.channel_name(THREAD.id) is None
    other = replace(THREAD, id=THREAD.id + 1)
    archive.save_channel(other)  # ROBIN hasn't been seen: person or bot isn't known
    assert archive.channel_name(other.id) is None
    archive.save_message(message(1, author=ROBIN), "live")
    archive.save_channel(other)
    assert archive.channel_name(other.id) == THREAD.name


def test_captured_bots_still_name_no_thread(archive: Archive) -> None:
    archive.policy = CapturePolicy(capture_bots=True)
    archive.save_message(message(1, author=BOT), "live")
    start_thread(archive, THREAD.id)
    archive.save_channel(replace(THREAD, name="help-sam", owner_id=BOT.id))
    assert archive.channel_name(THREAD.id) is None


def test_thread_names_and_descriptions_hold_no_member_id(archive: Archive, pg_conn: Conn) -> None:
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(replace(THREAD, name=f"for <@{SAM.id}>"))
    assert archive.channel_name(THREAD.id) == f"for <@~{KEYRING.mention(SAM.id)}>"
    pic = replace(image(5001), description=f"drawn by <@!{SAM.id}>")
    archive.save_message(message(1, attachments=(pic,)), "live")
    row = pg_conn.execute("SELECT sealed_meta FROM attachments").fetchone()
    assert row is not None
    opened = open_sealed(archive._keys[ALEX.id][1], bytes(row[0]), b"attachment:5001:meta")
    assert str(SAM.id).encode() not in opened
    assert KEYRING.mention(SAM.id).encode() in opened


@pytest.mark.parametrize("private", [True, None])
def test_unlisted_private_thread_leaves_no_name_or_owner(
    archive: Archive, pg_conn: Conn, private: bool | None
) -> None:
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    thread = replace(THREAD, private=private)

    def owner() -> object:
        row = pg_conn.execute(
            "SELECT owner_id FROM channels WHERE channel_id = %s", (thread.id,)
        ).fetchone()
        return row and row[0]

    archive.save_channel(thread)
    assert archive.channel_name(thread.id) is None
    assert owner() is None
    archive.save_channel(thread, archived=True)  # listed by its own ID
    assert archive.channel_name(thread.id) == thread.name
    archive.save_channel(thread)  # still listed
    assert archive.channel_name(thread.id) == thread.name
    archive.save_channel(thread, archived=False)  # taken off the list
    assert archive.channel_name(thread.id) is None
    assert owner() is None


# ---------- commits whose outcome is unknown ----------


def test_connection_lost_after_the_server_committed(archive: Archive, proxy: BreakingProxy) -> None:
    """The write happened, so its file must survive the error."""
    broken = Archive(proxy.connect(), KEYRING, archive.blobs)
    msg, data = with_file(1, 5001)
    proxy.cut = "after"
    with pytest.raises(CommitUnknownError):
        broken.save_message(msg, "backfill", data)
    assert proxy.server_confirmed.is_set(), "the server must have committed"
    assert archive.read_message(1) is not None
    assert archive.read_attachment(5001) == data[5001]
    assert not archive.save_message(msg, "backfill", data)  # trying again does no harm
    assert archive.sweep_orphans(timedelta(0)) == 0
    assert archive.read_attachment(5001) == data[5001]
    assert ALEX.id not in broken._keys


def test_connection_lost_before_the_commit_arrived(
    archive: Archive, proxy: BreakingProxy, tmp_path: Path
) -> None:
    """Nothing was written, but the client can't tell: the file waits for the orphan sweep."""
    archive.save_message(*_live(1, 5001))
    broken = Archive(proxy.connect(), KEYRING, archive.blobs)
    msg, data = with_file(2, 5002)
    proxy.cut = "before"
    with pytest.raises(CommitUnknownError):
        broken.save_message(msg, "backfill", data)
    assert archive.read_message(2) is None
    assert len(blob_files(tmp_path / "blobs")) == 2
    for path in blob_files(tmp_path / "blobs"):
        make_old(path)
    assert archive.sweep_orphans() == 1
    assert archive.read_attachment(5001) is not None
    assert archive.save_message(msg, "backfill", data)


def _erased(a: Archive) -> bool:
    a.sweep()
    return a.is_excluded(ALEX.id) and a.stored_ids(GENERAL) == [] and not blob_files(a.blobs.root)


REPEATED: dict[str, tuple[Callable[[Archive], object], Callable[[Archive], object]]] = {
    "opt_out": (lambda a: a.opt_out(SAM.id), lambda a: a.is_excluded(SAM.id)),
    "opt_in": (lambda a: a.opt_in(ROBIN.id), lambda a: not a.is_excluded(ROBIN.id)),
    "erase": (lambda a: a.erase(ALEX.id), _erased),
    "ensure_guild": (
        lambda a: a.ensure_guild(GUILD, "Renamed"),
        lambda a: count(a.conn, "SELECT count(*) FROM guilds WHERE name = 'Renamed'") == 1,
    ),
    "save_channel": (
        lambda a: a.save_channel(replace(THREAD, owner_id=ALEX.id)),
        lambda a: a.channel_name(THREAD.id) == THREAD.name,
    ),
    "redact_channel": (
        lambda a: a.redact_channel(GENERAL),
        lambda a: a.stored_ids(GENERAL) == [] and a.finish_deleted_channels() == 0,
    ),
    "apply_retention": (
        lambda a: a.apply_retention(T0 + timedelta(days=100)),
        lambda a: a.stored_ids(GENERAL) == [],
    ),
    "advance_cursor": (
        lambda a: a.advance_cursor(GENERAL, 5, 9, True),
        lambda a: a.cursor(GENERAL) == Cursor(5, 9, True),
    ),
    "note_refused": (
        lambda a: a.note_refused(GENERAL, [77], [76]),
        lambda a: a.refused_messages() == {GENERAL: (77,)},
    ),
    "attach_file": (
        lambda a: a.attach_file(1, 5001, b"D" * 1024),
        lambda a: a.read_attachment(5001) == b"D" * 1024 and len(blob_files(a.blobs.root)) == 1,
    ),
    "save_message, edited": (
        lambda a: a.save_message(edited_at(T0 + timedelta(hours=1)), "live"),
        lambda a: (a.read_message(1) or {})["content"] == "edited" and a.revisions(1) == 1,
    ),
    "delete_message": (
        lambda a: a.delete_message(1, GENERAL),
        lambda a: (
            count(a.conn, "SELECT count(*) FROM redactions") == 1
            and count(a.conn, "SELECT count(*) FROM early_deletions") == 0
        ),
    ),
    "delete_on_request": (
        lambda a: a.delete_on_request(1, "member_request"),
        lambda a: (
            a.read_message(1) is None
            and count(a.conn, "SELECT count(*) FROM rights.deleted_messages") == 1
        ),
    ),
    "save_profile": (
        lambda a: a.save_profile(SAM, T0),
        lambda a: count(a.conn, "SELECT count(*) FROM author_profiles") == 1,
    ),
    "save_channel, back on the list": (
        lambda a: a.save_channel(Channel(GENERAL, GUILD, "general"), True, Listing(T0, True)),
        lambda a: (
            a.gaps() == [Gap(GENERAL, T0 - timedelta(days=1), T0 + timedelta(seconds=1))]
            and [c.listed for c in a.stored_channels()] == [True]
        ),
    ),
    "read_passed_over": (
        lambda a: a.read_passed_over(GENERAL),
        lambda a: [g.asked for g in a.gaps()] == [True],
    ),
    "gap_was_read": (
        lambda a: a.gap_was_read(Gap(GENERAL, T0, T0 + timedelta(days=1))),
        lambda a: a.gaps() == [],
    ),
    "unlist": (
        lambda a: a.unlist(GENERAL),
        lambda a: not any(c.listed for c in a.stored_channels()),
    ),
    "expire_early": (
        lambda a: a.expire_early(timedelta(0)),
        lambda a: count(a.conn, "SELECT count(*) FROM early_deletions") == 0,
    ),
}


@pytest.mark.parametrize("name", REPEATED)
def test_every_write_can_be_repeated_after_an_unknown_commit(
    archive: Archive, proxy: BreakingProxy, pg_conn: Conn, name: str
) -> None:
    """The server committed, the caller doesn't know, and calls the method again."""
    call, holds = REPEATED[name]
    msg, data = with_file(1, 5001)
    archive.save_message(msg, "live", None if name == "attach_file" else data)
    archive.opt_out(ROBIN.id)
    if name == "save_channel":
        start_thread(archive, THREAD.id)
    if name == "save_channel, back on the list":
        general = Channel(GENERAL, GUILD, "general")
        archive.save_channel(general, True, Listing(T0 - timedelta(days=1), True))
        archive.unlist(GENERAL)
    if name in ("read_passed_over", "gap_was_read"):
        pg_conn.execute(
            "INSERT INTO rights.capture_gaps VALUES (%s, %s, %s)",
            (GENERAL, T0, T0 + timedelta(days=1)),
        )
    if name == "gap_was_read":
        archive.read_passed_over(GENERAL)
    if name == "expire_early":
        archive.delete_message(99, GENERAL)
    if name == "apply_retention":
        pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))
    broken = Archive(proxy.connect(), KEYRING, archive.blobs)
    proxy.cut = "after"
    with pytest.raises(CommitUnknownError):
        call(broken)
    assert proxy.server_confirmed.is_set()
    call(archive)
    assert holds(archive)


@pytest.mark.parametrize("nth", range(1, 6))
@pytest.mark.parametrize("name", ["redact_channel", "apply_retention"])
def test_later_commits_of_a_long_removal_can_be_unknown_too(
    archive: Archive,
    proxy: BreakingProxy,
    pg_conn: Conn,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    nth: int,
) -> None:
    """Both take several transactions; any of their first five commits may go unreported."""
    monkeypatch.setattr(store, "_BATCH", 2)
    archive.save_channel(THREAD, True)
    for mid in (1, 2, 3):
        msg, data = with_file(mid, 5000 + mid)
        archive.save_message(msg, "live", data)
    archive.save_message(message(4, channel=THREAD.id), "live")
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))

    def remove(a: Archive) -> object:
        if name == "redact_channel":
            return a.redact_channel(GENERAL)
        return a.apply_retention(T0 + timedelta(days=100))

    broken = Archive(proxy.connect(), KEYRING, archive.blobs)
    proxy.cut, proxy.skip = "after", nth - 1
    with pytest.raises(CommitUnknownError):
        remove(broken)
    remove(archive)
    archive.sweep()
    assert archive.stored_ids(GENERAL) == archive.stored_ids(THREAD.id) == []
    assert archive.finish_deleted_channels() == 0
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 4
    assert blob_files(archive.blobs.root) == []


def _live(mid: int, aid: int) -> tuple[Message, str, dict[int, bytes]]:
    msg, data = with_file(mid, aid)
    return msg, "live", data


def test_connection_lost_before_the_commit_was_sent(
    archive: Archive, second: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Certainly not written: the file goes at once."""
    pid = second.conn.info.backend_pid
    put = second.blobs.put

    def put_then_lose_the_connection(sealed: bytes) -> tuple[str, bytes]:
        out = put(sealed)
        archive.conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        return out

    monkeypatch.setattr(second.blobs, "put", put_then_lose_the_connection)
    with pytest.raises(StoreError) as caught:
        second.save_message(*_live(1, 5001))
    assert not isinstance(caught.value, CommitUnknownError)
    assert blob_files(tmp_path / "blobs") == []
    assert archive.read_message(1) is None


# ---------- newer versions ----------


def test_newer_version_replaces_the_text(archive: Archive, tmp_path: Path) -> None:
    keep, drop, new = image(5001), image(5002), image(5003)
    data = {a.id: bytes([65 + i]) * 1024 for i, a in enumerate((keep, drop, new))}
    archive.save_message(message(1, content="old", attachments=(keep, drop)), "backfill", data)
    newer = replace(
        message(1, content="new", attachments=(keep, new)), edited_at=T0 + timedelta(hours=1)
    )
    assert archive.save_message(newer, "backfill", data)
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "new"
    assert archive.revisions(1) == 1
    assert archive.read_attachment(5001) == data[5001]
    assert archive.read_attachment(5002) is None
    assert archive.read_attachment(5003) == data[5003]
    archive.sweep()
    assert len(blob_files(tmp_path / "blobs")) == 2


def test_same_or_older_version_changes_nothing(archive: Archive) -> None:
    archive.save_message(message(1, content="posted"), "live")
    archive.save_message(edited_at(T0 + timedelta(hours=2)), "live")
    for when in (None, T0 + timedelta(hours=1), T0 + timedelta(hours=2)):
        assert not archive.save_message(
            replace(message(1, content="stale page"), edited_at=when), "backfill"
        )
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "edited"


# ---------- expiry, timeouts, sweeps, key caches ----------


def test_early_markers_expire(archive: Archive, pg_conn: Conn) -> None:
    archive.delete_message(1, GENERAL)
    assert archive.expire_early() == 0
    pg_conn.execute("UPDATE early_deletions SET seen_at = now() - interval '25 hours'")
    archive.delete_message(3, GENERAL)
    assert archive.expire_early() == 1
    assert not archive.save_message(message(3), "backfill")  # the fresh marker still works


def test_every_store_connection_has_its_timeouts(archive: Archive, second: Archive) -> None:
    for a in (archive, second):
        row = a.conn.execute(
            "SELECT current_setting('lock_timeout'), current_setting('transaction_timeout')"
        ).fetchone()
        assert row == (store.LOCK_TIMEOUT, store.TRANSACTION_TIMEOUT)
    assert timedelta(minutes=5) * 4 < store.ORPHAN_GRACE


def test_lock_timeout_can_be_retried(archive: Archive, second: Archive) -> None:
    archive.conn.execute("SET lock_timeout = '200ms'")
    with second._write():
        second._lock_message(1)
        with pytest.raises(StoreError) as caught:
            archive.save_message(message(1), "live")
        assert caught.value.sqlstate == "55P03"
        assert caught.value.retryable
    assert archive.save_message(message(1), "live")


def test_a_write_that_takes_too_long_is_ended(
    archive: Archive, second: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second.conn.execute("SET transaction_timeout = '300ms'")
    put = second.blobs.put

    def slow_put(sealed: bytes) -> tuple[str, bytes]:
        time.sleep(1)
        return put(sealed)

    monkeypatch.setattr(second.blobs, "put", slow_put)
    with pytest.raises(StoreError):
        second.save_message(*_live(1, 5001))
    assert archive.read_message(1) is None
    assert blob_files(tmp_path / "blobs") == []
    with pytest.raises(StoreError) as caught:  # the server closed the connection with it
        second.is_excluded(ALEX.id)
    assert not caught.value.retryable


def test_orphan_sweep_refuses_beside_an_empty_database(
    archive: Archive, pg_conn: Conn, tmp_path: Path
) -> None:
    archive.save_message(*_live(1, 5001))
    (path,) = blob_files(tmp_path / "blobs")
    make_old(path)
    pg_conn.execute("DELETE FROM attachments")  # as if beside the wrong database
    with pytest.raises(SweepRefusedError):
        archive.sweep_orphans()
    assert path.exists()
    assert archive.sweep_orphans(allow_all=True) == 1


def test_erasure_clears_cached_keys_in_every_archive(archive: Archive, second: Archive) -> None:
    second.save_message(message(1, author=ROBIN), "live")
    assert ROBIN.id in second._keys
    archive.erase(ROBIN.id)
    second.save_message(message(2, author=SAM), "live")  # its next write notices
    assert ROBIN.id not in second._keys
    archive.erase(SAM.id)
    second.sweep()  # and so does an idle writer's periodic sweep
    assert second._keys == {}


# ---------- removal ----------


def test_redact_message_waits_for_a_save_in_flight(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    """Called in SQL directly, as a batch does: the function takes the lock itself."""
    with second._write():
        assert second.save_message(message(1), "live")
        t, _ = in_thread(
            lambda: pg_conn.execute("SELECT * FROM redact_message(1, 'retention')").fetchall()
        )
        assert blocked(t), "it must wait for the save"
    t.join(5)
    assert archive.read_message(1) is None
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 1


def test_erasure_and_deletion_of_the_same_message_do_not_deadlock(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    for mid in (1, 2):
        archive.save_message(message(mid), "live")
    with second._write():
        second._lock_message(1)  # a deletion begins …
        t, out = in_thread(lambda: archive.erase(ALEX.id))
        t.join(0.7)
        second.delete_message(1, GENERAL)  # … and goes on while the erasure runs or waits
    t.join(5)
    assert out == [0]
    assert archive.stored_ids(GENERAL) == []
    assert count(pg_conn, "SELECT count(*) FROM redactions") <= 1  # if the deletion was first


def test_retention_in_batches(
    archive: Archive, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_BATCH", 2)
    archive.save_channel(Channel(MEDIA, GUILD, "media"), True)
    now = T0 + timedelta(days=100)
    for mid in range(1, 6):
        archive.save_message(replace(message(mid), created_at=now - timedelta(days=40)), "live")
    archive.save_message(replace(message(6), created_at=now - timedelta(days=5)), "live")
    elsewhere = replace(message(7, channel=MEDIA), created_at=now - timedelta(days=40))
    archive.save_message(elsewhere, "live")
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))
    assert archive.apply_retention(now) == 5
    assert archive.stored_ids(GENERAL) == [6]
    assert archive.stored_ids(MEDIA) == [7]
    assert pg_conn.execute("SELECT channel_id, redacted FROM retention_runs").fetchall() == [
        (GENERAL, 5)
    ]
    assert archive.apply_retention(now) == 0


def test_deleted_channel_goes_with_its_threads(
    archive: Archive, pg_conn: Conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_BATCH", 2)
    archive.save_channel(Channel(MEDIA, GUILD, "media", parent_id=GENERAL), True)  # not a thread
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(THREAD, True)
    assert archive.channel_name(THREAD.id) is not None
    for mid in (1, 2, 3):
        archive.save_message(message(mid), "live")
    archive.save_message(*_live(4, 5001))
    archive.save_message(message(5, channel=THREAD.id), "live")
    archive.save_message(message(6, channel=MEDIA), "live")
    assert archive.redact_channel(GENERAL) == 6
    assert archive.stored_ids(MEDIA) == [6]
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 6
    assert archive.channel_name(THREAD.id) is None
    assert blob_files(tmp_path / "blobs") == []
    # A page that was on its way, and a late sighting of the thread, bring nothing back.
    assert not archive.save_message(message(7), "backfill")
    assert not archive.save_message(message(8, channel=THREAD.id), "backfill")
    archive.save_channel(THREAD, True)
    assert archive.channel_name(THREAD.id) is None
    assert archive.redact_channel(GENERAL) == 0


def test_channel_deletion_waits_for_a_save_in_flight(archive: Archive, second: Archive) -> None:
    with second._write():
        assert second.save_message(message(1), "backfill")
        t, out = in_thread(lambda: archive.redact_channel(GENERAL))
        assert blocked(t), "the message in flight must not be missed"
    t.join(5)
    assert out == [1]
    assert archive.stored_ids(GENERAL) == []


def test_thread_first_seen_after_its_channel_was_deleted(archive: Archive) -> None:
    """It was listed, its channel was deleted, and only then is it stored."""
    archive.redact_channel(GENERAL)
    archive.save_channel(THREAD)
    with suppress(StoreError):  # no such channel
        archive.save_message(message(1, channel=THREAD.id), "backfill")
    assert archive.read_message(1) is None
    archive.save_channel(THREAD)
    assert archive.channel_name(THREAD.id) is None


def test_channel_deletion_waits_for_a_new_thread_in_flight(
    archive: Archive, second: Archive
) -> None:
    with second._write():
        second.save_channel(THREAD)
        t, _ = in_thread(lambda: archive.redact_channel(GENERAL))
        assert blocked(t), "the thread in flight must not be missed"
    t.join(5)
    assert not archive.save_message(message(1, channel=THREAD.id), "backfill")


def test_threads_of_a_deleted_channel_take_no_message_after_a_crash(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process stopped after marking the channel, before marking its thread."""
    archive.save_channel(THREAD)
    archive.save_message(message(1, channel=THREAD.id), "live")
    mark = archive._mark_channel_deleted

    def stop_at_the_thread(channel_id: int) -> bool:
        if channel_id == THREAD.id:
            raise KeyboardInterrupt
        return mark(channel_id)

    monkeypatch.setattr(archive, "_mark_channel_deleted", stop_at_the_thread)
    with pytest.raises(KeyboardInterrupt):
        archive.redact_channel(GENERAL)
    monkeypatch.undo()
    assert not archive.save_message(message(2, channel=THREAD.id), "backfill")


def test_interrupted_channel_deletion_is_finished(
    archive: Archive, second: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process stopped between two batches; the next one starts up."""
    monkeypatch.setattr(store, "_BATCH", 2)
    archive.save_channel(THREAD, True)
    for mid in range(1, 6):
        archive.save_message(message(mid), "live")
    archive.save_message(message(6, channel=THREAD.id), "live")

    def stop(paths: list[str] | None = None) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(archive, "sweep", stop)
    with pytest.raises(KeyboardInterrupt):
        archive.redact_channel(GENERAL)
    assert second.stored_ids(GENERAL) == [3, 4, 5]
    assert second.finish_deleted_channels() == 4
    assert second.stored_ids(GENERAL) == second.stored_ids(THREAD.id) == []
    assert second.finish_deleted_channels() == 0


def test_retention_covers_threads_and_their_names(archive: Archive, pg_conn: Conn) -> None:
    know(archive, ROBIN)
    start_thread(archive, THREAD.id)
    archive.save_channel(THREAD, True)
    assert archive.channel_name(THREAD.id) is not None
    now = T0 + timedelta(days=100)  # THREAD's ID is from years earlier
    for mid, days in ((1, 40), (2, 5)):
        old = replace(message(mid, channel=THREAD.id), created_at=now - timedelta(days=days))
        archive.save_message(old, "live")
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))
    assert archive.apply_retention(now) == 2  # and the message it was started from
    assert archive.stored_ids(THREAD.id) == [2]
    assert archive.channel_name(THREAD.id) is None
    archive.save_channel(THREAD, True)  # listed again: the old name stays away
    assert archive.channel_name(THREAD.id) is None


def test_saving_a_thread_does_not_wait_for_its_readers(archive: Archive, second: Archive) -> None:
    archive.save_channel(THREAD)
    archive.conn.execute("SET lock_timeout = '50ms'")
    with second._write():
        second.conn.execute(
            "SELECT 1 FROM channels WHERE channel_id = %s FOR KEY SHARE", (THREAD.id,)
        )
        assert archive.save_channel(THREAD) is ChannelSaved.STORED


def test_unknown_channels_are_reported(archive: Archive) -> None:
    assert archive.redact_channel(MEDIA) is None
    assert archive.redact_channel(GENERAL) == 0
    unplaced = archive.save_channel(replace(THREAD, parent_id=MEDIA))
    assert unplaced is ChannelSaved.PARENT_NOT_STORED
    assert archive.save_channel(Channel(GENERAL, GUILD, "general")) is ChannelSaved.DELETED
    assert archive.save_channel(THREAD) is ChannelSaved.DELETED
    assert archive.save_channel(Channel(MEDIA, GUILD, "media")) is ChannelSaved.STORED


def test_message_of_a_channel_not_stored_yet(archive: Archive) -> None:
    with pytest.raises(ChannelNotStoredError):
        archive.save_message(message(1, channel=MEDIA), "live")
    archive.save_channel(Channel(MEDIA, GUILD, "media"), True)
    assert archive.save_message(message(1, channel=MEDIA), "live")


@pytest.mark.parametrize("first", ["erasure", "batch"])
@pytest.mark.parametrize("batch", ["retention", "channel"])
def test_a_batch_and_an_erasure_at_the_same_time(
    archive: Archive, second: Archive, pg_conn: Conn, batch: str, first: str
) -> None:
    """Whichever comes first, the other waits, and both finish with every message gone once. Who
    leaves first leaves no record."""
    now = T0 + timedelta(days=100)
    for mid, author in ((1, ALEX), (2, SAM), (3, ALEX), (4, SAM)):
        archive.save_message(message(mid, author=author), "live")
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))

    def remove(a: Archive) -> object:
        return a.apply_retention(now) if batch == "retention" else a.redact_channel(GENERAL)

    def erase(a: Archive) -> object:
        return a.erase(ALEX.id)

    one, other = (erase, remove) if first == "erasure" else (remove, erase)
    with second._write():  # done, but not committed
        one(second)
        t, out = in_thread(lambda: other(archive))
        assert blocked(t)
    t.join(8)
    assert len(out) == 1, "it must finish, without an error"
    assert archive.stored_ids(GENERAL) == []
    assert count(pg_conn, "SELECT count(*) FROM redactions") == (2 if first == "erasure" else 4)
    assert archive.is_excluded(ALEX.id)


def test_listed_private_thread_in_an_unlisted_channel(archive: Archive, pg_conn: Conn) -> None:
    """The channel's row is needed, but nothing of the channel itself is captured."""
    private = replace(THREAD, id=MEDIA + 500, parent_id=MEDIA, private=True)
    picked = select([Channel(MEDIA, GUILD, "media"), private], [private.id])
    for channel in picked.parents:
        archive.save_channel(channel, archived=False)
    for channel in picked.chosen:
        archive.save_channel(channel, archived=True)
    assert archive.save_message(message(1, channel=private.id), "backfill")
    rows = pg_conn.execute(
        "SELECT channel_id, archived FROM channels WHERE channel_id = ANY(%s) ORDER BY channel_id",
        ([MEDIA, private.id],),
    ).fetchall()
    assert rows == [(MEDIA, False), (private.id, True)]
    assert MEDIA not in [c.id for c in picked.chosen]


def test_not_stored_and_deleted_are_different_answers(archive: Archive) -> None:
    """Taking the first for the second would drop the thread for good."""
    unplaced = archive.save_channel(replace(THREAD, parent_id=MEDIA))
    archive.redact_channel(GENERAL)
    assert unplaced != archive.save_channel(THREAD)


@pytest.mark.parametrize("where", [GENERAL, THREAD.id])
def test_messages_past_the_retention_are_not_stored(
    archive: Archive, pg_conn: Conn, where: int
) -> None:
    """A backfill doesn't write what the next retention run removes."""
    archive.save_channel(THREAD, True)
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (GENERAL,))
    now = datetime.now(UTC)
    old = replace(message(1, channel=where), created_at=now - timedelta(days=31))
    assert not archive.save_message(old, "backfill")
    assert archive.save_message(replace(old, id=2, created_at=now - timedelta(days=29)), "backfill")
    assert archive.stored_ids(where) == [2]
    assert archive.apply_retention() == 0
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 0


def test_file_names_hold_no_member_id(archive: Archive, pg_conn: Conn) -> None:
    pic = image(5001, f"<@{SAM.id}>.png")
    archive.save_message(message(1, attachments=(pic,)), "live")
    row = pg_conn.execute("SELECT sealed_meta FROM attachments").fetchone()
    assert row is not None
    opened = open_sealed(archive._keys[ALEX.id][1], bytes(row[0]), b"attachment:5001:meta")
    assert str(SAM.id).encode() not in opened


# ---------- progress and files ----------


def test_cursor_only_widens(archive: Archive) -> None:
    assert archive.cursor(GENERAL) == Cursor()
    assert archive.advance_cursor(GENERAL, oldest=50, newest=90) == Cursor(50, 90)
    assert archive.advance_cursor(GENERAL, oldest=20) == Cursor(20, 90)
    assert archive.advance_cursor(GENERAL, oldest=40, newest=70) == Cursor(20, 90)
    assert archive.advance_cursor(GENERAL, backfill_done=True) == Cursor(20, 90, True)
    assert archive.advance_cursor(GENERAL, newest=95) == Cursor(20, 95, True)


def test_stored_ids_in_a_range(archive: Archive) -> None:
    for mid in (1, 2, 3, 4, 5):
        archive.save_message(message(mid), "live")
    archive.delete_message(3, GENERAL)
    assert archive.stored_ids(GENERAL, 1, 5) == [2, 4]
    assert archive.stored_ids(GENERAL, limit=2) == [1, 2]
    assert archive.stored_ids(MEDIA) == []


def test_file_attached_later(archive: Archive) -> None:
    msg, data = with_file(1, 5001)
    archive.save_message(msg, "backfill")
    assert archive.files_missing(GENERAL) == [(1, 5001)]
    assert not archive.attach_file(1, 5001, b"cut off")
    assert not archive.attach_file(2, 5001, data[5001])  # not that message's file
    assert archive.attach_file(1, 5001, data[5001])
    assert archive.read_attachment(5001) == data[5001]
    assert archive.files_missing(GENERAL) == []
    assert not archive.attach_file(1, 5001, data[5001])


def test_no_file_attached_for_excluded_members_or_removed_messages(
    archive: Archive, tmp_path: Path
) -> None:
    for mid, aid, author in ((1, 5001, ALEX), (2, 5002, SAM)):
        msg, _ = with_file(mid, aid, author)
        archive.save_message(msg, "backfill")
    archive.delete_message(1, GENERAL)
    archive.opt_out(SAM.id)
    assert not archive.attach_file(1, 5001, b"D" * 1024)
    assert not archive.attach_file(2, 5002, b"D" * 1024)
    assert blob_files(tmp_path / "blobs") == []


def test_files_over_the_cap_are_not_listed_as_missing(archive: Archive) -> None:
    archive.policy = CapturePolicy(max_attachment_bytes=100)
    archive.save_message(with_file(1, 5001)[0], "backfill")
    assert archive.files_missing(GENERAL) == []
