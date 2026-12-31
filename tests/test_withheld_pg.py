"""A stored message that its member edits while opted out: the new words aren't kept, and the old
ones appear nowhere any more."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from icearchive.model import Author, Message
from icearchive.store.archive import Archive
from tests.pg import KEYRING, Conn, count
from tests.synthetic import ALEX, GENERAL, SAM, T0, image, message
from tests.test_backfill_pg import Runner, make_server

pytestmark = pytest.mark.pg
OLD, NEW, LATER = "the old words", "the new words", "words after opting in"


def minutes(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def edited(content: str, at: datetime, author: Author = SAM, mid: int = 1) -> Message:
    msg = message(mid, author=author, content=content)
    return Message(**{**msg.__dict__, "edited_at": at})


def edit_event(archive: Archive, msg: Message) -> bool:
    assert msg.edited_at is not None
    return archive.save_edit(msg.id, msg.author, msg.edited_at, msg.payload(), set())


def shown(archive: Archive, mid: int = 1) -> object:
    """What a book, a search or somebody else's export would get."""
    return (archive.read_message(mid) or {}).get("content")


def was_out(conn: Conn, start: int, end: int) -> None:
    conn.execute(
        "INSERT INTO rights.opt_out_periods VALUES (%s, %s, %s)",
        (KEYRING.author_hash(SAM.id), minutes(start), minutes(end)),
    )


@pytest.fixture
def stored(archive: Archive) -> Archive:
    msg = message(1, author=SAM, content=OLD, attachments=(image(5001),))
    archive.save_message(msg, "live", {5001: b"P" * 1024})
    archive.save_message(message(2, author=ALEX, content="Alex's words"), "live")
    return archive


def test_an_edit_while_out_hides_the_old_words(stored: Archive, pg_conn: Conn) -> None:
    stored.opt_out(SAM.id)
    assert shown(stored) == OLD  # opting out alone hides nothing
    assert not edit_event(stored, edited(NEW, minutes(60)))
    assert shown(stored) is None
    assert stored.read_attachment(5001) is None  # perhaps the picture was the point
    assert shown(stored, 2) == "Alex's words"
    assert count(pg_conn, "SELECT count(*) FROM message_revisions WHERE message_id = 1") == 1
    assert count(pg_conn, "SELECT count(*) FROM early_edits") == 0
    stored.opt_in(SAM.id)
    assert shown(stored) is None  # still not the words they want shown


def test_the_member_is_told(stored: Archive) -> None:
    """Their own export says that something is withheld, instead of leaving it out."""
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    got = stored.read_message(1)
    assert got is not None
    assert got["withheld"] is True
    assert OLD not in str(got)


def test_edited_again_after_opting_in(stored: Archive) -> None:
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.opt_in(SAM.id)
    assert edit_event(stored, edited(LATER, datetime.now(T0.tzinfo) + timedelta(minutes=1)))
    assert shown(stored) == LATER


@pytest.mark.parametrize("still_out", [True, False])
def test_an_edit_found_by_reading(
    archive: Archive, stored: Archive, pg_conn: Conn, still_out: bool
) -> None:
    """The bot wasn't running when it happened."""
    server = make_server(messages=0)
    server.post(message(1, author=SAM, content=OLD))
    server.edit(server.current(GENERAL)[0], NEW, at=minutes(60))
    if still_out:
        archive.opt_out(SAM.id)
    else:
        was_out(pg_conn, 30, 90)
    Runner(archive.blobs)(server)
    assert shown(archive) is None


def test_an_edit_from_before_that_is_learnt_too_late(stored: Archive) -> None:
    """Changed first, opted out then: what is stored is what they had already replaced."""
    stored.opt_out(SAM.id)
    assert not stored.save_message(edited(NEW, minutes(5)), "backfill")
    assert shown(stored) is None


def test_what_hides_nothing(stored: Archive, pg_conn: Conn) -> None:
    edit_event(stored, edited(NEW, minutes(60)))
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))  # known already
    edit_event(stored, edited(OLD, minutes(30)))  # older
    edit_event(stored, edited("not Sam's message", minutes(90), mid=2))
    edit_event(stored, edited(NEW, minutes(90), mid=77))  # not stored
    assert shown(stored) == NEW
    assert shown(stored, 2) == "Alex's words"
    blank = message(2, author=ALEX, content="")
    edit_event(stored, Message(**{**blank.__dict__, "edited_at": minutes(90)}))
    assert shown(stored, 2) == "Alex's words"  # the bot can't see the content: no member's choice


