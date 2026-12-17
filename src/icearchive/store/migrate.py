"""Apply the raw store's SQL migrations in order, each once, all pending ones in one transaction.

Migrations are files named ``NNNN_name.sql`` in ``icearchive.store.migrations``. Each applied
migration is recorded with a SHA-256 checksum; a recorded migration whose file has since changed
is an error, because the store's history must match the code that reads it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import psycopg

_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS icearchive_migrations (
    version     integer     PRIMARY KEY,
    name        text        NOT NULL,
    checksum    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
)
"""

# Serializes concurrent runners (two containers starting at once). Any constant works.
_LOCK_KEY = 0x1CEA_2C41


class MigrationError(Exception):
    """The migrations on disk and the ones recorded in the database disagree."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def discover(package: str = "icearchive.store.migrations") -> list[Migration]:
    """Return the packaged migrations in version order; refuse gaps, duplicates and bad names."""
    found: list[Migration] = []
    for entry in resources.files(package).iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = _NAME.match(entry.name)
        if match is None:
            raise MigrationError(f"bad migration file name: {entry.name}")
        found.append(
            Migration(int(match.group(1)), match.group(2), entry.read_text(encoding="utf-8"))
        )
    found.sort(key=lambda m: m.version)
    for expected, migration in enumerate(found, start=1):
        if migration.version != expected:
            raise MigrationError(
                f"migration versions must run 1, 2, 3…; found {migration.version} "
                f"where {expected} was expected"
            )
    return found


def applied(conn: psycopg.Connection[tuple[object, ...]]) -> dict[int, str]:
    """Return {version: checksum} for the migrations recorded in the database."""
    with conn.cursor() as cur:
        cur.execute(LEDGER_DDL)
        cur.execute("SELECT version, checksum FROM icearchive_migrations ORDER BY version")
        return {int(str(v)): str(c) for v, c in cur.fetchall()}


def pending(migrations: list[Migration], done: dict[int, str]) -> list[Migration]:
    """Check recorded migrations against the files; return the ones still to apply."""
    known = {m.version: m for m in migrations}
    for version, checksum in done.items():
        migration = known.get(version)
        if migration is None:
            raise MigrationError(f"database has migration {version}, which this code doesn't know")
        if migration.checksum != checksum:
            raise MigrationError(
                f"migration {version} ({migration.name}) changed after it was applied"
            )
    return [m for m in migrations if m.version not in done]


def migrate(conn: psycopg.Connection[tuple[object, ...]]) -> list[Migration]:
    """Apply every pending migration; return what was applied. Safe to run concurrently."""
    migrations = discover()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        todo = pending(migrations, applied(conn))
        for migration in todo:
            cur.execute(migration.sql.encode("utf-8"))
            cur.execute(
                "INSERT INTO icearchive_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum),
            )
    return todo


def status(conn: psycopg.Connection[tuple[object, ...]]) -> tuple[list[int], list[Migration]]:
    """Return (applied versions, pending migrations) without changing anything."""
    done = applied(conn)
    conn.rollback()
    return sorted(done), pending(discover(), done)
