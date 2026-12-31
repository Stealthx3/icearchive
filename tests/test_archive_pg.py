"""The capture store against a real PostgreSQL (CI postgres job, or ICEARCHIVE_TEST_DSN)."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from icearchive.crypto import new_key
from icearchive.store.archive import Archive, Keyring
from icearchive.store.blobs import BlobStore
from icearchive.store.migrate import migrate
from tests.conftest import TEST_DSN
from tests.synthetic import ALEX, GENERAL, GUILD, ROBIN, SAM, T0, image, message

pytestmark = pytest.mark.pg
Conn = psycopg.Connection[tuple[Any, ...]]


@pytest.fixture
def archive(pg_conn: Conn, tmp_path: Path) -> Archive:
    migrate(pg_conn)
    a = Archive(
        pg_conn,
        Keyring("kek-test", new_key(), b"pepper-for-tests-only-0123456789"),
        BlobStore(tmp_path / "blobs"),
    )
    a.ensure_guild(GUILD, "Example Server")
    a.ensure_channel(GENERAL, GUILD, "general")
    return a


def count(conn: Conn, sql: str, *params: object) -> int:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


def test_message_is_sealed_and_reads_back(archive: Archive, pg_conn: Conn) -> None:
    assert archive.save_message(message(1, content="hello archive"), "backfill")
    raw = pg_conn.execute("SELECT sealed FROM message_revisions WHERE message_id = 1").fetchone()
    assert raw is not None
    assert b"hello archive" not in bytes(raw[0])
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "hello archive"
    assert got["revision"] == 0


def test_one_key_per_author_reused(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1), "backfill")
    archive.save_message(message(2), "live")
    archive.forget_cached_keys()
    archive.save_message(message(3), "live")  # unwraps the stored key again
    archive.save_message(message(4, author=SAM), "live")
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 2
    assert (
        count(
            pg_conn,
            "SELECT count(DISTINCT key_id) FROM message_revisions"
            " JOIN messages USING (message_id) WHERE author_id = %s",
            ALEX.id,
        )
        == 1
    )


def test_duplicate_is_ignored(archive: Archive) -> None:
    assert archive.save_message(message(1), "backfill")
    assert not archive.save_message(message(1), "live")


def test_opted_out_member_is_never_stored(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    assert not archive.save_message(message(1, author=SAM), "live")
    assert not archive.save_profile(SAM)
    assert count(pg_conn, "SELECT count(*) FROM authors WHERE author_id = %s", SAM.id) == 0
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 0
    archive.opt_in(SAM.id)
    assert archive.save_message(message(2, author=SAM), "live")


def test_opt_out_list_holds_no_id(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    row = pg_conn.execute("SELECT author_hash FROM opt_outs").fetchone()
    assert row is not None
    assert str(SAM.id).encode() not in bytes(row[0])
    assert len(bytes(row[0])) == 32


def test_erased_member_is_never_captured_again(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1, author=ROBIN), "backfill")
    archive.erase(ROBIN.id)
    assert not archive.save_message(message(2, author=ROBIN), "live")
    assert count(pg_conn, "SELECT count(*) FROM messages") == 0


def test_removed_message_is_not_restored_by_backfill(archive: Archive) -> None:
    archive.save_message(message(1), "live")
    assert archive.delete_message(1)
    assert not archive.save_message(message(1), "backfill")
    assert archive.read_message(1) is None


def test_edits_become_revisions_once(archive: Archive) -> None:
    archive.save_message(message(1, content="first"), "live")
    when = T0 + timedelta(hours=1)
    payload = {"content": "second", "embeds": [], "mentions": []}
    assert archive.save_edit(1, ALEX, when, payload)
    assert not archive.save_edit(1, ALEX, when, payload)  # the same edit seen twice
    got = archive.read_message(1)
    assert got is not None
    assert (got["content"], got["revision"]) == ("second", 1)


def test_edit_of_unknown_or_foreign_message_skipped(archive: Archive) -> None:
    payload = {"content": "x", "embeds": [], "mentions": []}
    assert not archive.save_edit(99, ALEX, T0, payload)
    archive.save_message(message(1), "live")
    assert not archive.save_edit(1, SAM, T0 + timedelta(minutes=1), payload)


def test_attachment_sealed_on_disk_and_removed_with_message(
    archive: Archive, pg_conn: Conn, tmp_path: Path
) -> None:
    pic = image(5001)
    archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: b"PNG synthetic bytes"})
    row = pg_conn.execute("SELECT blob_path FROM attachments WHERE attachment_id = 5001").fetchone()
    assert row is not None
    on_disk = (tmp_path / "blobs" / row[0]).read_bytes()
    assert b"PNG synthetic bytes" not in on_disk
    assert archive.read_attachment(5001) == b"PNG synthetic bytes"
    archive.delete_message(1)
    assert not (tmp_path / "blobs" / row[0]).exists()
    assert count(pg_conn, "SELECT count(*) FROM attachments") == 0


def test_attachment_without_bytes_keeps_metadata(archive: Archive) -> None:
    pic = image(5002)
    archive.save_message(message(1, attachments=(pic,)), "live")
    assert archive.read_attachment(5002) is None


def test_bulk_delete_counts_stored_messages(archive: Archive, pg_conn: Conn) -> None:
    for mid in (1, 2, 3):
        archive.save_message(message(mid), "live")
    assert archive.delete_messages([1, 2, 404]) == 2
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 2  # never captured: no marker


def test_profile_snapshot_sealed(archive: Archive, pg_conn: Conn) -> None:
    assert archive.save_profile(ALEX, T0)
    row = pg_conn.execute("SELECT sealed FROM author_profiles").fetchone()
    assert row is not None
    assert b"Alex Example" not in bytes(row[0])


def _blocked(thread: threading.Thread) -> bool:
    thread.join(0.7)
    return thread.is_alive()


def test_opt_out_waits_for_a_write_in_flight(archive: Archive, pg_conn: Conn) -> None:
    """An opt-out can't slip in between a write's check and its commit."""
    other = psycopg.connect(TEST_DSN)
    try:
        second = Archive(other, archive.keyring, archive.blobs)
        with pg_conn.transaction():
            assert archive._admit(SAM.id)  # a write in flight holds the member's lock shared
            t = threading.Thread(target=second.opt_out, args=(SAM.id,))
            t.start()
            assert _blocked(t), "the opt-out must wait for the write in flight"
        t.join(5)
        assert not t.is_alive()
        assert archive.is_excluded(SAM.id)
    finally:
        other.close()


def test_write_after_an_opt_out_in_flight_is_refused(archive: Archive, pg_conn: Conn) -> None:
    """A backfill page written while the member opts out stores nothing of theirs."""
    other = psycopg.connect(TEST_DSN, autocommit=True)
    try:
        second = Archive(other, archive.keyring, archive.blobs)
        result: list[bool] = []
        with other.transaction():
            second._lock_member(SAM.id, exclusive=True)
            other.execute(
                "INSERT INTO opt_outs (author_hash) VALUES (%s)",
                (archive.keyring.author_hash(SAM.id),),
            )
            # The early check outside the transaction still sees no opt-out (uncommitted) …
            t = threading.Thread(
                target=lambda: result.append(archive.save_message(message(1, author=SAM), "live"))
            )
            t.start()
            assert _blocked(t), "the write must wait for the opt-out in flight"
        t.join(5)
        assert result == [False]  # … but the check under the lock does
        assert count(pg_conn, "SELECT count(*) FROM messages") == 0
        assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 0
    finally:
        other.close()


def test_other_members_writes_are_not_held_up(archive: Archive) -> None:
    other = psycopg.connect(TEST_DSN, autocommit=True)
    try:
        second = Archive(other, archive.keyring, archive.blobs)
        with other.transaction():
            second._lock_member(SAM.id, exclusive=True)
            assert archive.save_message(message(1, author=ALEX), "live")
    finally:
        other.close()


def test_archive_needs_an_idle_connection(pg_conn: Conn, tmp_path: Path) -> None:
    pg_conn.autocommit = False
    pg_conn.execute("SELECT 1")  # opens a transaction
    with pytest.raises(RuntimeError, match="no transaction open"):
        Archive(pg_conn, Keyring("k", new_key(), b"p" * 32), BlobStore(tmp_path))
