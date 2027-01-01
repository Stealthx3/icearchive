"""A stored message that its member edits while opted out: the new words aren't kept, and the old
ones are removed for good."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from icearchive.model import Author, Channel, Message
from icearchive.policy import CapturePolicy
from icearchive.store import archive as archive_module
from icearchive.store.archive import Archive
from icearchive.store.checks import Checks
from tests.pg import KEYRING, Conn, blob_files, blocked, count, in_thread
from tests.synthetic import ALEX, BOT, GENERAL, GUILD, ROBIN, SAM, T0, image, message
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
    return archive.save_message(msg, "live")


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


def test_an_edit_while_out_removes_the_old_words(stored: Archive, pg_conn: Conn) -> None:
    stored.opt_out(SAM.id)
    assert shown(stored) == OLD  # opting out alone hides nothing
    assert not edit_event(stored, edited(NEW, minutes(60)))
    assert shown(stored) is None
    assert stored.read_attachment(5001) is None  # perhaps the picture was the point
    assert shown(stored, 2) == "Alex's words"
    assert count(pg_conn, "SELECT count(*) FROM message_revisions WHERE message_id = 1") == 0
    assert count(pg_conn, "SELECT count(*) FROM attachments") == 0
    assert blob_files(stored.blobs.root) == []
    assert stored.stored_ids(GENERAL) == [1, 2]  # the message itself stays
    assert count(pg_conn, "SELECT count(*) FROM refused_messages") == 0  # it is stored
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
    """If the bot couldn't see what the edit left, nobody can tell whether the words were replaced.
    So they are only hidden, and Discord is asked."""
    stored.opt_out(SAM.id)
    msg = emptied(minutes(60))
    assert msg.edited_at is not None
    assert not stored.save_message(msg, "live", content_known=content_known)
    assert shown(stored) is None
    assert stored.read_attachment(5001) is None
    assert count(pg_conn, "SELECT count(*) FROM message_revisions WHERE message_id = 1") == (
        0 if content_known else 1
    )
    stored.opt_in(SAM.id)
    hidden = {"withheld": True}
    assert stored.read_message(1) == (
        hidden if content_known else {**hidden, "until_understood": True}
    )
    assert Checks(stored).to_ask() == ([] if content_known else [(GENERAL, 1)])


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
    pg_conn.execute("CREATE TEMP TABLE a AS SELECT * FROM attachments WHERE message_id = 1")
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.delete_message(1, GENERAL)
    pg_conn.execute("DELETE FROM redactions")
    pg_conn.execute("INSERT INTO messages SELECT * FROM m")
    pg_conn.execute("INSERT INTO message_revisions SELECT * FROM r")
    pg_conn.execute("INSERT INTO attachments SELECT * FROM a")
    assert stored.read_attachment(5001) is None
    assert stored.read_message(1) == {"withheld": True}


# ---------- what lifts a mark, and what doesn't ----------


def marked(archive: Archive, conn: Conn, mid: int = 1) -> None:
    """Out from minute 30 to 90, edited at 60."""
    archive.opt_out(SAM.id)
    edit_event(archive, edited(NEW, minutes(60), mid=mid))
    conn.execute("DELETE FROM rights.opt_outs")
    was_out(conn, 30, 90)


@pytest.mark.parametrize("by_page", [True, False])
@pytest.mark.parametrize("minute", [20, 90])
def test_an_older_edit_that_arrives_late(
    stored: Archive, pg_conn: Conn, by_page: bool, minute: int
) -> None:
    """Newer than what is stored, but Sam replaced those words too."""
    marked(stored, pg_conn)
    late = edited("from in between", minutes(minute))
    if by_page:
        assert not stored.save_message(late, "backfill")
    else:
        assert not edit_event(stored, late)
    assert stored.read_message(1) == {"withheld": True}
    assert edit_event(stored, edited(LATER, minutes(91)))
    assert shown(stored) == LATER


def test_learnt_too_late_and_read_again_after_opting_in(stored: Archive) -> None:
    """Hidden until Sam edits again, as if the edit had been made while out."""
    stored.opt_out(SAM.id)
    stored.save_message(edited(NEW, minutes(5)), "backfill")
    stored.opt_in(SAM.id)
    assert not stored.save_message(edited(NEW, minutes(5)), "backfill")
    assert stored.read_message(1) == {"withheld": True}


def test_the_latest_of_several_opt_outs_counts(stored: Archive, pg_conn: Conn) -> None:
    marked(stored, pg_conn)
    was_out(pg_conn, 120, 150)
    assert not edit_event(stored, edited(LATER, minutes(100)))
    assert shown(stored) is None
    assert edit_event(stored, edited(LATER, minutes(151)))


def test_stored_anew_beside_an_old_mark(stored: Archive, pg_conn: Conn) -> None:
    """An archive backup from before the message was stored, beside the newest rights."""
    marked(stored, pg_conn)
    pg_conn.execute("DELETE FROM messages WHERE message_id = 1")
    pg_conn.execute("DELETE FROM redactions")
    for old in (edited(NEW, minutes(60)), edited(OLD, minutes(20)), message(1, author=SAM)):
        assert not stored.save_message(old, "backfill")
    assert stored.stored_ids(GENERAL) == [2]
    assert stored.save_message(edited(LATER, minutes(91)), "backfill")
    assert shown(stored) == LATER
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 0


def test_lifting_a_mark_leaves_no_older_words(stored: Archive, pg_conn: Conn) -> None:
    history = Archive(pg_conn, KEYRING, stored.blobs, CapturePolicy(keep_edit_history=True))
    marked(stored, pg_conn)
    assert edit_event(history, edited(LATER, minutes(91)))
    assert history.revisions(1) == 1
    assert edit_event(history, edited("and once more", minutes(92)))
    assert history.revisions(1) == 2  # from here on as the policy says


# ---------- reading while something is written ----------


@pytest.mark.parametrize("what", ["text", "file"])
@pytest.mark.parametrize("then", ["edit", "erase"])
def test_nothing_slips_through_between_two_queries(
    stored: Archive,
    second: Archive,
    pg_conn: Conn,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    then: str,
) -> None:
    """The mark goes just after the reader's first query was answered."""
    marked(stored, pg_conn)
    real, asked = Archive._execute, 0

    def and_then(self: Archive, *args: Any) -> Any:
        nonlocal asked
        answer = real(self, *args)
        if self is stored:
            asked += 1
            if asked == 1 and then == "edit":
                msg = edited(LATER, minutes(91))
                assert msg.edited_at is not None
                second.save_message(replace(msg, attachments=(image(5001),)), "live")
            elif asked == 1:
                second.erase(SAM.id)
        return answer

    monkeypatch.setattr(Archive, "_execute", and_then)
    if what == "text":
        assert OLD not in str(stored.read_message(1))
    else:
        assert stored.read_attachment(5001) is None
    assert asked >= 1


