"""A database at 0002, with rows in it, upgraded to the newest migration."""

from __future__ import annotations

from pathlib import Path

import pytest

from icearchive import crypto
from icearchive.store.archive import Archive, Cursor
from icearchive.store.migrate import LEDGER_DDL, discover, migrate
from tests.pg import KEYRING, Conn, count, make_archive
from tests.synthetic import ALEX, GENERAL, GUILD, T0

pytestmark = pytest.mark.pg
THREAD_ID = GENERAL + 500
KEPT = b'{"content":"kept"}'


def test_upgrade_from_0002_with_data(pg_conn: Conn, tmp_path: Path) -> None:
    pg_conn.execute(LEDGER_DDL)
    for m in discover()[:2]:
        pg_conn.execute(m.sql.encode())
        pg_conn.execute(
            "INSERT INTO icearchive_migrations (version, name, checksum) VALUES (%s, %s, %s)",
            (m.version, m.name, m.checksum),
        )
    data_key, key_id = crypto.new_key(), "00000000-0000-4000-8000-000000000001"
    pg_conn.execute("INSERT INTO guilds (guild_id, name) VALUES (%s, 'Example')", (GUILD,))
    pg_conn.execute(
        "INSERT INTO channels (channel_id, guild_id, parent_id, kind, name, archived) VALUES"
        " (%s, %s, NULL, 'text', 'general', true), (%s, %s, %s, 'thread', 'old title', false)",
        (GENERAL, GUILD, THREAD_ID, GUILD, GENERAL),
    )
    pg_conn.execute("INSERT INTO authors (author_id) VALUES (%s)", (ALEX.id,))
    pg_conn.execute(
        "INSERT INTO keystore.author_keys (key_id, author_id, kek_id, wrapped_key)"
        " VALUES (%s, %s, %s, %s)",
        (key_id, ALEX.id, KEYRING.kek_id, crypto.wrap_key(KEYRING.kek, data_key, key_id)),
    )
    for mid, channel in ((1, GENERAL), (2, THREAD_ID)):
        pg_conn.execute(
            "INSERT INTO messages (message_id, channel_id, author_id, created_at, capture_source)"
            " VALUES (%s, %s, %s, %s, 'live')",
            (mid, channel, ALEX.id, T0),
        )
        pg_conn.execute(
            "INSERT INTO message_revisions (message_id, revision, key_id, sealed)"
            " VALUES (%s, 0, %s, %s)",
            (
                mid,
                key_id,
                crypto.seal(data_key, b'{"content":"kept"}', f"message:{mid}:0".encode()),
            ),
        )
    for aid, path in ((51, "ab/cd/abcd" + "0" * 60 + ".bin"), (52, None)):
        pg_conn.execute(
            "INSERT INTO attachments (attachment_id, message_id, key_id, sealed_meta, blob_path)"
            " VALUES (%s, 1, %s, %s, %s)",
            (aid, key_id, crypto.seal(data_key, b"{}", f"attachment:{aid}:meta".encode()), path),
        )
    pg_conn.execute(
        "INSERT INTO capture_cursors (channel_id, oldest_message_id) VALUES (%s, 1)", (GENERAL,)
    )
    pg_conn.commit()

    assert [m.version for m in migrate(pg_conn)] == [m.version for m in discover()[2:]]

    assert "old title" not in str(pg_conn.execute("SELECT * FROM channels").fetchall())
    assert pg_conn.execute(
        "SELECT name, archived FROM channels WHERE channel_id = %s", (GENERAL,)
    ).fetchone() == ("general", True)
    # The store starts only with its check values; this database never had any, so make them here.
    pg_conn.execute(
        "INSERT INTO rights.key_checks (name, value) VALUES ('pepper', %s), (%s, %s)",
        (
            KEYRING.pepper_check(),
            f"kek:{KEYRING.kek_id}",
            crypto.seal(KEYRING.kek, b"ok", f"kek-check:{KEYRING.kek_id}".encode()),
        ),
    )
    pg_conn.commit()
    archive: Archive = make_archive(pg_conn, tmp_path / "blobs")
    for mid in (1, 2):
        got = archive.read_message(mid)
        assert got is not None
        assert got["content"] == "kept"
    assert archive.cursor(GENERAL) == Cursor(1, None, False)
    assert archive.files_missing(GENERAL) == [(1, 52)]
    assert archive.file_counts() == {"waiting": 1}
    archive.erase(ALEX.id)
    assert archive.read_message(1) is None
    assert archive.redact_channel(GENERAL) == 0
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE deleted_at IS NOT NULL") == 2