def test_the_mark_says_as_little_as_possible(stored: Archive, pg_conn: Conn) -> None:
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    edit_event(stored, edited(NEW, minutes(70)))
    columns = pg_conn.execute(
        "SELECT table_schema, column_name FROM information_schema.columns"
        " WHERE table_name = 'withheld'"
    ).fetchall()
    assert columns == [("rights", "message_id")]  # in rights: an old backup can't undo it
    assert pg_conn.execute("SELECT * FROM rights.withheld").fetchall() == [(1,)]
    row = pg_conn.execute("SELECT edited_at FROM messages WHERE message_id = 1").fetchone()
    assert row == (None,)


def test_erasing_the_member_removes_the_marks(stored: Archive, pg_conn: Conn) -> None:
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.erase(SAM.id)
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 0


def test_no_files_are_fetched_for_withheld_messages(archive: Archive, pg_conn: Conn) -> None:
    archive.save_message(message(1, author=SAM, attachments=(image(5001),)), "live")
    assert archive.files_missing(GENERAL) == [(1, 5001)]
    archive.opt_out(SAM.id)
    edit_event(archive, edited(NEW, minutes(60)))
    archive.opt_in(SAM.id)
    assert archive.files_missing(GENERAL) == []


def emptied(at: datetime) -> Message:
    return edited("", at)


@pytest.mark.parametrize("content_known", [True, False])
def test_emptied_while_out(stored: Archive, pg_conn: Conn, content_known: bool) -> None:
    """Whether the bot could see what the edit left doesn't matter: it is newer."""
    stored.opt_out(SAM.id)
    msg = emptied(minutes(60))
    assert msg.edited_at is not None
    assert not stored.save_edit(1, SAM, msg.edited_at, msg.payload(), set(), content_known)
    assert shown(stored) is None
    assert stored.read_attachment(5001) is None
    assert count(pg_conn, "SELECT count(*) FROM message_revisions WHERE message_id = 1") == 1
    stored.opt_in(SAM.id)
    assert stored.read_message(1) == {"withheld": True}


def test_emptied_while_out_and_found_by_reading(archive: Archive, stored: Archive) -> None:
    server = make_server(messages=0)
    server.post(message(1, author=SAM, content=OLD))
    server.edit(server.current(GENERAL)[0], "", at=minutes(60))
    archive.opt_out(SAM.id)
    Runner(archive.blobs)(server)
    assert archive.read_message(1) == {"withheld": True}


def test_deleted_while_out(stored: Archive, pg_conn: Conn) -> None:
    """Gone, not withheld. The mark stays: an old backup may bring the message back."""
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    assert stored.delete_message(1, GENERAL)
    assert stored.read_message(1) is None
    assert stored.stored_ids(GENERAL) == [2]
    assert count(pg_conn, "SELECT count(*) FROM redactions") == 1
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 1
    stored.opt_in(SAM.id)
    late = datetime.now(T0.tzinfo) + timedelta(minutes=1)
    assert not edit_event(stored, edited(LATER, late))
    assert stored.read_message(1) is None


def test_deleted_while_out_before_the_edit_arrives(stored: Archive, pg_conn: Conn) -> None:
    stored.opt_out(SAM.id)
    stored.delete_message(1, GENERAL)
    assert not edit_event(stored, edited(NEW, minutes(60)))
    assert stored.read_message(1) is None
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 0


def test_an_old_backup_brings_nothing_back(stored: Archive, pg_conn: Conn) -> None:
    """The archive's tables from before the edit, beside the newest rights."""
    pg_conn.execute("CREATE TEMP TABLE m AS SELECT * FROM messages WHERE message_id = 1")
    pg_conn.execute("CREATE TEMP TABLE r AS SELECT * FROM message_revisions WHERE message_id = 1")
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.delete_message(1, GENERAL)
    pg_conn.execute("DELETE FROM redactions")
    pg_conn.execute("INSERT INTO messages SELECT * FROM m")
    pg_conn.execute("INSERT INTO message_revisions SELECT * FROM r")
    assert stored.read_message(1) == {"withheld": True}