# ---------- threads ----------

FROM_1 = Channel(1, GUILD, OLD, "thread", GENERAL, private=False, owner_id=ALEX.id)
OWN = Channel(GENERAL + 700, GUILD, "Sam's plan", "thread", GENERAL, False, SAM.id)


def test_a_thread_named_after_a_withheld_message(stored: Archive, pg_conn: Conn) -> None:
    """Alex started it from Sam's message, whose ID it has, and Discord took the name from there."""
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) == OLD
    marked(stored, pg_conn)
    assert stored.channel_name(1) is None
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None


def test_a_thread_renamed_while_its_owner_is_out(stored: Archive) -> None:
    stored.save_channel(OWN, True)
    stored.opt_out(SAM.id)
    stored.save_channel(OWN, True)
    assert stored.channel_name(OWN.id) == "Sam's plan"  # not renamed: opting out hides nothing
    renamed = replace(OWN, name="something else")
    stored.save_channel(renamed, True)
    assert stored.channel_name(OWN.id) is None
    stored.opt_in(SAM.id)
    assert stored.channel_name(OWN.id) is None
    stored.save_channel(renamed, True)
    assert stored.channel_name(OWN.id) == "something else"


RENAMED = replace(FROM_1, name="something else")
ANOTHER = replace(FROM_1, name="yet another")


def lifted(archive: Archive) -> None:
    assert edit_event(archive, edited(LATER, minutes(91)))


def test_the_name_stays_hidden_when_the_mark_goes(stored: Archive, pg_conn: Conn) -> None:
    """Editing a message doesn't rename its thread: the name still says the old words."""
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    lifted(stored)
    assert shown(stored) == LATER
    assert stored.channel_name(1) is None
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_it_stays_hidden_after_an_erasure(stored: Archive, pg_conn: Conn) -> None:
    """The name is Alex's to have; the words in it were Sam's."""
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    stored.erase(SAM.id)
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 0
    assert stored.channel_name(1) is None


def test_a_thread_first_saved_while_its_message_is_withheld(stored: Archive, pg_conn: Conn) -> None:
    marked(stored, pg_conn)
    stored.save_channel(FROM_1, True)
    lifted(stored)
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_without_a_stored_name_nobody_can_tell_a_rename(stored: Archive, pg_conn: Conn) -> None:
    thread = replace(FROM_1, owner_id=ROBIN.id)  # nothing of Robin's is stored, so no name is
    marked(stored, pg_conn)
    stored.save_channel(thread, True)
    lifted(stored)
    stored.save_message(message(3, author=ROBIN), "live")
    stored.save_channel(thread, True)
    assert stored.channel_name(1) is None
    stored.save_channel(replace(thread, name="something else"), True)
    assert stored.channel_name(1) == "something else"


