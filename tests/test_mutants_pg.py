"""Temporary: the tests for reading gaps after all must catch a careless run."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from icearchive.capture.backfill import Backfill
from icearchive.model import Channel
from icearchive.store.archive import Archive
from tests import test_backfill_pg as t
from tests.test_backfill_pg import Runner

pytestmark = pytest.mark.pg


@pytest.fixture
def begin(archive: Archive) -> Runner:
    return Runner(archive.blobs)


def test_a_gap_taken_for_read_though_a_thread_was_not(
    archive: Archive, begin: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def careless(self: Backfill, chosen: Sequence[Channel]) -> None:
        for gap in await self._store(Archive.gaps):
            if gap.asked:
                for channel in chosen:
                    await self._read_gap(channel.id, gap)
                await self._store(Archive.gap_was_read, gap)

    monkeypatch.setattr(Backfill, "_asked_for", careless)
    with pytest.raises(AssertionError):
        t.test_a_gap_stays_until_it_was_really_read(archive, begin)


def test_a_gap_taken_for_read_without_reading(
    archive: Archive, begin: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(self: Backfill, *args: Any) -> bool:
        return True

    monkeypatch.setattr(Backfill, "_read_gap", nothing)
    with pytest.raises(AssertionError):
        t.test_what_was_passed_over_can_be_asked_for(archive, begin)
