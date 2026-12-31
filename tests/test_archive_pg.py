"""The capture store against a real PostgreSQL (CI postgres job, or ICEARCHIVE_TEST_DSN)."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from icearchive.crypto import new_key, open_sealed
from icearchive.policy import CapturePolicy
from icearchive.store.archive import Archive, Keyring, RightsNotReadyError, StoreError
from icearchive.store.blobs import BlobStore
from icearchive.store.migrate import migrate
from tests.conftest import TEST_DSN
from tests.synthetic import ALEX, BOT, GENERAL, GUILD, ROBIN, SAM, T0, image, message

pytestmark = pytest.mark.pg
Conn = psycopg.Connection[tuple[Any, ...]]
KEYRING = Keyring("kek-test", new_key(), b"pepper-for-tests-only-0123456789")
PAYLOAD = {"content": "edited", "embeds": [], "mentions": []}


def make_archive(conn: Conn, root: Path, policy: CapturePolicy | None = None) -> Archive:
    return Archive(conn, KEYRING, BlobStore(root), policy)


@pytest.fixture
def archive(pg_conn: Conn, tmp_path: Path) -> Archive:
    migrate(pg_conn)
    Archive.initialize_rights(pg_conn, KEYRING)
    a = make_archive(pg_conn, tmp_path / "blobs")
    a.ensure_guild(GUILD, "Example Server")
    a.ensure_channel(GENERAL, GUILD, "general", archived=True)
    return a


@pytest.fixture
def second(archive: Archive) -> Iterator[Archive]:
    """A second writer on its own connection, like a second capture task."""
    other = psycopg.connect(TEST_DSN)
    try:
        yield Archive(other, KEYRING, archive.blobs)
    finally:
        other.close()


def count(conn: Conn, sql: str, *params: object) -> int:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


def in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    out: list[Any] = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    return t, out


def blocked(t: threading.Thread) -> bool:
    t.join(0.7)
    return t.is_alive()


def blob_files(root: Path) -> list[Path]:
    return [p for p in root.glob("*/*/*") if p.is_file()] if root.exists() else []


# ---------- sealing and keys ----------


def test_message_is_sealed_and_reads_back(archive: Archive, pg_conn: Conn) -> None:
    assert archive.save_message(message(1, content="hello archive"), "backfill")
    raw = pg_conn.execute("SELECT sealed FROM message_revisions WHERE message_id = 1").fetchone()
    assert raw is not None
    assert b"hello archive" not in bytes(raw[0])
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "hello archive"


def test_one_key_per_author_reused(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1), "backfill")
    archive.forget_cached_keys()
    archive.save_message(message(2), "live")  # unwraps the stored key
    archive.save_message(message(3, author=SAM), "live")
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 2


def test_concurrent_key_creation_settles_on_one_key(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    with second._write():
        second._author_key(SAM)  # the other writer made SAM's key and hasn't committed
        t, out = in_thread(lambda: archive.save_message(message(1, author=SAM), "live"))
        assert blocked(t), "the second key insert waits for the first"
    t.join(5)
    assert out == [True]
    n = count(pg_conn, "SELECT count(*) FROM keystore.author_keys WHERE author_id = %s", SAM.id)
    assert n == 1
    assert archive.read_message(1) is not None


def test_rollback_does_not_poison_the_key_cache(archive: Archive) -> None:
    bad = replace(message(1, author=SAM), channel_id=999)  # no such channel: the insert fails
    with pytest.raises(StoreError):
        archive.save_message(bad, "live")
    assert SAM.id not in archive._keys
    assert archive.save_message(message(2, author=SAM), "live")
    assert archive.read_message(2) is not None


def test_store_errors_carry_no_detail(archive: Archive) -> None:
    bad = replace(message(1), channel_id=999)
    with pytest.raises(StoreError) as caught:
        archive.save_message(bad, "live")
    assert str(caught.value).startswith("database error ")
    assert "999" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_read_errors_carry_no_detail(archive: Archive, pg_conn: Conn) -> None:
    pg_conn.execute("DROP TABLE message_revisions")
    with pytest.raises(StoreError, match=r"^database error 42P01$") as caught:
        archive.read_message(1)
    assert caught.value.__cause__ is None


def test_duplicate_is_ignored(archive: Archive) -> None:
    assert archive.save_message(message(1), "backfill")
    assert not archive.save_message(message(1), "live")


# ---------- rights schema checks ----------


def test_capture_refuses_without_rights_init(pg_conn: Conn, tmp_path: Path) -> None:
    migrate(pg_conn)
    with pytest.raises(RightsNotReadyError, match="rights init"):
        make_archive(pg_conn, tmp_path)


def test_changed_pepper_refused(archive: Archive, pg_conn: Conn, tmp_path: Path) -> None:
    other = Keyring(KEYRING.kek_id, KEYRING.kek, b"a-different-pepper-0123456789abc")
    with pytest.raises(RightsNotReadyError, match="pepper"):
        Archive(pg_conn, other, BlobStore(tmp_path))


def test_changed_kek_refused(archive: Archive, pg_conn: Conn, tmp_path: Path) -> None:
    other = Keyring(KEYRING.kek_id, new_key(), KEYRING.pepper)
    with pytest.raises(RightsNotReadyError, match="KEK"):
        Archive(pg_conn, other, BlobStore(tmp_path))


def test_rights_init_is_idempotent_and_refuses_lists_without_checks(
    archive: Archive, pg_conn: Conn
) -> None:
    assert Archive.initialize_rights(pg_conn, KEYRING) is False
    archive.opt_out(SAM.id)
    pg_conn.execute("DELETE FROM rights.key_checks")
    with pytest.raises(RightsNotReadyError, match="restore"):
        Archive.initialize_rights(pg_conn, KEYRING)


@pytest.mark.parametrize("left", ["messages", "authors", "redactions", "no schema"])
def test_rights_init_refuses_an_archive_that_lost_its_lists(
    archive: Archive, pg_conn: Conn, left: str
) -> None:
    """Archive data restored without the rights backup must not start with empty lists."""
    if left == "authors":
        archive.save_profile(ROBIN)
    else:
        archive.save_message(message(1, author=ROBIN), "live")
    if left == "redactions":
        archive.erase(ROBIN.id)
    if left == "no schema":  # what a restored archive dump looks like
        pg_conn.execute("DROP SCHEMA rights CASCADE")
    else:
        for table in ("key_checks", "erasures", "opt_outs"):
            pg_conn.execute(sql.SQL("DELETE FROM rights.{}").format(sql.Identifier(table)))
    with pytest.raises(RightsNotReadyError, match="newest rights backup"):
        Archive.initialize_rights(pg_conn, KEYRING)


# ---------- exclusions ----------


def test_opted_out_member_is_never_stored(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    assert not archive.save_message(message(1, author=SAM), "live")
    assert not archive.save_profile(SAM)
    assert not archive.save_edit(2, SAM, T0, PAYLOAD)
    assert count(pg_conn, "SELECT count(*) FROM authors WHERE author_id = %s", SAM.id) == 0
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 0
    archive.opt_in(SAM.id)
    assert archive.save_message(message(3, author=SAM), "live")


def test_exclusion_lists_hold_no_id(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    row = pg_conn.execute("SELECT author_hash FROM rights.opt_outs").fetchone()
    assert row is not None
    assert str(SAM.id).encode() not in bytes(row[0])


def test_bots_and_webhooks_not_captured_by_default(archive: Archive) -> None:
    hook = replace(ALEX, id=910000000000000150, webhook=True)
    assert not archive.save_message(message(1, author=BOT), "live")
    assert not archive.save_message(message(2, author=hook), "live")
    archive.policy = CapturePolicy(capture_bots=True)
    assert archive.save_message(message(3, author=BOT), "live")


def test_erased_member_is_never_captured_again(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1, author=ROBIN), "backfill")
    archive.erase(ROBIN.id)
    assert not archive.save_message(message(2, author=ROBIN), "live")
    assert count(pg_conn, "SELECT count(*) FROM messages") == 0


def test_opt_out_waits_for_a_write_in_flight(archive: Archive, second: Archive) -> None:
    with archive._write():
        assert archive._admit(SAM)  # a write in flight holds the member's lock shared
        t, _ = in_thread(lambda: second.opt_out(SAM.id))
        assert blocked(t), "the opt-out must wait for the write in flight"
    t.join(5)
    assert archive.is_excluded(SAM.id)


def test_write_after_an_opt_out_in_flight_is_refused(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    with second._write():
        second._lock_member(SAM.id, exclusive=True)
        second.conn.execute(
            "INSERT INTO rights.opt_outs (author_hash) VALUES (%s)", (KEYRING.author_hash(SAM.id),)
        )
        t, out = in_thread(lambda: archive.save_message(message(1, author=SAM), "live"))
        assert blocked(t), "the write must wait for the opt-out in flight"
    t.join(5)
    assert out == [False]
    assert count(pg_conn, "SELECT count(*) FROM keystore.author_keys") == 0


def test_erasure_racing_a_write(archive: Archive, second: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1, author=ROBIN), "live")
    with archive._write():
        assert archive._admit(ROBIN)  # ROBIN's next message is being written
        t, _ = in_thread(lambda: second.erase(ROBIN.id))
        assert blocked(t), "the erasure waits for the write in flight"
    t.join(5)
    assert not archive.save_message(message(2, author=ROBIN), "live")
    assert count(pg_conn, "SELECT count(*) FROM messages") == 0
    live = count(pg_conn, "SELECT count(*) FROM keystore.author_keys WHERE destroyed_at IS NULL")
    assert live == 0


def test_other_members_writes_are_not_held_up(archive: Archive, second: Archive) -> None:
    with second._write():
        second._lock_member(SAM.id, exclusive=True)
        assert archive.save_message(message(1, author=ALEX), "live")


# ---------- deletions ----------


def test_removed_message_is_not_restored_by_backfill(archive: Archive) -> None:
    archive.save_message(message(1), "live")
    assert archive.delete_message(1, GENERAL)
    assert not archive.save_message(message(1), "backfill")
    assert archive.read_message(1) is None


def test_deletion_before_the_message_is_stored(archive: Archive, pg_conn: Conn) -> None:
    """A backfill page holds the message, the member deletes it, then the page is written."""
    assert not archive.delete_message(1, GENERAL)  # not stored yet: an early marker
    assert count(pg_conn, "SELECT count(*) FROM early_deletions") == 1
    assert not archive.save_message(message(1), "backfill")
    assert archive.read_message(1) is None
    assert count(pg_conn, "SELECT count(*) FROM early_deletions") == 0
    row = pg_conn.execute("SELECT reason FROM redactions WHERE message_id = 1").fetchone()
    assert row == ("deleted_on_discord",)


def test_save_waits_for_a_delete_in_flight(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    with second._write():
        second._lock_message(1)
        second.conn.execute(
            "INSERT INTO early_deletions (message_id, channel_id, reason)"
            " VALUES (1, %s, 'deleted_on_discord')",
            (GENERAL,),
        )
        t, out = in_thread(lambda: archive.save_message(message(1), "backfill"))
        assert blocked(t)
    t.join(5)
    assert out == [False]
    assert count(pg_conn, "SELECT count(*) FROM messages") == 0


def test_delete_waits_for_a_save_in_flight(archive: Archive, second: Archive) -> None:
    with second._write():
        assert second.save_message(message(1), "backfill")  # stored, not committed yet
        t, out = in_thread(lambda: archive.delete_message(1, GENERAL))
        assert blocked(t), "the deletion must wait for the save in flight"
    t.join(5)
    assert out == [True]
    assert archive.read_message(1) is None


def test_unknown_deletion_reason_refused(archive: Archive) -> None:
    with pytest.raises(StoreError):
        archive.delete_message(1, GENERAL, "because")
    assert archive.save_message(message(1), "live")


def test_database_refuses_a_removed_message(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1), "live")
    archive.delete_message(1, GENERAL)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO messages (message_id, channel_id, author_id, created_at, capture_source)"
            " VALUES (1, %s, %s, now(), 'live')",
            (GENERAL, ALEX.id),
        )


def test_bulk_delete_counts_stored_messages(archive: Archive, pg_conn: Conn) -> None:
    for mid in (1, 2, 3):
        archive.save_message(message(mid), "live")
    assert archive.delete_messages([1, 2, 404], GENERAL) == 2
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 2
    assert count(pg_conn, "SELECT count(*) FROM early_deletions") == 1  # 404 may still arrive


# ---------- edits ----------


def test_only_the_latest_version_is_kept_by_default(archive: Archive) -> None:
    archive.save_message(message(1, content="first"), "live")
    assert archive.save_edit(1, ALEX, T0 + timedelta(hours=1), PAYLOAD)
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "edited"
    assert archive.revisions(1) == 1


def test_edit_history_kept_when_the_policy_says_so(archive: Archive) -> None:
    archive.policy = CapturePolicy(keep_edit_history=True)
    archive.save_message(message(1, content="first"), "live")
    archive.save_edit(1, ALEX, T0 + timedelta(hours=1), PAYLOAD)
    assert archive.revisions(1) == 2


def test_same_or_older_edit_ignored(archive: Archive) -> None:
    archive.save_message(message(1), "live")
    when = T0 + timedelta(hours=1)
    assert archive.save_edit(1, ALEX, when, PAYLOAD)
    assert not archive.save_edit(1, ALEX, when, PAYLOAD)
    assert not archive.save_edit(1, ALEX, when - timedelta(minutes=5), PAYLOAD)


def test_edit_before_the_message_is_stored(archive: Archive, pg_conn: Conn) -> None:
    when = T0 + timedelta(hours=1)
    assert archive.save_edit(1, ALEX, when, PAYLOAD)  # kept sealed for later
    raw = pg_conn.execute("SELECT sealed FROM early_edits WHERE message_id = 1").fetchone()
    assert raw is not None
    assert b"edited" not in bytes(raw[0])
    assert archive.save_message(message(1, content="first"), "backfill")
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == "edited"
    assert count(pg_conn, "SELECT count(*) FROM early_edits") == 0
    row = pg_conn.execute("SELECT edited_at FROM messages WHERE message_id = 1").fetchone()
    assert row is not None
    assert row[0] == when


def test_early_edit_holds_no_member_id(archive: Archive, pg_conn: Conn) -> None:
    payload = {"content": f"hi <@{SAM.id}>", "embeds": [], "mentions": [SAM.id]}
    assert archive.save_edit(1, ALEX, T0 + timedelta(hours=1), payload)
    raw = pg_conn.execute("SELECT sealed FROM early_edits WHERE message_id = 1").fetchone()
    assert raw is not None
    opened = open_sealed(archive._keys[ALEX.id][1], bytes(raw[0]), b"early-edit:1")
    assert str(SAM.id).encode() not in opened
    assert archive.save_message(message(1), "backfill")
    got = archive.read_message(1)
    assert got is not None
    assert got["content"] == f"hi <@~{KEYRING.mention(SAM.id)}>"
    assert got["mentions"] == [KEYRING.mention(SAM.id)]


def test_edit_of_a_foreign_message_refused(archive: Archive) -> None:
    archive.save_message(message(1), "live")
    assert not archive.save_edit(1, SAM, T0 + timedelta(minutes=1), PAYLOAD)


def test_edit_removing_an_attachment_removes_it(archive: Archive, tmp_path: Path) -> None:
    a, b = image(5001), image(5002, "second.png")
    data = {a.id: b"x" * 1024, b.id: b"y" * 1024}
    archive.save_message(message(1, attachments=(a, b)), "live", data)
    assert len(blob_files(tmp_path / "blobs")) == 2
    archive.save_edit(1, ALEX, T0 + timedelta(hours=1), PAYLOAD, attachment_ids={a.id})
    archive.sweep()
    assert archive.read_attachment(5002) is None
    assert archive.read_attachment(5001) == b"x" * 1024
    assert len(blob_files(tmp_path / "blobs")) == 1


def test_mentions_are_stored_as_pseudonyms(archive: Archive) -> None:
    msg = replace(
        message(1, content=f"thanks <@{SAM.id}> and <@!{ROBIN.id}>"), mentions=(SAM.id, ROBIN.id)
    )
    archive.save_message(msg, "live")
    got = archive.read_message(1)
    assert got is not None
    assert str(SAM.id) not in got["content"]
    assert str(ROBIN.id) not in got["content"]
    assert f"<@~{KEYRING.mention(SAM.id)}>" in got["content"]
    assert got["mentions"] == [KEYRING.mention(SAM.id), KEYRING.mention(ROBIN.id)]


# ---------- files ----------


def test_attachment_sealed_on_disk_and_removed_with_message(
    archive: Archive, pg_conn: Conn, tmp_path: Path
) -> None:
    pic = image(5001)
    data = b"P" * 1024
    archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: data})
    (on_disk,) = blob_files(tmp_path / "blobs")
    assert data not in on_disk.read_bytes()
    assert archive.read_attachment(5001) == data
    archive.delete_message(1, GENERAL)
    assert blob_files(tmp_path / "blobs") == []
    assert count(pg_conn, "SELECT count(*) FROM blob_garbage") == 0


def test_too_large_or_cut_off_files_keep_metadata_only(archive: Archive, tmp_path: Path) -> None:
    archive.policy = CapturePolicy(max_attachment_bytes=512)
    big = image(5001)  # declares 1024 bytes
    cut = replace(image(5002), size=2048)
    data = {big.id: b"x" * 1024, cut.id: b"y" * 100}
    archive.save_message(message(1, attachments=(big, cut)), "live", data)
    assert archive.read_attachment(5001) is None
    assert archive.read_attachment(5002) is None
    assert blob_files(tmp_path / "blobs") == []


def test_failed_write_leaves_no_files(
    archive: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The attachment's own insert fails, after its file was written."""
    pic = replace(image(5001), width=2**40)  # too big for the column
    written: list[str] = []
    put = archive.blobs.put

    def recording_put(sealed: bytes) -> tuple[str, bytes]:
        out = put(sealed)
        written.append(out[0])
        return out

    monkeypatch.setattr(archive.blobs, "put", recording_put)
    with pytest.raises(StoreError):
        archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: b"z" * 1024})
    assert len(written) == 1, "the file must have been written before the failure"
    assert blob_files(tmp_path / "blobs") == []
    assert archive.read_message(1) is None