def test_renamed_while_the_message_is_withheld(stored: Archive, pg_conn: Conn) -> None:
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) is None  # as long as the message is
    lifted(stored)
    stored.save_channel(RENAMED, True)  # it may say what Sam wrote in between
    assert stored.channel_name(1) is None
    stored.save_channel(ANOTHER, True)
    assert stored.channel_name(1) == "yet another"


def test_a_new_name_that_is_not_kept_shows_nothing_old(stored: Archive, pg_conn: Conn) -> None:
    """Alex opted out too and renames the thread: the old name must not come back for that."""
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    lifted(stored)
    stored.save_channel(FROM_1, True)
    stored.opt_out(ALEX.id)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) is None
    stored.opt_in(ALEX.id)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_a_rename_is_noticed_while_the_own_message_is_withheld(
    stored: Archive, pg_conn: Conn
) -> None:
    """Sam started the thread from their own message. The name goes although nobody can see it."""
    own = replace(FROM_1, owner_id=SAM.id)
    stored.save_channel(own, True)
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.save_channel(replace(own, name="something else"), True)
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE sealed_name IS NOT NULL") == 0


def test_deleted_after_retention_had_removed_it(stored: Archive, pg_conn: Conn) -> None:
    """Retention is nobody's wish, so the thread keeps its name. The deletion is one."""
    stored.save_channel(FROM_1, True)
    pg_conn.execute("SELECT redact_message(1, 'retention')")
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) == OLD
    assert not stored.delete_message(1, GENERAL)
    for thread in (FROM_1, RENAMED, ANOTHER):
        stored.save_channel(thread, True)
        assert stored.channel_name(1) is None


def test_a_name_that_slipped_in_beside_an_erasure(stored: Archive, pg_conn: Conn) -> None:
    """The thread was saved for the first time in the same moment, so the erasure didn't see it. The
    name isn't shown, and goes with the next list."""
    stored.erase(SAM.id)
    pg_conn.execute("UPDATE redactions SET reason = 'retention'")
    stored.save_channel(FROM_1, True)
    pg_conn.execute("UPDATE redactions SET reason = 'member_erasure'")
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE sealed_name IS NOT NULL") == 1
    assert stored.channel_name(1) is None
    stored.save_channel(FROM_1, True)
    assert count(pg_conn, "SELECT count(*) FROM channels WHERE sealed_name IS NOT NULL") == 0


def test_a_posts_title_comes_back_with_its_message(archive: Archive, pg_conn: Conn) -> None:
    """A post in a forum has its first message's ID, but the title is a text of its own."""
    forum = Channel(GENERAL + 5, GUILD, "ideas", "forum")
    post = Channel(20, GUILD, "Sam's title", "thread", forum.id, private=False, owner_id=SAM.id)
    archive.save_channel(forum, True)
    archive.save_channel(post, True)
    archive.save_message(replace(message(20, author=SAM), channel_id=post.id), "live")
    archive.save_channel(post, True)
    assert archive.channel_name(post.id) == "Sam's title"
    archive.opt_out(SAM.id)
    archive.save_message(replace(edited(NEW, minutes(60), mid=20), channel_id=post.id), "live")
    pg_conn.execute("DELETE FROM rights.opt_outs")
    was_out(pg_conn, 30, 90)
    assert archive.read_message(20) == {"withheld": True}
    assert archive.channel_name(post.id) is None
    later = replace(edited(LATER, minutes(91), mid=20), channel_id=post.id)
    assert archive.save_message(later, "live")
    assert archive.channel_name(post.id) == "Sam's title"


def test_a_thread_saved_just_as_its_message_is_marked(
    stored: Archive, second: Archive, pg_conn: Conn
) -> None:
    """Neither of the two may miss the other."""
    was_out(pg_conn, 30, 90)
    with second.conn.transaction():
        second._lock_message(1)
        second._redact_if_replaced(edited(NEW, minutes(60)), True, None, [])
        t, _ = in_thread(lambda: stored.save_channel(FROM_1, True))
        assert blocked(t)
    t.join(10)
    lifted(stored)
    assert stored.channel_name(1) is None


def test_the_migration_hides_names_of_messages_marked_before(
    stored: Archive, pg_conn: Conn
) -> None:
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    (path,) = Path(archive_module.__file__).parent.glob("migrations/0007_*.sql")
    pg_conn.execute("ALTER TABLE channels DROP COLUMN name_hidden")
    pg_conn.execute(path.read_text(encoding="utf-8").encode())
    lifted(stored)
    assert stored.channel_name(1) is None


