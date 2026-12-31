"""Temporary: the backfill's tests must fail when a safeguard is taken away."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from icearchive.capture.backfill import Backfill
from icearchive.model import Message
from icearchive.store.archive import Archive
from tests import test_backfill_pg as t
from tests.pg import Conn
from tests.test_backfill_pg import Runner, held, start  # noqa: F401 (fixtures)

pytestmark = pytest.mark.pg


def test_cursor_before_the_page(
    archive: Archive, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = Backfill._page

    async def too_early(self: Backfill, messages: Sequence[Message]) -> None:
        ids = [m.id for m in messages]
        await self._store(Archive.advance_cursor, messages[0].channel_id, min(ids), max(ids))
        await page(self, messages)

    monkeypatch.setattr(Backfill, "_page", too_early)
    with pytest.raises(AssertionError):
        t.test_a_stop_at_every_request_and_every_write(archive, pg_conn)


async def _nothing(*args: Any) -> None:
    return None


def test_no_file_catch_up(archive: Archive, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Backfill, "_missing_files", _nothing)
    with pytest.raises(AssertionError):
        t.test_a_stop_at_every_request_and_every_write(archive, pg_conn)


@pytest.mark.parametrize("at", [0, 4])
def test_every_empty_page_believed(
    archive: Archive,
    start: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    at: int,
) -> None:
    monkeypatch.setattr(Backfill, "_really_empty", _nothing)
    with pytest.raises(AssertionError):
        t.test_empty_pages_without_the_permission_finish_nothing(archive, start, at)


def test_stored_channels_not_asked_about(
    archive: Archive,
    start: Runner,  # noqa: F811
    held: Conn,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Backfill, "_look_for_deleted", _nothing)
    with pytest.raises(AssertionError):
        t.test_a_restart_before_the_deletion_was_marked(archive, start, held)


def test_deletion_given_up(
    archive: Archive,
    start: Runner,  # noqa: F811
    held: Conn,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Backfill, "_store_until_done", Backfill._store)
    with pytest.raises(Exception, match=r"55P03|assert"):
        t.test_a_deletion_is_marked_however_long_it_takes(archive, start, held)
