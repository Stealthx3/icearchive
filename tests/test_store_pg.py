"""Raw store against a real PostgreSQL. Run with ICEARCHIVE_TEST_DSN set (see docs/LAB.md)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from icearchive.crypto import author_hash, new_key, open_sealed, seal, unwrap_key, wrap_key
from icearchive.store.migrate import discover, migrate, status

pytestmark = pytest.mark.pg
Conn = psycopg.Connection[tuple[Any, ...]]

GUILD, CHANNEL, ALICE, BOB = (
    900000000000000001,
    900000000000000002,
    900000000000000010,
    900000000000000011,
)
KEK = new_key()
PEPPER = b"pepper-for-tests-only-0123456789"


def _ready(conn: Conn) -> None:
    migrate(conn)
    conn.execute("INSERT INTO guilds (guild_id, name) VALUES (%s, 'Example Server')", (GUILD,))
    conn.execute(
        "INSERT INTO channels (channel_id, guild_id, kind, name, archived) "
        "VALUES (%s, %s, 'text', 'general', true)",
        (CHANNEL, GUILD),
    )
    conn.commit()


def _author(conn: Conn, author_id: int) -> tuple[str, bytes]:
    key_id = str(uuid.uuid4())
    data_key = new_key()
    conn.execute("INSERT INTO authors (author_id) VALUES (%s)", (author_id,))
    conn.execute(
        "INSERT INTO keystore.author_keys (key_id, author_id, kek_id, wrapped_key) "
        "VALUES (%s, %s, 'kek-test', %s)",
        (key_id, author_id, wrap_key(KEK, data_key, key_id)),
    )
    return key_id, data_key


def _message(
    conn: Conn,
    mid: int,
    author: int,
    key: tuple[str, bytes],
    text: str,
    when: datetime | None = None,
    blob: str | None = None,
) -> None:
    key_id, data_key = key
    conn.execute(
        "INSERT INTO messages (message_id, channel_id, author_id, created_at, capture_source) "
        "VALUES (%s, %s, %s, %s, 'backfill')",
        (mid, CHANNEL, author, when or datetime(2025, 6, 1, tzinfo=UTC)),
    )
    conn.execute(
        "INSERT INTO message_revisions (message_id, revision, key_id, sealed) "
        "VALUES (%s, 0, %s, %s)",
        (mid, key_id, seal(data_key, text.encode(), f"message:{mid}:0".encode())),
    )
    if blob:
        conn.execute(
            "INSERT INTO attachments (attachment_id, message_id, key_id, sealed_meta, blob_path) "
            "VALUES (%s, %s, %s, %s, %s)",
            (mid + 1000, mid, key_id, seal(data_key, b'{"name":"a.png"}', b"att"), blob),
        )


def _count(conn: Conn, sql: str, *params: object) -> int:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


def test_migrate_from_zero_then_idempotent(pg_conn: Conn) -> None:
    first = migrate(pg_conn)
    every = [m.version for m in discover()]
    assert [m.version for m in first] == every
    assert migrate(pg_conn) == []
    applied, todo = status(pg_conn)
    assert applied == every
    assert todo == []


def test_wrapped_keys_live_only_in_the_keystore(pg_conn: Conn) -> None:
    """Archive backups leave out the keystore schema, so no other schema may hold key material."""
    migrate(pg_conn)
    rows = pg_conn.execute(
        "SELECT table_schema, table_name FROM information_schema.columns "
        "WHERE column_name = 'wrapped_key'"
    ).fetchall()
    assert rows == [("keystore", "author_keys")]
    assert (
        _count(
            pg_conn,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'keystore'",
        )
        == 1
    )


def test_content_round_trip_through_wrapped_key(pg_conn: Conn) -> None:
    _ready(pg_conn)
    key = _author(pg_conn, ALICE)
    _message(pg_conn, 1, ALICE, key, "hello from the archive")
    row = pg_conn.execute(
        "SELECT k.key_id::text, k.wrapped_key, r.sealed FROM message_revisions r "
        "JOIN keystore.author_keys k USING (key_id) WHERE r.message_id = 1"
    ).fetchone()
    assert row is not None
    data_key = unwrap_key(KEK, row[1], row[0])
    assert open_sealed(data_key, row[2], b"message:1:0") == b"hello from the archive"


def test_redact_message_leaves_content_free_record(pg_conn: Conn) -> None:
    _ready(pg_conn)
    key = _author(pg_conn, ALICE)
    _message(pg_conn, 1, ALICE, key, "remove me", blob="ab/cd.bin")
    blobs = [r[0] for r in pg_conn.execute("SELECT * FROM redact_message(1, 'member_request')")]
    assert blobs == ["ab/cd.bin"]
    assert _count(pg_conn, "SELECT count(*) FROM messages") == 0
    assert _count(pg_conn, "SELECT count(*) FROM message_revisions") == 0
    assert _count(pg_conn, "SELECT count(*) FROM attachments") == 0
    row = pg_conn.execute(
        "SELECT channel_id, reason FROM redactions WHERE message_id = 1"
    ).fetchone()
    assert row == (CHANNEL, "member_request")
    # Redacting again is harmless.
    assert list(pg_conn.execute("SELECT * FROM redact_message(1, 'member_request')")) == []


def test_erase_author_destroys_key_and_keeps_others(pg_conn: Conn) -> None:
    _ready(pg_conn)
    alice, bob = _author(pg_conn, ALICE), _author(pg_conn, BOB)
    _message(pg_conn, 1, ALICE, alice, "a1", blob="a/1.bin")
    _message(pg_conn, 2, ALICE, alice, "a2")
    _message(pg_conn, 3, BOB, bob, "b1")
    pg_conn.execute(
        "INSERT INTO author_profiles (author_id, key_id, sealed) VALUES (%s, %s, %s)",
        (ALICE, alice[0], seal(alice[1], b'{"name":"Alex Example"}', b"profile")),
    )
    blobs = [
        r[0]
        for r in pg_conn.execute(
            "SELECT * FROM erase_author(%s, %s)", (ALICE, author_hash(PEPPER, ALICE))
        )
    ]
    assert blobs == ["a/1.bin"]
    assert _count(pg_conn, "SELECT count(*) FROM messages WHERE author_id = %s", ALICE) == 0
    assert _count(pg_conn, "SELECT count(*) FROM messages WHERE author_id = %s", BOB) == 1
    assert _count(pg_conn, "SELECT count(*) FROM redactions WHERE reason = 'member_erasure'") == 2
    assert _count(pg_conn, "SELECT count(*) FROM author_profiles") == 0
    assert _count(pg_conn, "SELECT count(*) FROM authors WHERE author_id = %s", ALICE) == 0
    tomb = pg_conn.execute(
        "SELECT author_id, wrapped_key, destroyed_at FROM keystore.author_keys WHERE key_id = %s",
        (alice[0],),
    ).fetchone()
    assert tomb is not None
    assert tomb[0] is None
    assert tomb[1] is None
    assert tomb[2] is not None
    assert (
        _count(
            pg_conn,
            "SELECT count(*) FROM rights.erasures WHERE author_hash = %s",
            author_hash(PEPPER, ALICE),
        )
        == 1
    )


def test_one_live_key_per_author(pg_conn: Conn) -> None:
    _ready(pg_conn)
    _author(pg_conn, ALICE)
    with pytest.raises(psycopg.errors.UniqueViolation):
        pg_conn.execute(
            "INSERT INTO keystore.author_keys (author_id, kek_id, wrapped_key) "
            "VALUES (%s, 'k', %s)",
            (ALICE, b"x"),
        )


def test_destroyed_key_must_have_no_material(pg_conn: Conn) -> None:
    _ready(pg_conn)
    _author(pg_conn, ALICE)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute("UPDATE keystore.author_keys SET destroyed_at = now()")


def test_retention_redacts_only_old_messages(pg_conn: Conn) -> None:
    _ready(pg_conn)
    key = _author(pg_conn, ALICE)
    now = datetime(2027, 1, 31, tzinfo=UTC)
    _message(pg_conn, 1, ALICE, key, "old", when=now - timedelta(days=40))
    _message(pg_conn, 2, ALICE, key, "new", when=now - timedelta(days=5))
    pg_conn.execute("UPDATE channels SET retention_days = 30 WHERE channel_id = %s", (CHANNEL,))
    list(pg_conn.execute("SELECT * FROM apply_retention(%s)", (now,)))
    assert [r[0] for r in pg_conn.execute("SELECT message_id FROM messages")] == [2]
    assert pg_conn.execute("SELECT reason FROM redactions").fetchall() == [("retention",)]
    assert pg_conn.execute("SELECT redacted FROM retention_runs").fetchall() == [(1,)]


def test_bad_values_refused(pg_conn: Conn) -> None:
    _ready(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO redactions (message_id, channel_id, created_at, reason) "
            "VALUES (5, %s, now(), 'because')",
            (CHANNEL,),
        )
