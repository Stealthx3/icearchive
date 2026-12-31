"""Temporary: each test must fail when its fix is taken away."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from icearchive.store.archive import Archive, StoreError
from tests import test_engine_store_pg as t
from tests.breaking_proxy import BreakingProxy
from tests.pg import Conn
from tests.test_engine_store_pg import proxy  # noqa: F401 (fixture)

pytestmark = pytest.mark.pg


def test_deleting_files_after_an_unknown_commit_is_caught(
    archive: Archive,
    proxy: BreakingProxy,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def always_delete(self: Archive) -> Iterator[list[str]]:
        written: list[str] = []
        try:
            with self._write():
                yield written
        except BaseException:
            for path in written:
                self.blobs.delete(path)
            raise

    monkeypatch.setattr(Archive, "_write_files", always_delete)
    with pytest.raises(FileNotFoundError):
        t.test_connection_lost_after_the_server_committed(archive, proxy)


def test_redaction_without_the_lock_is_caught(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    pg_conn.execute(
        "CREATE OR REPLACE FUNCTION lock_message(p_message_id bigint) RETURNS void"
        " LANGUAGE plpgsql AS 'BEGIN END'"
    )
    with pytest.raises(AssertionError, match="must wait for the save"):
        t.test_redact_message_waits_for_a_save_in_flight(archive, second, pg_conn)


def test_channel_deletion_without_waiting_is_caught(
    archive: Archive, second: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_wait(self: Archive, channel_id: int) -> None:
        self.conn.execute(
            "UPDATE channels SET deleted_at = now() WHERE channel_id = %s", (channel_id,)
        )

    monkeypatch.setattr(Archive, "_mark_channel_deleted", no_wait)
    with pytest.raises(AssertionError, match="must not be missed"):
        t.test_channel_deletion_waits_for_a_save_in_flight(archive, second)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_old_erasure_order_deadlocks(archive: Archive, second: Archive, pg_conn: Conn) -> None:
    old = Path("src/icearchive/store/migrations/0002_capture_rights.sql").read_text()
    pg_conn.execute(old[old.index("CREATE OR REPLACE FUNCTION erase_author") :].encode())
    with pytest.raises((AssertionError, StoreError)):
        t.test_erasure_and_deletion_of_the_same_message_do_not_deadlock(archive, second, pg_conn)