# ---------- bots, files, and a second migration ----------


def test_bots_are_never_marked(archive: Archive, pg_conn: Conn) -> None:
    """The operator stops capturing bots. That is no bot's opt-out."""
    with_bots = Archive(pg_conn, KEYRING, archive.blobs, CapturePolicy(capture_bots=True))
    assert with_bots.save_message(message(1, author=BOT, content=OLD), "live")
    newer = edited(NEW, minutes(60), author=BOT)
    assert not edit_event(archive, newer)
    assert not archive.save_message(newer, "backfill")
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == 0
    assert shown(archive) == OLD


def test_files_of_a_withheld_message(archive: Archive, pg_conn: Conn) -> None:
    """A download that began before the opt-out ends after the opt-in."""
    pic = image(5001)
    archive.save_message(message(1, author=SAM, content=OLD, attachments=(pic,)), "live")
    assert archive.file_counts() == {"waiting": 1}
    marked(archive, pg_conn)
    assert not archive.attach_file(1, 5001, b"P" * 1024)
    assert count(pg_conn, "SELECT count(*) FROM attachments WHERE blob_path IS NOT NULL") == 0
    assert archive.file_counts() == {}


def test_the_migration_beside_newer_rights(stored: Archive, pg_conn: Conn) -> None:
    """The archive backup is from before 0006, the rights backup from after it."""
    marked(stored, pg_conn)
    (path,) = Path(archive_module.__file__).parent.glob("migrations/0006_*.sql")
    pg_conn.execute(path.read_text(encoding="utf-8").encode())
    assert stored.read_message(1) == {"withheld": True}


@pytest.mark.parametrize("what", ["the same", "text", "file", "its description", "a mention"])
def test_what_counts_as_replaced(archive: Archive, pg_conn: Conn, what: str) -> None:
    """The time alone doesn't: words or files must differ. Compared as they are stored."""
    pic = replace(image(5001), description="Sam's cat")
    text = f"hello <@{ALEX.id}>"
    first = replace(message(1, author=SAM, content=text, attachments=(pic,)), mentions=(ALEX.id,))
    archive.save_message(first, "live")
    archive.opt_out(SAM.id)
    later = replace(first, edited_at=minutes(60), embeds=({"title": "a preview"},), pinned=True)
    changes: dict[str, dict[str, Any]] = {
        "the same": {},
        "text": {"content": text + "!"},
        "file": {"attachments": (pic, image(5002))},
        "its description": {"attachments": (replace(pic, description=None),)},
        "a mention": {"content": f"hello <@{ROBIN.id}>"},
    }
    assert not archive.save_message(replace(later, **changes[what]), "live")
    gone = what != "the same"
    assert (archive.read_message(1) == {"withheld": True}) is gone
    assert count(pg_conn, "SELECT count(*) FROM rights.withheld") == gone
    row = pg_conn.execute("SELECT edited_at FROM messages").fetchone()
    assert row == (None,)  # when it was isn't kept in either case


# ---------- when a mark ends ----------


def marks(conn: Conn) -> list[int]:
    rows = conn.execute("SELECT message_id FROM rights.withheld ORDER BY 1").fetchall()
    return [int(r[0]) for r in rows]


def removed_days_ago(conn: Conn, days: float) -> None:
    conn.execute("UPDATE redactions SET redacted_at = now() - %s", (timedelta(days=days),))


@pytest.mark.parametrize(("days", "left"), [(0, [1]), (37.9, [1]), (38.1, [])])
def test_a_mark_ends_after_the_last_backup_with_its_message(
    stored: Archive, pg_conn: Conn, days: float, left: list[int]
) -> None:
    marked(stored, pg_conn)
    stored.delete_message(1, GENERAL)
    removed_days_ago(pg_conn, days)
    assert stored.expire_marks(35) == 1 - len(left)
    assert marks(pg_conn) == left


def test_backups_that_are_kept_longer(stored: Archive, pg_conn: Conn) -> None:
    marked(stored, pg_conn)
    stored.delete_message(1, GENERAL)
    removed_days_ago(pg_conn, 50)
    assert stored.expire_marks(60) == 0
    assert stored.expire_marks(35) == 1


def test_the_mark_of_a_stored_message_never_ends(stored: Archive, pg_conn: Conn) -> None:
    marked(stored, pg_conn)
    pg_conn.execute("INSERT INTO restores VALUES (now() - interval '400 days')")
    assert stored.expire_marks(35) == 0
    assert stored.read_message(1) == {"withheld": True}