def test_attachment_id_conflict_queues_the_new_file(
    archive: Archive, pg_conn: Conn, tmp_path: Path
) -> None:
    pic = image(5001)
    archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: b"a" * 1024})
    archive.save_message(message(2, attachments=(pic,)), "live", {pic.id: b"a" * 1024})
    assert count(pg_conn, "SELECT count(*) FROM blob_garbage") == 1
    archive.sweep()
    assert len(blob_files(tmp_path / "blobs")) == 1
    assert archive.read_attachment(5001) == b"a" * 1024


def test_queued_deletion_survives_a_failed_unlink(
    archive: Archive, pg_conn: Conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pic = image(5001)
    archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: b"q" * 1024})

    def fail(rel: str) -> bool:
        raise OSError("volume busy")

    monkeypatch.setattr(archive.blobs, "delete", fail)
    archive.delete_message(1, GENERAL)
    assert count(pg_conn, "SELECT count(*) FROM blob_garbage") == 1
    monkeypatch.undo()
    assert archive.sweep() == 1
    assert count(pg_conn, "SELECT count(*) FROM blob_garbage") == 0
    assert blob_files(tmp_path / "blobs") == []


def test_orphans_from_a_crash_are_swept_after_the_grace(archive: Archive, tmp_path: Path) -> None:
    pic = image(5001)
    archive.save_message(message(1, attachments=(pic,)), "live", {pic.id: b"k" * 1024})
    orphan, _ = archive.blobs.put(b"left by a crash before commit")
    path = tmp_path / "blobs" / orphan
    assert archive.sweep_orphans(timedelta(hours=1)) == 0  # too new
    old = time.time() - 7200
    os.utime(path, (old, old))
    assert archive.sweep_orphans(timedelta(hours=1)) == 1
    assert archive.read_attachment(5001) == b"k" * 1024  # referenced files stay


# ---------- profiles and channels ----------


def test_profile_sealed_and_opens_in_any_session_zone(archive: Archive, pg_conn: Conn) -> None:
    assert archive.save_profile(ALEX, T0)
    row = pg_conn.execute("SELECT sealed FROM author_profiles").fetchone()
    assert row is not None
    assert b"Alex Example" not in bytes(row[0])
    pg_conn.execute("SET TIME ZONE 'America/New_York'")
    assert archive.read_profile(ALEX.id) == ALEX.profile()


def test_ensure_channel_keeps_an_admins_choice(archive: Archive, pg_conn: Conn) -> None:
    pg_conn.execute("UPDATE channels SET archived = false WHERE channel_id = %s", (GENERAL,))
    archive.ensure_channel(GENERAL, GUILD, "general-renamed")
    row = pg_conn.execute(
        "SELECT name, archived FROM channels WHERE channel_id = %s", (GENERAL,)
    ).fetchone()
    assert row == ("general-renamed", False)


def test_archive_needs_an_idle_connection(pg_conn: Conn, tmp_path: Path) -> None:
    pg_conn.execute("SELECT 1")  # opens a transaction
    with pytest.raises(RuntimeError, match="no transaction open"):
        make_archive(pg_conn, tmp_path)
