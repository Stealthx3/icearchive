"""Temporary: the lock and clean-up tests must fail when their fix is taken away."""

from __future__ import annotations

from pathlib import Path

import pytest

from icearchive.store.archive import Archive
from tests import test_archive_pg as t
from tests.test_archive_pg import archive, second  # noqa: F401

pytestmark = pytest.mark.pg


def test_delete_without_its_lock_is_caught(
    archive: Archive,  # noqa: F811
    second: Archive,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive, "_lock_message", lambda message_id: None)
    with pytest.raises(AssertionError, match="must wait for the save"):
        t.test_delete_waits_for_a_save_in_flight(archive, second)


def test_failed_write_without_clean_up_is_caught(
    archive: Archive,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive.blobs, "delete", lambda rel: False)
    with pytest.raises(AssertionError):
        t.test_failed_write_leaves_no_files(archive, tmp_path, monkeypatch)
    assert len(t.blob_files(tmp_path / "blobs")) == 1