def test_a_mark_that_outlived_an_erasure_ends(stored: Archive, pg_conn: Conn) -> None:
    """Deleted first, erased then: nobody knows any more whose mark it is, so only time ends it."""
    stored.opt_out(SAM.id)
    edit_event(stored, edited(NEW, minutes(60)))
    stored.delete_message(1, GENERAL)
    stored.erase(SAM.id)
    assert marks(pg_conn) == [1]
    removed_days_ago(pg_conn, 38.1)
    assert stored.expire_marks(35) == 1


@pytest.mark.parametrize(("restored", "gone"), [(None, 0), (37.9, 0), (38.1, 1)])
def test_a_mark_without_message_or_record(
    stored: Archive, pg_conn: Conn, restored: float | None, gone: int
) -> None:
    """What a backup from before the message was stored leaves, beside the newest rights."""
    marked(stored, pg_conn)
    pg_conn.execute("DELETE FROM messages WHERE message_id = 1")
    if restored is not None:
        pg_conn.execute("INSERT INTO restores VALUES (now() - interval '400 days')")
        pg_conn.execute(
            "INSERT INTO restores VALUES (now() - %s::interval)", (timedelta(days=restored),)
        )  # the last one counts
    assert stored.expire_marks(35) == gone


@pytest.mark.parametrize("brought_back", ["an older table", "none"])
def test_a_second_restore_only_makes_it_later(
    stored: Archive, pg_conn: Conn, brought_back: str
) -> None:
    """The backup holds the notes from back then, or none at all. The restore itself counts."""
    marked(stored, pg_conn)
    pg_conn.execute("DELETE FROM messages WHERE message_id = 1")
    if brought_back == "an older table":
        pg_conn.execute("INSERT INTO restores VALUES (now() - interval '40 days')")
    Checks(stored).restored()
    assert stored.expire_marks(35) == 0
    assert marks(pg_conn) == [1]
    pg_conn.execute("UPDATE restores SET restored_at = restored_at - interval '39 days'")
    assert stored.expire_marks(35) == 1


def test_a_threads_name_stays_hidden_after_the_mark(stored: Archive, pg_conn: Conn) -> None:
    thread = Channel(1, GUILD, "the old words", "thread", GENERAL, private=False, owner_id=ALEX.id)
    stored.save_channel(thread, True)
    marked(stored, pg_conn)
    stored.delete_message(1, GENERAL)
    removed_days_ago(pg_conn, 40)
    assert stored.expire_marks(35) == 1
    assert stored.channel_name(1) is None


def test_a_restore_can_bring_the_message_back_after_its_record(
    stored: Archive, pg_conn: Conn
) -> None:
    """Restored from before its removal, backed up like that, and restored again from in between:
    the record is the old one, but a newer backup holds the message."""
    marked(stored, pg_conn)
    stored.delete_message(1, GENERAL)
    removed_days_ago(pg_conn, 50)
    pg_conn.execute("INSERT INTO restores VALUES (now() - interval '30 days')")
    assert stored.expire_marks(35) == 0
    pg_conn.execute("UPDATE restores SET restored_at = now() - interval '39 days'")
    assert stored.expire_marks(35) == 1


@pytest.mark.parametrize("days", [0, -3])
def test_no_backups_at_all_is_a_mistake(stored: Archive, pg_conn: Conn, days: int) -> None:
    marked(stored, pg_conn)
    stored.delete_message(1, GENERAL)
    removed_days_ago(pg_conn, 400)
    with pytest.raises(ValueError, match="at least 1"):
        stored.expire_marks(days)
    assert marks(pg_conn) == [1]


@pytest.mark.parametrize("kind", ["text", "forum"])
def test_a_restore_remembers_that_a_threads_name_is_hidden(
    stored: Archive, pg_conn: Conn, kind: str
) -> None:
    """The backup is from before the mark, so it says that the name isn't hidden."""
    pg_conn.execute("UPDATE channels SET kind = %s WHERE channel_id = %s", (kind, GENERAL))
    thread = Channel(1, GUILD, "the old words", "thread", GENERAL, private=False, owner_id=ALEX.id)
    stored.save_channel(thread, True)
    marked(stored, pg_conn)
    pg_conn.execute("UPDATE channels SET name_hidden = false, name_hidings = 0")
    pg_conn.execute("DELETE FROM rights.hidden_names")  # the mark alone must do
    checks = Checks(stored)
    checks.restored()
    for channel in (GENERAL, 1):
        checks.begin(channel)
        checks.finish(channel, name_seen=True)
    assert edit_event(stored, edited(LATER, minutes(91)))  # the mark goes
    assert marks(pg_conn) == []
    # A post's title is a text of its own.
    assert stored.channel_name(1) == ("the old words" if kind == "forum" else None)


# ---------- a hidden thread name, and a restore ----------


def backup(conn: Conn) -> tuple[Any, ...] | None:
    """The thread's row as an archive backup of this moment holds it."""
    return conn.execute("SELECT to_jsonb(c)::text FROM channels c WHERE channel_id = 1").fetchone()


