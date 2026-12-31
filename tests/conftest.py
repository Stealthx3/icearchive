"""Shared fixtures. PostgreSQL tests need ICEARCHIVE_TEST_DSN (a scratch database they may wipe)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

TEST_DSN = os.environ.get("ICEARCHIVE_TEST_DSN", "")


def write_secret(path: Path, value: str) -> Path:
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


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
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def pg_conn() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """A connection to an empty scratch database (schemas dropped and recreated per test)."""
    if not TEST_DSN:
        pytest.skip("set ICEARCHIVE_TEST_DSN to run PostgreSQL tests")

    with psycopg.connect(TEST_DSN, autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS keystore CASCADE")
        admin.execute("DROP SCHEMA IF EXISTS rights CASCADE")
        admin.execute("DROP SCHEMA public CASCADE")
        admin.execute("CREATE SCHEMA public")
    with psycopg.connect(TEST_DSN) as conn:
        yield conn
