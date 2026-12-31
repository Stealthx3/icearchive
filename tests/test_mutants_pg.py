"""Temporary: the tests must fail when a safeguard is taken away."""

from __future__ import annotations

from typing import Any

import pytest

from icearchive.capture.backfill import Backfill
from icearchive.store.archive import Archive, StoreError
from tests import test_backfill_pg as t
from tests.pg import Conn
from tests.test_backfill_pg import Runner, start  # noqa: F401 (fixture)

pytestmark = pytest.mark.pg


def _no(*args: Any) -> bool:
    return False


async def _nothing(*args: Any) -> None:
    return None


@pytest.fixture
def patch(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    return monkeypatch


def test_relisting_ignored(archive: Archive, start: Runner, patch: pytest.MonkeyPatch) -> None:  # noqa: F811
    patch.setattr(Archive, "relist", _no)
    with pytest.raises(AssertionError):
        t.test_a_channel_back_on_the_list_starts_from_that_moment(archive, start)


def test_opt_out_periods_ignored(
    archive: Archive,
    start: Runner,
    patch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    patch.setattr(Archive, "_written_while_out", _no)
    with pytest.raises(AssertionError):
        t.test_words_from_an_opt_out_are_never_read(archive, start)


def test_no_claim(archive: Archive, start: Runner, patch: pytest.MonkeyPatch) -> None:  # noqa: F811
    patch.setattr(Backfill, "_claim", _nothing)
    with pytest.raises(AssertionError):
        t.test_only_one_run_reads_at_a_time(archive, start)


def test_client_errors_not_told_apart(
    archive: Archive,
    start: Runner,
    patch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    patch.setattr(StoreError, "of", classmethod(lambda cls, exc: cls("x", exc.sqlstate, True)))
    with pytest.raises(AssertionError):
        t.test_a_message_the_database_refuses_is_passed_and_counted(archive, start)


def test_failed_files_not_noted(
    archive: Archive,
    start: Runner,
    pg_conn: Conn,
    patch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    patch.setattr(Archive, "file_failed", _no)
    with pytest.raises(AssertionError):
        t.test_one_bad_file_holds_nothing_up(archive, start, pg_conn)


def test_deletion_state_not_settled(
    archive: Archive,
    start: Runner,
    patch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    patch.setattr(Backfill, "_settle_outcomes", _nothing)
    with pytest.raises(AssertionError):
        t.test_a_deletion_that_only_began_says_so(archive, start, patch)