def restore(archive: Archive, conn: Conn, row: tuple[Any, ...] | None) -> None:
    """Put the row back beside today's rights, and finish both checks. As with ``pg_dump``, no
    trigger runs for the row."""
    conn.execute("DELETE FROM capture_checks WHERE channel_id = 1")
    conn.execute("DELETE FROM channels WHERE channel_id = 1")
    if row is not None:
        conn.execute("ALTER TABLE channels DISABLE TRIGGER USER")
        conn.execute(
            "INSERT INTO channels SELECT * FROM jsonb_populate_record(NULL::channels, %s::jsonb)",
            row,
        )
        conn.execute("ALTER TABLE channels ENABLE TRIGGER USER")
    checks = Checks(archive)
    checks.restored()
    for channel in (GENERAL, 1) if row is not None else (GENERAL,):
        checks.begin(channel)
        checks.finish(channel, name_seen=True)


def remembered(conn: Conn) -> list[int]:
    rows = conn.execute("SELECT thread_id FROM rights.hidden_names ORDER BY 1").fetchall()
    return [thread_id for (thread_id,) in rows]


def hidden_without_mark(archive: Archive, conn: Conn) -> tuple[Any, ...] | None:
    """Return the backup from before the name was hidden. The mark is gone since, and the list was
    read again."""
    archive.save_channel(FROM_1, True)
    before = backup(conn)
    marked(archive, conn)
    lifted(archive)
    archive.save_channel(FROM_1, True)
    assert marks(conn) == []
    return before


def test_a_backup_from_before_the_name_was_hidden(stored: Archive, pg_conn: Conn) -> None:
    before = hidden_without_mark(stored, pg_conn)
    restore(stored, pg_conn, before)
    assert stored.channel_name(1) is None
    stored.save_channel(FROM_1, True)  # Discord still has the same name
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_that_backup_after_the_thread_was_renamed(stored: Archive, pg_conn: Conn) -> None:
    """Whether the new name is the one that was hidden can't be known, so it waits for a rename."""
    before = hidden_without_mark(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    restore(stored, pg_conn, before)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) is None
    stored.save_channel(ANOTHER, True)
    assert stored.channel_name(1) == "yet another"


def test_a_backup_with_an_older_name_than_the_hidden_one(stored: Archive, pg_conn: Conn) -> None:
    """The name that was hidden isn't the one in the backup, but that is no rename."""
    stored.save_channel(replace(FROM_1, name="plan"), True)
    before = backup(pg_conn)
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    lifted(stored)
    restore(stored, pg_conn, before)
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_a_backup_from_the_first_time_a_name_was_hidden(stored: Archive, pg_conn: Conn) -> None:
    """Hidden, renamed, hidden again. The backup's row says that its name is hidden, but it means
    the first one."""
    hidden_without_mark(stored, pg_conn)
    first = backup(pg_conn)
    stored.save_channel(RENAMED, True)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    restore(stored, pg_conn, first)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) is None
    stored.save_channel(ANOTHER, True)
    assert stored.channel_name(1) == "yet another"


