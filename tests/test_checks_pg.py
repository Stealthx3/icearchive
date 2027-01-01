"""Which channels are owed a comparison with Discord (migration 0009)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from icearchive.model import Author, Channel, Message
from icearchive.store import archive as archive_module
from icearchive.store.archive import MANY_QUESTIONS, Archive, CommitUnknownError, Listing, Stretch
from icearchive.store.checks import Checks, CheckState
from tests.breaking_proxy import BreakingProxy
from tests.pg import KEYRING, Conn
from tests.synthetic import ALEX, BOT, GENERAL, GUILD, MEDIA, SAM, T0, edited_at, image, message

pytestmark = pytest.mark.pg
OLD, NEW = "the old words", "the new words"


def minutes(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def edited(content: str, at: datetime, author: Author = SAM, mid: int = 1) -> Message:
    return edited_at(at, mid, author, content)


def shown(archive: Archive, mid: int = 1) -> object:
    """What a book, a search or somebody else's export would get."""
    return (archive.read_message(mid) or {}).get("content")


def down_to(message_id: int) -> Stretch:
    """A page was read down to this message, a bot's."""
    return Stretch([message(message_id, author=BOT)], low=message_id)


@pytest.fixture
def checks(archive: Archive) -> Checks:
    archive.save_channel(Channel(MEDIA, GUILD, "media"), True)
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
    checks.advance(GENERAL, down_to(1))
    assert checks.state(GENERAL).owed_since == owed
    done = checks.finish(GENERAL, name_seen=True)
    assert (done.owed_since, done.running, done.before_id) == (None, False, None)
    assert done.covered_until is not None
    assert done.covered_until > owed
    assert checks.state(MEDIA).owed_since is not None  # each channel for itself


def test_a_gap_during_a_check_neither_restarts_nor_covers_it(checks: Checks) -> None:
    checks.owe([GENERAL])
    checks.begin(GENERAL)
    checks.advance(GENERAL, down_to(50))
    first = checks.state(GENERAL).owed_since
    checks.owe([GENERAL])
    during = checks.state(GENERAL)
    assert (during.running, during.before_id, during.owed_since) == (True, 50, first)
    after = checks.finish(GENERAL, name_seen=True)
    assert after.owed_since is not None  # one more check
    assert first is not None
    assert after.owed_since > first  # since the second gap
    assert after.covered_until is not None
    assert after.covered_until < after.owed_since
    checks.begin(GENERAL)
    assert checks.finish(GENERAL, name_seen=True).owed_since is None


def test_a_gap_during_a_routine_check_is_owed(checks: Checks) -> None:
    checks.begin(GENERAL)
    assert checks.state(GENERAL).owed_since is None
    checks.owe([GENERAL])
    assert checks.finish(GENERAL, name_seen=True).owed_since is not None


def test_a_running_check_goes_on_after_a_restart(checks: Checks, second: Archive) -> None:
    checks.begin(GENERAL)
    checks.advance(GENERAL, down_to(500))
    checks.advance(GENERAL, down_to(900))  # never up again
    assert Checks(second).begin(GENERAL).before_id == 500


def test_order_of_what_is_due(checks: Checks, archive: Archive, pg_conn: Conn) -> None:
    archive.save_channel(Channel(MEDIA + 1, GUILD, "empty"))
    assert [c.channel_id for c in checks.due()] == [GENERAL, MEDIA]  # never checked; not the empty
    for channel in (GENERAL, MEDIA):
        checks.begin(channel)
        checks.finish(channel, name_seen=True)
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


def test_back_on_the_list_without_saying_when(checks: Checks, archive: Archive) -> None:
    """Then what was posted meanwhile would be taken, and nobody would notice."""
    general = Channel(GENERAL, GUILD, "general")
    archive.save_channel(general, True, Listing(T0, itself=True))
    archive.unlist(GENERAL)
    with pytest.raises(ValueError, match="listing"):
        archive.save_channel(general, archived=True)
    assert not next(c for c in archive.stored_channels() if c.id == GENERAL).listed
    archive.save_channel(general, True, Listing(T0 + timedelta(days=1), itself=True))
    assert len(archive.gaps()) == 1


