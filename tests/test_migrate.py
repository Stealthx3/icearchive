from __future__ import annotations

import pytest

from icearchive.store.migrate import Migration, MigrationError, discover, pending


def test_discover_packaged() -> None:
    found = discover()
    assert [m.version for m in found] == list(range(1, len(found) + 1))
    assert found[0].name == "raw_store"
    assert "CREATE TABLE redactions" in found[0].sql


def test_pending_skips_applied() -> None:
    ms = [Migration(1, "a", "select 1"), Migration(2, "b", "select 2")]
    assert pending(ms, {1: ms[0].checksum}) == [ms[1]]
    assert pending(ms, {}) == ms


def test_changed_migration_refused() -> None:
    ms = [Migration(1, "a", "select 1")]
    with pytest.raises(MigrationError, match="changed"):
        pending(ms, {1: "0" * 64})


def test_unknown_applied_refused() -> None:
    ms = [Migration(1, "a", "select 1")]
    with pytest.raises(MigrationError, match="doesn't know"):
        pending(ms, {1: ms[0].checksum, 2: "x"})


def test_redactions_are_content_free() -> None:
    """The redaction record must never carry an author or content (members' rights, 27 Nov)."""
    sql = discover()[0].sql
    start = sql.index("CREATE TABLE redactions")
    table = sql[start : sql.index(");", start)]
    for forbidden in ("author", "sealed", "content", "key_id"):
        assert forbidden not in table
