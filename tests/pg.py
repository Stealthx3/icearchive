"""What the PostgreSQL tests share."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg

from icearchive.crypto import new_key
from icearchive.model import Channel
from icearchive.policy import CapturePolicy
from icearchive.store.archive import Archive, Keyring
from icearchive.store.blobs import BlobStore
from icearchive.store.migrate import migrate
from tests.synthetic import GENERAL, GUILD

TEST_DSN = os.environ.get("ICEARCHIVE_TEST_DSN", "")
Conn = psycopg.Connection[tuple[Any, ...]]
KEYRING = Keyring("kek-test", new_key(), b"pepper-for-tests-only-0123456789")
PAYLOAD = {"content": "edited", "embeds": [], "mentions": []}


def make_archive(conn: Conn, root: Path, policy: CapturePolicy | None = None) -> Archive:
    return Archive(conn, KEYRING, BlobStore(root), policy)


def empty_database() -> None:
    with psycopg.connect(TEST_DSN, autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS keystore CASCADE")
        admin.execute("DROP SCHEMA IF EXISTS rights CASCADE")
        admin.execute("DROP SCHEMA public CASCADE")
        admin.execute("CREATE SCHEMA public")


def new_archive(conn: Conn, root: Path) -> Archive:
    """In an empty database: an archive with one channel on its list."""
    migrate(conn)
    Archive.initialize_rights(conn, KEYRING)
    a = make_archive(conn, root)
    a.ensure_guild(GUILD, "Example Server")
    a.save_channel(Channel(GENERAL, GUILD, "general"), archived=True)
    return a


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