@pytest.mark.parametrize("what", ["text", "file"])
@pytest.mark.parametrize("then", ["an edit", "leaving"])
def test_nothing_slips_through_between_two_queries(
    archive: Archive,
    second: Archive,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    then: str,
) -> None:
    """The refusal goes just after the reader's first query was answered. Whoever asks whether a
    message is hidden, and then for its words, shows the old ones here."""
    old = message(7, author=SAM, content="the old words", attachments=(image(5001),))
    archive.save_message(old, "live", {5001: b"x" * 1024})
    Checks(archive).unclear(GENERAL, [7])
    now = archive.now() + timedelta(seconds=1)
    new = edited_at(now, mid=7, author=SAM, content="the new words")
    real, asked = Archive._execute, 0

    def and_then(self: Archive, *args: Any) -> Any:
        nonlocal asked
        answer = real(self, *args)
        if self is archive:
            asked += 1
            if asked == 1 and then == "an edit":
                assert second.save_message(new, "backfill", read_at=now)
            elif asked == 1:
                second.opt_out(SAM.id)
        return answer

    monkeypatch.setattr(Archive, "_execute", and_then)
    if what == "text":
        assert "the old words" not in str(archive.read_message(7))
    else:
        assert archive.read_attachment(5001) is None
    assert asked >= 1


def test_what_hides_a_message_sees_what_the_query_sees(pg_conn: Conn, archive: Archive) -> None:
    """As VOLATILE each of them would take a newer snapshot than the query that reads the words."""
    rows = pg_conn.execute(
        "SELECT proname, provolatile::text FROM pg_proc"
        " WHERE proname IN ('is_outdated', 'is_hidden', 'is_unchecked') ORDER BY 1"
    ).fetchall()
    assert rows == [("is_hidden", "s"), ("is_outdated", "s"), ("is_unchecked", "s")]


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
    archive.save_message(edited_at(when, 4), "live")
    assert checks.stored_versions(GENERAL, None) == {5: None, 4: when, 3: None, 1: None}
    assert list(checks.stored_versions(GENERAL, 5, limit=2)) == [4, 3]
    assert checks.stored_versions(GENERAL, 1) == {}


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
    checks.finish(empty, name_seen=True)
    assert empty not in [c.channel_id for c in checks.due(timedelta(0))]


