"""Which channels are owed a comparison with Discord (migration 0009)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import psycopg
import pytest

from icearchive.model import Channel
from icearchive.store.archive import Archive, CommitUnknownError
from icearchive.store.checks import Checks, CheckState
from tests.breaking_proxy import BreakingProxy
from tests.pg import KEYRING, Conn
from tests.synthetic import ALEX, GENERAL, GUILD, MEDIA, SAM, T0, message
from tests.test_withheld_pg import LATER, NEW, OLD, edited, marked, minutes, shown

pytestmark = pytest.mark.pg


@pytest.fixture
def checks(archive: Archive) -> Checks:
    archive.save_channel(Channel(MEDIA, GUILD, "media"))
    archive.save_message(message(1), "live")
    archive.save_message(message(2, channel=MEDIA), "live")
    return Checks(archive)


def test_a_gap_is_owed_until_a_later_check_is_done(checks: Checks) -> None:
    assert checks.owe() == 2
    owed = checks.state(GENERAL).owed_since
    assert owed is not None
    assert checks.owe() == 2
    assert checks.state(GENERAL).owed_since == owed  # still since the first gap
    assert checks.begin(GENERAL).running
    checks.advance(GENERAL, 1)
    assert checks.state(GENERAL).owed_since == owed
    done = checks.finish(GENERAL)
    assert (done.owed_since, done.running, done.before_id) == (None, False, None)
    assert done.covered_until is not None
    assert done.covered_until > owed
    assert checks.state(MEDIA).owed_since is not None  # each channel for itself


def test_a_gap_during_a_check_neither_restarts_nor_covers_it(checks: Checks) -> None:
    checks.owe([GENERAL])
    checks.begin(GENERAL)
    checks.advance(GENERAL, 50)
    first = checks.state(GENERAL).owed_since
    checks.owe([GENERAL])
    during = checks.state(GENERAL)
    assert (during.running, during.before_id, during.owed_since) == (True, 50, first)
    after = checks.finish(GENERAL)
    assert after.owed_since is not None  # one more check
    assert first is not None
    assert after.owed_since > first  # since the second gap
    assert after.covered_until is not None
    assert after.covered_until < after.owed_since
    checks.begin(GENERAL)
    assert checks.finish(GENERAL).owed_since is None


def test_a_gap_during_a_routine_check_is_owed(checks: Checks) -> None:
    checks.begin(GENERAL)
    assert checks.state(GENERAL).owed_since is None
    checks.owe([GENERAL])
    assert checks.finish(GENERAL).owed_since is not None


def test_a_running_check_goes_on_after_a_restart(checks: Checks, second: Archive) -> None:
    checks.begin(GENERAL)
    checks.advance(GENERAL, 500)
    checks.advance(GENERAL, 900)  # never up again
    assert Checks(second).begin(GENERAL).before_id == 500


def test_order_of_what_is_due(checks: Checks, archive: Archive, pg_conn: Conn) -> None:
    archive.save_channel(Channel(MEDIA + 1, GUILD, "empty"))
    assert [c.channel_id for c in checks.due()] == [GENERAL, MEDIA]  # never checked; not the empty
    for channel in (GENERAL, MEDIA):
        checks.begin(channel)
        checks.finish(channel)
    assert checks.due() == []
    pg_conn.execute(
        "UPDATE capture_checks SET covered_until = now() - interval '8 days' WHERE channel_id = %s",
        (GENERAL,),
    )
    assert [c.channel_id for c in checks.due()] == [GENERAL]
    assert checks.due(timedelta(days=30)) == []
    checks.owe([MEDIA])
    assert [c.channel_id for c in checks.due()] == [MEDIA, GENERAL]  # owed before routine


def test_unlisted_channels_are_checked_and_deleted_ones_not(
    checks: Checks, archive: Archive
) -> None:
    archive.unlist(GENERAL)
    archive.redact_channel(MEDIA)
    assert checks.owe() == 1
    assert [c.channel_id for c in checks.due()] == [GENERAL]


def test_unreadable_keeps_what_is_owed(checks: Checks) -> None:
    checks.owe([GENERAL])
    checks.unreadable(GENERAL)
    since = checks.state(GENERAL).unreadable_since
    assert since is not None
    checks.unreadable(GENERAL)
    state = checks.state(GENERAL)
    assert state.unreadable_since == since
    assert state.owed_since is not None
    checks.unreadable(GENERAL, now=False)
    assert checks.state(GENERAL).unreadable_since is None


def test_stored_versions_in_a_stretch(checks: Checks, archive: Archive) -> None:
    for mid in (3, 4, 5):
        archive.save_message(message(mid), "live")
    when = T0 + timedelta(hours=1)
    archive.save_edit(4, ALEX, when, {"content": "x", "embeds": [], "mentions": []})
    assert checks.stored_versions(GENERAL, None) == {5: None, 4: when, 3: None, 1: None}
    assert list(checks.stored_versions(GENERAL, 5, limit=2)) == [4, 3]
    assert checks.stored_versions(GENERAL, 1) == {}


def test_what_a_check_reads_lifts_a_mark_only_after_the_opt_in(
    checks: Checks, archive: Archive, pg_conn: Conn
) -> None:
    """The check compares edit times, and a withheld message always differs. It stores what Discord
    has through ``save_message``, where the same condition holds as for any other version."""
    archive.save_message(message(3, author=SAM, content=OLD), "live")
    marked(archive, pg_conn, mid=3)  # out from minute 30 to 90, edited at 60
    for minute in (20, 60, 90):
        assert checks.stored_versions(GENERAL, None)[3] is None  # differs from Discord's
        found = edited(NEW, minutes(minute), mid=3)
        assert not archive.save_message(found, "backfill")
        assert archive.read_message(3) == {"withheld": True}
    assert archive.save_message(edited(LATER, minutes(91), mid=3), "backfill")
    assert shown(archive, 3) == LATER
    assert checks.stored_versions(GENERAL, None)[3] == minutes(91)


def test_impossible_states_refused(checks: Checks, pg_conn: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO capture_checks (channel_id, before_id) VALUES (%s, 5)", (GENERAL,)
        )


def test_a_first_message_that_could_not_be_stored(checks: Checks, archive: Archive) -> None:
    """The channel holds nothing yet, but a check has to bring the message back."""
    empty = MEDIA + 1
    archive.save_channel(Channel(empty, GUILD, "empty"))
    assert checks.owe() == 2  # a lost connection: catching up reads the empty one
    assert checks.owe([empty]) == 1
    assert empty in [c.channel_id for c in checks.due()]
    checks.begin(empty)
    checks.finish(empty)
    assert empty not in [c.channel_id for c in checks.due(timedelta(0))]


REPEATED: dict[str, tuple[Callable[[Checks], object], Callable[[CheckState], bool]]] = {
    "owe": (lambda c: c.owe([GENERAL]), lambda s: s.owed_since is not None),
    "begin": (lambda c: c.begin(GENERAL), lambda s: s.running),
    "advance": (lambda c: c.advance(GENERAL, 5), lambda s: s.before_id == 5),
    "finish": (lambda c: c.finish(GENERAL), lambda s: not s.running and s.owed_since is not None),
    "unreadable": (lambda c: c.unreadable(GENERAL), lambda s: s.unreadable_since is not None),
}


@pytest.mark.parametrize("name", REPEATED)
def test_every_write_can_be_repeated_after_an_unknown_commit(
    checks: Checks, archive: Archive, proxy: BreakingProxy, name: str
) -> None:
    """The server committed, the caller doesn't know, and calls the method again. For ``finish``:
    a gap during the check must still be owed after the second call."""
    call, holds = REPEATED[name]
    if name in ("advance", "finish"):
        checks.owe([GENERAL])
        checks.begin(GENERAL)
        checks.owe([GENERAL])
    broken = Archive(proxy.connect(), KEYRING, archive.blobs)
    proxy.cut = "after"
    with pytest.raises(CommitUnknownError):
        call(Checks(broken))
    assert proxy.server_confirmed.is_set()
    call(checks)
    assert holds(checks.state(GENERAL))