def test_a_newer_backup_from_before_the_first_restore(stored: Archive, pg_conn: Conn) -> None:
    """It holds a harmless name, but since then the restore hid the name once more. More is hidden
    than need be, until the next rename."""
    before = hidden_without_mark(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    after = backup(pg_conn)
    restore(stored, pg_conn, before)
    restore(stored, pg_conn, after)
    assert stored.channel_name(1) is None
    stored.save_channel(ANOTHER, True)
    # The restore took the name away, so this one only takes its place.
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"


def test_a_backup_from_after_the_rename_keeps_its_name(stored: Archive, pg_conn: Conn) -> None:
    """Otherwise every such name would be hidden by every restore, until the next rename."""
    hidden_without_mark(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    restore(stored, pg_conn, backup(pg_conn))
    assert stored.channel_name(1) == "something else"


def test_a_backup_from_while_the_words_were_redacted(stored: Archive, pg_conn: Conn) -> None:
    stored.save_channel(FROM_1, True)
    marked(stored, pg_conn)
    restore(stored, pg_conn, backup(pg_conn))
    assert marks(pg_conn) == [1]
    lifted(stored)
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None


def test_a_backup_from_between_hiding_and_renaming(stored: Archive, pg_conn: Conn) -> None:
    hidden_without_mark(stored, pg_conn)
    between = backup(pg_conn)
    stored.save_channel(RENAMED, True)
    restore(stored, pg_conn, between)
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"
    restore(stored, pg_conn, backup(pg_conn))
    assert stored.channel_name(1) == "something else"


def test_an_old_backup_and_then_a_new_one(stored: Archive, pg_conn: Conn) -> None:
    before = hidden_without_mark(stored, pg_conn)
    restore(stored, pg_conn, before)
    stored.save_channel(FROM_1, True)
    stored.save_channel(RENAMED, True)
    after = backup(pg_conn)
    restore(stored, pg_conn, after)
    assert stored.channel_name(1) == "something else"
    restore(stored, pg_conn, before)
    assert stored.channel_name(1) is None


def test_a_name_hidden_for_the_second_time(stored: Archive, pg_conn: Conn) -> None:
    """The backup is from after the first rename, but from before the second name was hidden."""
    hidden_without_mark(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    between = backup(pg_conn)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    restore(stored, pg_conn, between)
    assert stored.channel_name(1) is None


def test_a_thread_the_backup_does_not_hold(stored: Archive, pg_conn: Conn) -> None:
    """It is new to the restored archive, but Discord still gives it the old words as its name.
    And what is remembered about it ends like everything else."""
    hidden_without_mark(stored, pg_conn)
    restore(stored, pg_conn, None)
    assert remembered(pg_conn) == [1]
    stored.save_channel(FROM_1, True)
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) == "something else"
    pg_conn.execute("UPDATE rights.hidden_names SET hidden_on = current_date - 39")
    pg_conn.execute("UPDATE restores SET restored_at = now() - interval '39 days'")
    stored.expire_marks(35)
    assert remembered(pg_conn) == []


def test_the_count_goes_on_where_rights_left_off(stored: Archive, pg_conn: Conn) -> None:
    """Hidden twice; then a restore without the thread, which is saved as new. A backup from
    between the two hidings must still look older."""
    hidden_without_mark(stored, pg_conn)
    stored.save_channel(RENAMED, True)
    between = backup(pg_conn)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    restore(stored, pg_conn, None)
    stored.save_channel(RENAMED, True)
    assert hidings(pg_conn) == (4, 4)
    restore(stored, pg_conn, between)
    stored.save_channel(RENAMED, True)
    assert stored.channel_name(1) is None


@pytest.mark.parametrize("gone", ["renamed", "off the list", "deleted"])
def test_the_name_is_remembered_when_it_leaves(stored: Archive, pg_conn: Conn, gone: str) -> None:
    before = hidden_without_mark(stored, pg_conn)
    if gone == "renamed":
        stored.save_channel(RENAMED, True)
    elif gone == "off the list":
        stored.save_channel(replace(FROM_1, private=True), False)
    else:
        stored._mark_channel_deleted(1)
        stored.finish_deleted_channels()
    assert remembered(pg_conn) == [1]
    restore(stored, pg_conn, before)
    assert stored.channel_name(1) is None


@pytest.mark.parametrize(
    ("hidden", "restored", "left"),
    [(37, None, [1]), (39, None, []), (400, 37.9, [1]), (400, 38.1, []), (37, 400, [1])],
)
def test_what_is_remembered_ends_like_a_mark(
    stored: Archive, pg_conn: Conn, hidden: int, restored: float | None, left: list[int]
) -> None:
    """Every backup that can still be restored is then from after the name was hidden."""
    hidden_without_mark(stored, pg_conn)
    pg_conn.execute(
        "UPDATE rights.hidden_names SET hidden_on = current_date - %s::integer", (hidden,)
    )
    if restored is not None:
        pg_conn.execute("INSERT INTO restores VALUES (now() - %s)", (timedelta(days=restored),))
    assert stored.expire_marks(35) == 0  # it counts marks
    assert remembered(pg_conn) == left
    assert stored.channel_name(1) is None


def test_a_new_thread_with_a_hidden_name_is_remembered(stored: Archive, pg_conn: Conn) -> None:
    marked(stored, pg_conn)
    stored.save_channel(FROM_1, True)
    assert remembered(pg_conn) == [1]


def test_only_hidden_names_are_remembered(stored: Archive, pg_conn: Conn) -> None:
    stored.save_channel(FROM_1, True)
    stored.save_channel(OWN, True)
    stored.save_channel(FROM_1, True)
    assert remembered(pg_conn) == []


def test_it_holds_nothing_but_the_id_a_day_and_how_often(stored: Archive, pg_conn: Conn) -> None:
    """The day, not the time: that would say when the member edited the message."""
    hidden_without_mark(stored, pg_conn)
    columns = pg_conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns"
        " WHERE table_schema = 'rights' AND table_name = 'hidden_names' ORDER BY 1"
    ).fetchall()
    assert columns == [("hidden_on", "date"), ("hidings", "integer"), ("thread_id", "bigint")]
    times = pg_conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
        " AND table_name = 'channels' AND column_name LIKE 'name\\_hid%%' ORDER BY 1",
        (),
    ).fetchall()
    assert times == [("name_hidden",), ("name_hidings",)]