REPEATED: dict[str, tuple[Callable[[Checks], object], Callable[[CheckState], bool]]] = {
    "owe": (lambda c: c.owe([GENERAL]), lambda s: s.owed_since is not None),
    "begin": (lambda c: c.begin(GENERAL), lambda s: s.running),
    "advance": (lambda c: c.advance(GENERAL, down_to(5)), lambda s: s.before_id == 5),
    "finish": (
        lambda c: c.finish(GENERAL, name_seen=True),
        lambda s: not s.running and s.owed_since is not None,
    ),
    "restored": (
        lambda c: c.restored(),
        lambda s: s.owed_since is not None and not s.running,
    ),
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


# ---------- a stored message whose newer version nobody understands ----------

HIDDEN = {"withheld": True, "until_understood": True}


@pytest.fixture
def pictured(checks: Checks, archive: Archive) -> Archive:
    msg = message(5, author=SAM, content=OLD, attachments=(image(5001),))
    archive.save_message(msg, "live", {5001: b"P" * 1024})
    return archive


def test_it_is_not_shown_and_is_asked_for(checks: Checks, pictured: Archive) -> None:
    """There is a newer version, and nobody knows what it says."""
    pictured.note_refused(GENERAL, [5], [])
    assert pictured.read_message(5) == HIDDEN
    assert pictured.read_attachment(5001) is None
    assert to_be_asked(pictured) == [5]
    assert owed(checks) == set()
    assert checks.state(MEDIA).owed_since is None
    assert shown(pictured, 1) is not None  # only this one
    assert pictured.outdated_messages() == {GENERAL: (5,)}
    assert pictured.refused_messages() == {}  # it is in the archive


def test_a_message_that_is_not_stored_owes_nothing(checks: Checks, archive: Archive) -> None:
    archive.note_refused(GENERAL, [6], [])
    assert checks.state(GENERAL).owed_since is None
    assert archive.refused_messages() == {GENERAL: (6,)}
    assert archive.outdated_messages() == {}


def test_a_check_that_changes_nothing_isnt_owed_again(checks: Checks, pictured: Archive) -> None:
    """It finds the same odd version. The text stays hidden, but checks don't go on for ever."""
    pictured.note_refused(GENERAL, [5], [])
    checks.begin(GENERAL)
    pictured.note_refused(GENERAL, [5], [])
    assert checks.finish(GENERAL, name_seen=True).owed_since is None
    assert pictured.read_message(5) == HIDDEN


def test_read_properly_it_is_shown_again(checks: Checks, pictured: Archive) -> None:
    """It was the same version after all."""
    pictured.note_refused(GENERAL, [5], [])
    asked = pictured.now()
    assert not pictured.save_message(message(5, author=SAM, content=OLD), "backfill", read_at=asked)
    pictured.note_refused(GENERAL, [], [5], asked)
    assert shown(pictured, 5) == OLD
    assert pictured.read_attachment(5001) == b"P" * 1024


@pytest.mark.parametrize("newer", [True, False])
def test_a_page_from_before_shows_nothing(checks: Checks, pictured: Archive, newer: bool) -> None:
    """The page was on its way when the event with the odd version came."""
    asked = pictured.now()
    pictured.note_refused(GENERAL, [5], [])
    old = edited("in between", minutes(6), mid=5) if newer else message(5, author=SAM, content=OLD)
    pictured.save_message(old, "backfill", read_at=asked)
    pictured.note_refused(GENERAL, [], [5], asked)
    assert pictured.read_message(5) == HIDDEN


def test_first_stored_from_a_page_from_before(checks: Checks, archive: Archive) -> None:
    asked = archive.now()
    archive.note_refused(GENERAL, [6], [])
    assert archive.save_message(message(6), "backfill", read_at=asked)
    assert archive.read_message(6) == HIDDEN
    assert to_be_asked(archive) == [6]
    assert owed(checks) == set()


def test_an_event_takes_no_refusal_back(checks: Checks, archive: Archive) -> None:
    """It may have waited in the queue, and be older than what was refused. A page asked for later
    can't be."""
    archive.note_refused(GENERAL, [1, 6], [])
    checks.begin(GENERAL)
    checks.finish(GENERAL, name_seen=True)
    assert archive.save_message(message(6), "live")
    assert archive.read_message(6) == HIDDEN
    assert archive.outdated_messages() == {GENERAL: (1, 6)}
    assert to_be_asked(archive) == [1, 6]
    asked = archive.now()
    archive.note_refused(GENERAL, [], [1, 6], asked)
    assert shown(archive, 6) is not None


def test_a_newer_version_as_an_event_is_a_reason_to_ask(checks: Checks, archive: Archive) -> None:
    """Asked before, Discord still gave the malformed version. Now there is something to find."""
    archive.note_refused(GENERAL, [1], [])
    checks.asked(1, archive.now())
    assert checks.to_ask() == []
    new = edited(NEW, minutes(6), author=ALEX)
    assert new.edited_at is not None
    assert archive.save_message(new, "live")
    assert archive.read_message(1) == HIDDEN
    assert checks.to_ask() == [(GENERAL, 1)]


def test_a_second_refusal_counts_from_its_own_time(checks: Checks, pictured: Archive) -> None:
    pictured.note_refused(GENERAL, [5], [])
    asked = pictured.now()
    pictured.note_refused(GENERAL, [5], [])
    pictured.note_refused(GENERAL, [], [5], asked)
    assert pictured.read_message(5) == HIDDEN


def test_files_of_an_outdated_message(checks: Checks, archive: Archive) -> None:
    archive.save_message(message(5, author=SAM, attachments=(image(5001),)), "live")
    assert archive.files_missing(GENERAL) == [(5, 5001)]
    archive.note_refused(GENERAL, [5], [])
    assert archive.files_missing(GENERAL) == []
    assert archive.file_counts() == {}
    assert not archive.attach_file(5, 5001, b"P" * 1024)


def test_hidden_until_its_channel_is_deleted_completely(checks: Checks, pictured: Archive) -> None:
    """The channel is marked first, then its messages go in batches, and a stop can come between."""
    pictured.note_refused(GENERAL, [5, 6], [])
    pictured._mark_channel_deleted(GENERAL)
    assert pictured.read_message(5) == HIDDEN
    assert pictured.read_attachment(5001) is None
    assert pictured.refused_messages() == {}  # 6 can't come any more
    pictured.redact_channel(GENERAL)
    assert pictured.outdated_messages() == {}


def test_past_its_retention_but_not_removed_yet(
    checks: Checks, pictured: Archive, pg_conn: Conn
) -> None:
    pg_conn.execute("UPDATE channels SET retention_days = 1 WHERE channel_id = %s", (GENERAL,))
    pictured.note_refused(GENERAL, [5, 6], [])
    assert pictured.read_message(5) == HIDDEN
    assert pictured.refused_messages() == {}  # 6 isn't wanted any more


@pytest.mark.parametrize("refused", [True, False])
def test_a_newer_version_that_comes_too_late_to_be_stored(
    checks: Checks, pictured: Archive, pg_conn: Conn, refused: bool
) -> None:
    """Understood, but past the retention: the old words are out of date all the same."""
    pg_conn.execute("UPDATE channels SET retention_days = 1 WHERE channel_id = %s", (GENERAL,))
    if refused:
        pictured.note_refused(GENERAL, [5], [])
    asked = pictured.now()
    assert not pictured.save_message(edited(NEW, minutes(6), mid=5), "backfill", read_at=asked)
    pictured.note_refused(GENERAL, [], [5], asked)
    assert pictured.read_message(5) == HIDDEN
    pictured.apply_retention()
    assert pictured.read_message(5) is None
    assert pictured.outdated_messages() == {}


def test_the_same_version_past_the_retention_hides_nothing(
    checks: Checks, pictured: Archive, pg_conn: Conn
) -> None:
    pg_conn.execute("UPDATE channels SET retention_days = 1 WHERE channel_id = %s", (GENERAL,))
    assert not pictured.save_message(message(5, author=SAM, content=OLD), "backfill")
    assert shown(pictured, 5) == OLD


def test_a_channel_with_nothing_but_refused_messages(checks: Checks, archive: Archive) -> None:
    """Only a check reads them again: catching up is past them."""
    only = MEDIA + 1
    archive.save_channel(Channel(only, GUILD, "odd"), True)
    archive.note_refused(only, [6], [])
    assert only in [c.channel_id for c in checks.due()]
    assert checks.owe() == 3
    assert checks.state(only).owed_since is not None


def test_running_checks_come_first_then_the_oldest(checks: Checks) -> None:
    checks.owe([MEDIA])
    checks.owe([GENERAL])
    assert [c.channel_id for c in checks.due()] == [MEDIA, GENERAL]
    checks.begin(GENERAL)
    assert [c.channel_id for c in checks.due()] == [GENERAL, MEDIA]


def test_an_old_version_repeated_live_shows_nothing(checks: Checks, pictured: Archive) -> None:
    pictured.note_refused(GENERAL, [5], [])
    assert not pictured.save_message(message(5, author=SAM, content=OLD), "live")
    assert pictured.read_message(5) == HIDDEN


def test_a_thread_from_such_a_message_has_no_name(checks: Checks, archive: Archive) -> None:
    thread = Channel(1, GUILD, "quotes it", "thread", GENERAL, private=False, owner_id=ALEX.id)
    archive.save_channel(thread, True)
    asked = archive.now()
    archive.note_refused(GENERAL, [1], [])
    assert archive.channel_name(1) is None
    asked = archive.now()
    archive.note_refused(GENERAL, [], [1], asked)
    assert archive.channel_name(1) == "quotes it"


# ---------- events nobody understands ----------


def to_be_asked(archive: Archive) -> list[int]:
    """The refused messages that Discord is to be asked for, one by one."""
    rows = archive.conn.execute(
        "SELECT message_id FROM refused_messages WHERE asked_at IS NULL ORDER BY message_id"
    )
    return [int(r[0]) for r in rows]


def owed(checks: Checks) -> set[int]:
    return {c for c in (GENERAL, MEDIA) if checks.state(c).owed_since is not None}


def test_an_odd_edit(checks: Checks, archive: Archive) -> None:
    """Hidden at once, and asked for by itself. No reason to check the whole channel."""
    checks.unclear(GENERAL, [1, 6])
    assert archive.read_message(1) == HIDDEN
    assert archive.refused_messages() == {GENERAL: (6,)}
    assert checks.to_ask() == [(GENERAL, 1), (GENERAL, 6)]
    assert owed(checks) == set()


def test_an_odd_edit_without_its_channel(checks: Checks, archive: Archive) -> None:
    checks.unclear(None, [2])  # the store knows where it is
    assert archive.read_message(2) == HIDDEN
    assert checks.to_ask() == [(MEDIA, 2)]
    assert owed(checks) == set()


def test_an_odd_deletion(checks: Checks, archive: Archive) -> None:
    checks.unclear(GENERAL, [])
    assert owed(checks) == {GENERAL}
    assert shown(archive) is not None  # nobody knows which one


def test_part_of_a_bulk_deletion(checks: Checks, archive: Archive) -> None:
    checks.unclear(GENERAL, [1], more=True)
    assert archive.read_message(1) == HIDDEN
    assert owed(checks) == {GENERAL}


def test_a_message_nobody_can_place(checks: Checks, archive: Archive) -> None:
    checks.unclear(None, [2, 6])
    assert archive.read_message(2) == HIDDEN
    assert archive.refused_messages() == {}
    assert owed(checks) == {GENERAL, MEDIA}  # 6 could be anywhere


def test_a_page_after_an_odd_event_is_stored_hidden(checks: Checks, archive: Archive) -> None:
    asked = archive.now()
    checks.unclear(GENERAL, [6])
    assert archive.save_message(message(6), "backfill", read_at=asked)
    assert archive.read_message(6) == HIDDEN


def test_each_event_is_asked_for_once(checks: Checks, archive: Archive) -> None:
    checks.unclear(GENERAL, [1])
    archive.note_refused(GENERAL, [1], [], archive.now())  # it is still in that shape
    assert checks.to_ask() == []
    assert archive.read_message(1) == HIDDEN
    checks.unclear(GENERAL, [1])
    assert checks.to_ask() == [(GENERAL, 1)]


def test_an_older_answer_doesnt_count_as_one(checks: Checks, archive: Archive) -> None:
    before = archive.now()
    checks.unclear(GENERAL, [1])
    archive.note_refused(GENERAL, [1], [], before)
    checks.asked(1, before)
    assert checks.to_ask() == [(GENERAL, 1)]


def test_many_odd_events_owe_a_check_instead(checks: Checks, archive: Archive) -> None:
    many = list(range(100, 100 + MANY_QUESTIONS))
    checks.unclear(GENERAL, many)
    assert len(checks.to_ask(100)) == MANY_QUESTIONS
    assert owed(checks) == set()
    checks.unclear(MEDIA, [200])
    checks.unclear(GENERAL, [300])
    assert checks.to_ask(100) == [(MEDIA, 200)]
    assert owed(checks) == {GENERAL}
    assert archive.refused_messages() == {GENERAL: (*many, 300), MEDIA: (200,)}


def test_answers_that_may_lag(checks: Checks, archive: Archive) -> None:
    archive.answers_lag = timedelta(seconds=30)
    checks.unclear(GENERAL, [1])
    assert checks.to_ask() == []  # not yet
    archive.note_refused(GENERAL, [], [1], archive.now())
    assert archive.read_message(1) == HIDDEN
    assert checks.could_be_deleted([1, 2, 77], archive.now()) == []
    later = archive.now() + timedelta(seconds=31)
    assert checks.could_be_deleted([1, 2, 77], later) == [2, 1]
    archive.note_refused(GENERAL, [], [1], later)
    assert shown(archive) is not None


def test_an_event_without_anything(checks: Checks) -> None:
    checks.unclear(None, [])
    assert owed(checks) == {GENERAL, MEDIA}


def test_an_odd_message_from_a_channel_off_the_list(checks: Checks, archive: Archive) -> None:
    """Nobody wanted it, so it isn't missing. What is stored from there still counts."""
    archive.unlist(GENERAL)
    assert checks.unclear(GENERAL, [1, 6])
    assert archive.refused_messages() == {}
    assert archive.read_message(1) == HIDDEN
    assert checks.to_ask() == [(GENERAL, 1)]


def test_an_odd_event_from_a_channel_nobody_stored(checks: Checks, archive: Archive) -> None:
    """The caller is told, so that it lists the channels again."""
    assert checks.unclear(GENERAL, [])
    checks.begin(GENERAL)
    checks.finish(GENERAL, name_seen=True)
    assert not checks.unclear(MEDIA + 9, [6])
    assert owed(checks) == set()
    assert archive.refused_messages() == {}


def test_the_migration_owes_a_check_for_what_was_refused_before(
    checks: Checks, archive: Archive, pg_conn: Conn
) -> None:
    pg_conn.execute(
        "INSERT INTO refused_messages (message_id, channel_id) VALUES (1, %s)", (GENERAL,)
    )
    pg_conn.execute(  # what 0009 found, and 0012 removed
        "CREATE FUNCTION is_withheld(bigint) RETURNS boolean LANGUAGE sql STABLE AS 'SELECT false'"
    )
    pg_conn.execute("DROP TABLE capture_checks")
    pg_conn.execute("DROP INDEX messages_channel_id_idx")
    (path,) = Path(archive_module.__file__).parent.glob("migrations/0009_*.sql")
    pg_conn.execute(path.read_text(encoding="utf-8").encode())
    assert owed(checks) == {GENERAL}


# ---------- after a restore ----------

UNCHECKED = {"withheld": True, "until_checked": True}


def test_after_a_restore_a_channel_is_hidden_until_it_was_checked(
    checks: Checks, pictured: Archive
) -> None:
    checks.restored()
    assert owed(checks) == {GENERAL, MEDIA}
    assert pictured.read_message(5) == pictured.read_message(2) == UNCHECKED
    assert pictured.read_attachment(5001) is None
    checks.begin(GENERAL)
    checks.advance(GENERAL, down_to(5))
    assert pictured.read_message(5) == UNCHECKED  # not page by page
    checks.finish(GENERAL, name_seen=True)
    assert shown(pictured, 5) == OLD
    assert pictured.read_attachment(5001) == b"P" * 1024
    assert pictured.read_message(2) == UNCHECKED  # each channel for itself


def test_a_check_from_the_backup_starts_again(checks: Checks, archive: Archive) -> None:
    """Going on from its old position would skip the newest messages."""
    checks.owe([GENERAL])
    checks.begin(GENERAL)
    checks.advance(GENERAL, down_to(1))
    checks.owe([GENERAL])
    checks.restored()
    state = checks.state(GENERAL)
    assert (state.running, state.before_id, state.covered_until) == (False, None, None)
    assert state.owed_since is not None
    assert checks.begin(GENERAL).before_id is None
    assert checks.finish(GENERAL, name_seen=True).owed_since is None
    assert shown(archive) is not None


def test_another_gap_does_not_hide_a_checked_channel(checks: Checks, archive: Archive) -> None:
    """Hidden because of the restore, not because a check is owed."""
    checks.restored()
    checks.begin(GENERAL)
    checks.owe([GENERAL])
    assert checks.finish(GENERAL, name_seen=True).owed_since is not None
    assert shown(archive) is not None


def test_an_unreadable_channel_stays_hidden(checks: Checks, archive: Archive) -> None:
    checks.restored()
    checks.unreadable(GENERAL)
    assert archive.read_message(1) == UNCHECKED


def test_a_thread_has_no_name_until_it_was_checked(checks: Checks, archive: Archive) -> None:
    """Also a post without its first message: its title may have been changed since the backup."""
    archive.save_channel(Channel(70, GUILD, "ideas", "forum"), True)
    thread = Channel(77, GUILD, "a name", "thread", 70, private=False, owner_id=ALEX.id)
    archive.save_channel(thread, True)
    checks.restored()
    assert archive.channel_name(77) is None
    assert archive.channel_name(GENERAL) == "general"  # the admin's words, and no member's
    checks.begin(77)
    checks.finish(77, name_seen=True)
    assert archive.channel_name(77) == "a name"


def test_what_is_stored_meanwhile_is_hidden_too(checks: Checks, archive: Archive) -> None:
    """Its file is fetched at once all the same, or it would be asked for twice."""
    checks.restored()
    assert archive.save_message(message(6, attachments=(image(5006),)), "live")
    assert archive.read_message(6) == UNCHECKED
    assert archive.files_missing(GENERAL) == [(6, 5006)]
    assert archive.attach_file(6, 5006, b"P" * 1024)
    assert archive.read_attachment(5006) is None
    checks.begin(GENERAL)
    checks.finish(GENERAL, name_seen=True)
    assert shown(archive, 6) is not None


def test_a_channel_that_was_checked_before_is_hidden_too(checks: Checks, archive: Archive) -> None:
    """Nearly every channel has a finished check when a restore comes."""
    checks.unreadable(GENERAL)
    checks.begin(GENERAL)
    checks.finish(GENERAL, name_seen=True)
    checks.unreadable(GENERAL)
    checks.restored()
    assert archive.read_message(1) == UNCHECKED
    state = checks.state(GENERAL)
    assert state.owed_since is not None
    assert state.unreadable_since is None  # that was back then


def test_a_threads_name_waits_for_the_message_it_was_started_from(
    checks: Checks, archive: Archive
) -> None:
    thread = Channel(1, GUILD, "quotes it", "thread", GENERAL, private=False, owner_id=ALEX.id)
    archive.save_channel(thread, True)
    checks.restored()
    checks.begin(1)
    checks.finish(1, name_seen=True)
    assert archive.channel_name(1) is None
    checks.begin(GENERAL)
    checks.finish(GENERAL, name_seen=True)
    assert archive.channel_name(1) == "quotes it"


def test_files_are_counted_while_a_channel_is_unchecked(checks: Checks, archive: Archive) -> None:
    archive.save_message(message(5, author=SAM, attachments=(image(5001),)), "live")
    checks.restored()
    assert archive.file_counts() == {"waiting": 1}


def test_a_channel_that_was_being_deleted_in_the_backup(checks: Checks, archive: Archive) -> None:
    archive._mark_channel_deleted(GENERAL)
    checks.restored()
    assert archive.read_message(1) == UNCHECKED
    assert owed(checks) == {MEDIA}  # there is nothing to ask Discord about
    archive.finish_deleted_channels()
    assert archive.read_message(1) is None


@pytest.mark.parametrize("seen", [True, False])
def test_a_restored_name_that_was_not_read_again_goes(
    checks: Checks, archive: Archive, seen: bool
) -> None:
    thread = Channel(1, GUILD, "quotes it", "thread", GENERAL, private=False, owner_id=ALEX.id)
    archive.save_channel(thread, True)
    checks.restored()
    for channel in (GENERAL, 1):
        checks.begin(channel)
        checks.finish(channel, name_seen=seen)
    assert archive.channel_name(1) == ("quotes it" if seen else None)
    assert archive.channel_name(GENERAL) == "general"
