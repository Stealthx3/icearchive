"""What the capture engine needs from the store (migration 0003), against a real PostgreSQL."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from icearchive.model import Author, Channel, Message
from icearchive.policy import CapturePolicy
from icearchive.store import archive as store
from icearchive.store.archive import (
    Archive,
    CommitUnknownError,
    Cursor,
    StoreError,
    SweepRefusedError,
)
from tests.breaking_proxy import BreakingProxy
from tests.conftest import TEST_DSN
from tests.pg import KEYRING, PAYLOAD, Conn, blob_files, blocked, count, in_thread
from tests.synthetic import ALEX, GENERAL, GUILD, MEDIA, ROBIN, SAM, T0, image, message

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
    archive.save_channel(THREAD, archived=True)
    assert "private title" not in dump(pg_conn)
    assert archive.channel_name(THREAD.id) == THREAD.name
    assert archive.channel_name(GENERAL) == "general"
    archive.save_channel(replace(THREAD, name="renamed"))
    assert archive.channel_name(THREAD.id) == "renamed"


def test_thread_name_goes_with_its_owner(archive: Archive, pg_conn: Conn) -> None:
    archive.save_channel(THREAD)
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
    archive.save_channel(replace(THREAD, owner_id=None))
    assert archive.channel_name(THREAD.id) is None
    archive.opt_out(SAM.id)
    other = replace(THREAD, id=THREAD.id + 1, owner_id=SAM.id)
    archive.save_channel(other)
    assert archive.channel_name(other.id) is None
    assert count(pg_conn, "SELECT count(*) FROM channels") == 3
    assert count(pg_conn, "SELECT count(*) FROM authors") == 0


def test_database_refuses_a_thread_name_in_clear(archive: Archive, pg_conn: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO channels (channel_id, guild_id, kind, name) VALUES (5, %s, 'thread', 'x')",
            (GUILD,),
        )


# ---------- commits whose outcome is unknown ----------


@pytest.fixture
def proxy(archive: Archive) -> Iterator[BreakingProxy]:
    p = BreakingProxy(TEST_DSN)
    yield p
    p.close()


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
    archive.save_edit(1, ALEX, T0 + timedelta(hours=2), PAYLOAD)
    for when in (None, T0 + timedelta(hours=1), T0 + timedelta(hours=2)):
        assert not archive.save_message(
            replace(message(1, content="stale page"), edited_at=when), "backfill"
        )
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "edited"


# ---------- expiry, timeouts, sweeps, key caches ----------


def test_early_markers_and_edits_expire(archive: Archive, pg_conn: Conn) -> None:
    archive.delete_message(1, GENERAL)
    archive.save_edit(2, ALEX, T0, PAYLOAD)
    assert archive.expire_early() == 0
    pg_conn.execute("UPDATE early_deletions SET seen_at = now() - interval '25 hours'")
    pg_conn.execute("UPDATE early_edits SET seen_at = now() - interval '25 hours'")
    archive.delete_message(3, GENERAL)
    assert archive.expire_early() == 2
    assert count(pg_conn, "SELECT count(*) FROM early_edits") == 0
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
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 2


def test_retention_in_batches(
    archive: Archive, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_BATCH", 2)
    archive.save_channel(Channel(MEDIA, GUILD, "media"))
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
    archive.save_channel(Channel(MEDIA, GUILD, "media", parent_id=GENERAL))  # not a thread
    archive.save_channel(THREAD)
    for mid in (1, 2, 3):
        archive.save_message(message(mid), "live")
    archive.save_message(*_live(4, 5001))
    archive.save_message(message(5, channel=THREAD.id), "live")
    archive.save_message(message(6, channel=MEDIA), "live")
    assert archive.redact_channel(GENERAL) == 5
    assert archive.stored_ids(MEDIA) == [6]
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 5
    assert archive.channel_name(THREAD.id) is None
    assert blob_files(tmp_path / "blobs") == []
    # A page that was on its way, and a late sighting of the thread, bring nothing back.
    assert not archive.save_message(message(7), "backfill")
    archive.save_channel(THREAD)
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