def hidings(conn: Conn) -> tuple[Any, ...] | None:
    return conn.execute(
        "SELECT c.name_hidings, h.hidings FROM channels c"
        " JOIN rights.hidden_names h ON h.thread_id = c.channel_id"
    ).fetchone()


def test_hidings_are_counted_in_both_places(stored: Archive, pg_conn: Conn) -> None:
    before = hidden_without_mark(stored, pg_conn)
    assert hidings(pg_conn) == (2, 2)  # the mark, and its end
    stored.save_channel(RENAMED, True)
    assert hidings(pg_conn) == (2, 2)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    assert hidings(pg_conn) == (3, 3)
    restore(stored, pg_conn, before)  # its own count is 0
    assert hidings(pg_conn) == (4, 4)
    pg_conn.execute("DELETE FROM rights.hidden_names")  # its time has come
    stored.save_channel(FROM_1, True)
    stored.save_channel(RENAMED, True)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    assert hidings(pg_conn) == (5, 5)


@pytest.mark.parametrize("newer_rights", [False, True])
def test_names_hidden_before_that_migration(
    stored: Archive, pg_conn: Conn, newer_rights: bool
) -> None:
    """Beside a newer rights backup the table is neither refused nor emptied, and the archive's
    row doesn't look newer than what the table says."""
    before = hidden_without_mark(stored, pg_conn)
    stored.save_channel(OWN, True)
    (path,) = Path(archive_module.__file__).parent.glob("migrations/0011_*.sql")
    pg_conn.execute("DROP TRIGGER channels_note_hidden_name ON channels")
    pg_conn.execute("DROP TRIGGER channels_remember_hidden_name ON channels")
    pg_conn.execute("DROP FUNCTION note_hidden_name, remember_hidden_name")
    pg_conn.execute("ALTER TABLE channels DROP COLUMN name_hidings")
    if newer_rights:
        pg_conn.execute("INSERT INTO rights.hidden_names VALUES (77, 1, current_date)")
        pg_conn.execute("UPDATE rights.hidden_names SET hidings = 2 WHERE thread_id = 1")
    else:
        pg_conn.execute("DROP TABLE rights.hidden_names")
    pg_conn.execute(path.read_text(encoding="utf-8").encode())
    (path,) = Path(archive_module.__file__).parent.glob("migrations/0012_*.sql")
    later = path.read_text(encoding="utf-8")
    start = later.index("CREATE OR REPLACE FUNCTION note_hidden_name")
    pg_conn.execute(later[start : later.index("-- Threads of messages that were removed")].encode())
    assert remembered(pg_conn) == ([1, 77] if newer_rights else [1])
    assert hidings(pg_conn) == ((0, 2) if newer_rights else (1, 1))
    if newer_rights:  # the name that was hidden last is another one than the backup's
        restore(stored, pg_conn, backup(pg_conn))
        stored.save_channel(RENAMED, True)
    else:
        restore(stored, pg_conn, before)
    assert stored.channel_name(1) is None


def test_a_restore_counts_a_name_that_was_hidden_already(stored: Archive, pg_conn: Conn) -> None:
    """Two restores: first a backup from the first hiding, then one from after the second. In
    between, the thread's name was hidden for a new reason, which only the first restore noted."""
    hidden_without_mark(stored, pg_conn)
    first = backup(pg_conn)
    stored.save_channel(RENAMED, True)
    pg_conn.execute("UPDATE channels SET name_hidden = true WHERE channel_id = 1")
    stored.save_channel(ANOTHER, True)
    second = backup(pg_conn)
    assert hidings(pg_conn) == (2, 2)
    restore(stored, pg_conn, first)
    assert hidings(pg_conn) == (3, 3)
    stored.save_channel(ANOTHER, True)
    restore(stored, pg_conn, second)
    assert stored.channel_name(1) is None


def test_an_archive_newer_than_the_rights_tells_them(stored: Archive, pg_conn: Conn) -> None:
    """The rights backup is from before the name was hidden, the archive's from after it."""
    before = hidden_without_mark(stored, pg_conn)
    after = backup(pg_conn)
    pg_conn.execute("DELETE FROM rights.hidden_names")
    restore(stored, pg_conn, after)
    assert remembered(pg_conn) == [1]
    restore(stored, pg_conn, before)
    stored.save_channel(FROM_1, True)
    assert stored.channel_name(1) is None


def test_calling_restored_again_counts_nothing_twice(stored: Archive, pg_conn: Conn) -> None:
    before = hidden_without_mark(stored, pg_conn)
    restore(stored, pg_conn, before)
    counted = hidings(pg_conn)
    Checks(stored).restored()
    assert hidings(pg_conn) == counted
