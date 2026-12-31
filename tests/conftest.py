"""Shared fixtures. PostgreSQL tests need ICEARCHIVE_TEST_DSN (a scratch database they may wipe)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from icearchive.store.archive import Archive
from tests.breaking_proxy import BreakingProxy
from tests.pg import KEYRING, TEST_DSN, Conn, empty_database, new_archive


def write_secret(path: Path, value: str) -> Path:
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture(autouse=True)
def answers_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without waiting for Discord's answers to catch up. Tests of that set it themselves."""
    monkeypatch.setattr(Archive, "answers_lag", timedelta(0))


@pytest.fixture
def settings_file(tmp_path: Path) -> Path:
    """A complete settings file with placeholder secrets in private temporary files."""
    token = write_secret(tmp_path / "discord_token", "placeholder-not-a-token")
    password = write_secret(tmp_path / "db_password", "placeholder-password")
    kek = write_secret(tmp_path / "kek", "00" * 32)
    pepper = write_secret(tmp_path / "pepper", "11" * 32)
    path = tmp_path / "icearchive.toml"
    path.write_text(
        f"""
[discord]
guild_id = 100000000000000001
channels = [100000000000000002, 100000000000000003]
token_file = "{token}"

[database]
host = "db"
name = "icearchive"
user = "icearchive"
password_file = "{password}"

[crypto]
kek_id = "kek-2026"
kek_file = "{kek}"
pepper_file = "{pepper}"

[storage]
blob_dir = "{tmp_path / "blobs"}"

[backups]
archive_days = 35
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def pg_conn() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """A connection to an empty scratch database (schemas dropped and recreated per test)."""
    if not TEST_DSN:
        pytest.skip("set ICEARCHIVE_TEST_DSN to run PostgreSQL tests")
    empty_database()
    with psycopg.connect(TEST_DSN) as conn:
        yield conn


@pytest.fixture
def archive(pg_conn: Conn, tmp_path: Path) -> Archive:
    return new_archive(pg_conn, tmp_path / "blobs")


@pytest.fixture
def second(archive: Archive) -> Iterator[Archive]:
    """A second writer on its own connection, like a second capture task."""
    other = psycopg.connect(TEST_DSN)
    try:
        yield Archive(other, KEYRING, archive.blobs)
    finally:
        other.close()


@pytest.fixture
def proxy(archive: Archive) -> Iterator[BreakingProxy]:
    p = BreakingProxy(TEST_DSN)
    yield p
    p.close()
