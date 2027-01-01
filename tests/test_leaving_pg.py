"""What happens when a member leaves the archive, and when they come back (docs/design/leaving.md).

Who wrote where, in any order of events, is judged by ``test_store_model_pg``. This is the rest:
what others wrote, replies, names, files, lists, and the lists from before migration 0012."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from icearchive import crypto
from icearchive.model import Author, Channel, Message
from icearchive.store.archive import Archive, Cursor, Edge, Stretch, snowflake_at, snowflake_time
from icearchive.store.checks import Checks
from icearchive.store.migrate import LEDGER_DDL, discover, migrate
from tests.pg import KEYRING, Conn, blocked, count, in_thread
from tests.synthetic import ALEX, BOT, GENERAL, GUILD, MEDIA, ROBIN, SAM, T0, image, message

pytestmark = pytest.mark.pg
SOMEONE = "<@someone>"


def said(archive: Archive, mid: int) -> str:
    got = archive.read_message(mid)
    assert got is not None
    return str(got["content"])


def sealed_text(archive: Archive, conn: Conn, mid: int) -> str:
    """What the database really holds, without what reading does to it."""
    row = conn.execute(
        "SELECT k.key_id::text, k.wrapped_key, r.sealed FROM message_revisions r"
        " JOIN keystore.author_keys k USING (key_id) WHERE message_id = %s AND revision = 0",
        (mid,),
    ).fetchone()
    assert row is not None
    key = crypto.unwrap_key(KEYRING.kek, bytes(row[1]), row[0])
    return crypto.open_sealed(key, bytes(row[2]), f"message:{mid}:0".encode()).decode()


def reply(mid: int, to: int, author: Author = ALEX, answered: Author | None = None) -> Message:
    msg = replace(message(mid, author=author), kind="reply", reply_to_id=to)
    return replace(msg, reply_to_author_id=answered.id if answered else None)


def reply_to(conn: Conn, mid: int) -> object:
    row = conn.execute("SELECT reply_to_id FROM messages WHERE message_id = %s", (mid,)).fetchone()
    assert row is not None
    return row[0]


# ---------- what others wrote ----------


def test_others_mentions_say_someone(archive: Archive, pg_conn: Conn) -> None:
    text = f"<@{SAM.id}> and <@{ROBIN.id}>"
    robin = f"<@~{KEYRING.mention(ROBIN.id)}>"
    picture = replace(image(5001), description=f"drawn by <@{SAM.id}>")
    archive.save_message(message(1, content=text, attachments=(picture,)), "live")
    archive.opt_out(SAM.id)
    assert said(archive, 1) == f"{SOMEONE} and {robin}"  # at once
    assert KEYRING.mention(SAM.id) in sealed_text(archive, pg_conn, 1)
    assert archive.forget_mentions() == 2  # the text and the file's description
    stored = json.loads(sealed_text(archive, pg_conn, 1))
    assert stored["content"] == f"{SOMEONE} and {robin}"
    assert KEYRING.mention(SAM.id) not in str(stored)
    assert archive.forget_mentions() == 0
    archive.opt_in(SAM.id)
    assert said(archive, 1) == f"{SOMEONE} and {robin}"  # for good


def test_a_mention_written_after_they_left(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    archive.save_message(message(1, content=f"where is <@{SAM.id}>?"), "live")
    assert KEYRING.mention(SAM.id) not in sealed_text(archive, pg_conn, 1)


def test_only_what_is_older_than_the_return_says_someone(archive: Archive) -> None:
    for mid in (1, 9):
        archive.save_message(message(mid, content=f"<@{SAM.id}>"), "live")
    archive.opt_out(SAM.id)
    archive.opt_in(SAM.id, T0 + timedelta(minutes=5))
    now = f"<@~{KEYRING.mention(SAM.id)}>"
    assert [said(archive, 1), said(archive, 9)] == [SOMEONE, now]
    assert archive.forget_mentions() == 1
    assert [said(archive, 1), said(archive, 9)] == [SOMEONE, now]


def test_mentions_in_batches(archive: Archive) -> None:
    for mid in range(1, 8):
        archive.save_message(message(mid, content=f"<@{SAM.id}>"), "live")
    archive.erase(SAM.id)
    assert archive.forget_mentions(batch=3) == 7


def test_leaving_again_and_a_restore_start_it_again(archive: Archive) -> None:
    archive.opt_out(SAM.id)
    archive.opt_in(SAM.id, T0)
    archive.forget_mentions()
    archive.save_message(message(1, content=f"<@{SAM.id}>"), "live")
    archive.opt_out(SAM.id)
    assert archive.forget_mentions() == 1
    Checks(archive).restored()
    row = archive.conn.execute("SELECT mentions_gone FROM rights.leavers").fetchone()
    assert row == (False,)


def test_a_mention_in_flight_while_they_leave(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    """It was sealed before they left and is stored after. The job waits for it, or it would count
    as done."""
    text = f"ask <@{SAM.id}>"
    with second._write():
        second.save_message(message(1, content=text), "live")
        archive.opt_out(SAM.id)
        t, _ = in_thread(archive.forget_mentions)
        assert blocked(t)
    t.join(5)
    assert KEYRING.mention(SAM.id) not in sealed_text(archive, pg_conn, 1)


def test_a_mention_beside_a_file_after_they_left(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    archive.forget_mentions()
    picture = replace(image(5001), description=f"for <@{SAM.id}>")
    archive.save_message(message(1, attachments=(picture,)), "live")
    row = pg_conn.execute(
        "SELECT k.key_id::text, k.wrapped_key, a.sealed_meta FROM attachments a"
        " JOIN keystore.author_keys k USING (key_id)"
    ).fetchone()
    assert row is not None
    key = crypto.unwrap_key(KEYRING.kek, bytes(row[1]), row[0])
    meta = crypto.open_sealed(key, bytes(row[2]), b"attachment:5001:meta").decode()
    assert SOMEONE in meta


def test_replies_to_them(archive: Archive, pg_conn: Conn) -> None:
    """A reply holds the ID of the message it answers."""
    archive.save_message(message(1, author=SAM), "live")
    archive.save_message(reply(2, to=1, answered=SAM), "live")
    assert reply_to(pg_conn, 2) == 1
    archive.opt_out(SAM.id)
    assert reply_to(pg_conn, 2) is None
    archive.save_message(reply(3, to=1, answered=SAM), "live")
    archive.save_message(reply(4, to=1), "live")  # Discord doesn't say whose it was
    archive.save_message(reply(5, to=2, answered=ALEX), "live")
    assert [reply_to(pg_conn, mid) for mid in (3, 4, 5)] == [None, None, 2]


def test_a_reply_in_flight_while_they_leave(
    archive: Archive, second: Archive, pg_conn: Conn
) -> None:
    archive.save_message(message(1, author=SAM), "live")
    with second._write():
        second.save_message(reply(2, to=1, answered=SAM), "live")
        t, _ = in_thread(lambda: archive.opt_out(SAM.id))
        assert blocked(t), "or the reply would keep the ID"
    t.join(5)
    assert reply_to(pg_conn, 2) is None


@pytest.mark.parametrize("why", ["past the retention", "in a gap"])
def test_a_reply_to_what_is_never_taken(archive: Archive, pg_conn: Conn, why: str) -> None:
    """Nothing would say later that the ID is theirs, so it isn't kept to begin with."""
    now = archive.now()
    old, new = snowflake_at(now - timedelta(days=60)), snowflake_at(now)
    if why == "past the retention":
        pg_conn.execute("UPDATE channels SET retention_days = 30")
    else:
        pg_conn.execute(
            "INSERT INTO rights.capture_gaps VALUES (%s, %s, %s)",
            (GENERAL, now - timedelta(days=90), now - timedelta(days=30)),
        )
    answer = replace(reply(new, to=old, answered=SAM), created_at=now)
    assert archive.save_message(answer, "live")
    assert reply_to(pg_conn, new) is None


def test_a_reply_read_before_what_it_answers(archive: Archive, pg_conn: Conn) -> None:
    """Reading goes backwards, so that is how most of them come."""
    archive.save_message(reply(2, to=1, answered=SAM), "backfill")
    assert reply_to(pg_conn, 2) == 1
    archive.opt_out(SAM.id)
    archive.save_message(message(1, author=SAM), "backfill", read_at=archive.now())
    assert reply_to(pg_conn, 2) is None


# ---------- placeholders ----------


def test_what_discord_wrote_about_them_leaves_none(archive: Archive) -> None:
    """ "Sam pinned a message." Nobody said anything."""
    archive.save_message(replace(message(1, author=SAM), kind="pins_add"), "live")
    archive.opt_out(SAM.id)
    archive.save_message(replace(message(2, author=SAM), kind="pins_add"), "live")
    assert archive.stored_ids(GENERAL) == archive.places(GENERAL) == []


def test_bots_leave_none(archive: Archive) -> None:
    archive.save_message(message(1, author=BOT), "live")
    assert archive.places(GENERAL) == []


def test_none_where_nothing_is_archived(archive: Archive) -> None:
    archive.opt_out(SAM.id)
    archive.save_channel(Channel(MEDIA, GUILD, "media"), archived=False)
    archive.save_message(message(1, author=SAM, channel=MEDIA), "live")
    assert archive.places(MEDIA) == []


def test_none_for_what_was_deleted(archive: Archive) -> None:
    archive.opt_out(SAM.id)
    archive.delete_message(1, GENERAL)
    archive.save_message(message(1, author=SAM), "live")
    assert archive.places(GENERAL) == []


def test_it_goes_with_its_channel(archive: Archive, pg_conn: Conn) -> None:
    archive.opt_out(SAM.id)
    archive.save_message(message(1, author=SAM), "live")
    pg_conn.execute("DELETE FROM channels WHERE channel_id = %s", (GENERAL,))
    assert count(pg_conn, "SELECT count(*) FROM someone_wrote") == 0


def test_none_is_taken_away_beside_a_message_nobody_understands(archive: Archive) -> None:
    """It could be theirs."""
    archive.opt_out(SAM.id)
    archive.save_message(message(1), "live")
    archive.save_message(message(2, author=SAM), "live")
    archive.save_message(message(3), "live")
    now = archive.now() + timedelta(minutes=1)
    page = Stretch([message(1), message(3)], unclear=[2], low=0, read_at=now)
    archive.settle_places(GENERAL, page)
    assert archive.places(GENERAL) == [1]
    archive.settle_places(GENERAL, replace(page, unclear=[]))
    assert archive.places(GENERAL) == []


def test_places_are_settled_across_pages(archive: Archive) -> None:
    """Sam wrote the last message of one page; what it comes after is on the next."""
    archive.opt_out(SAM.id)
    now = archive.now() + timedelta(minutes=1)
    first = [message(4), message(3, author=SAM)]
    archive.save_message(first[0], "backfill", read_at=now)
    edge = archive.settle_places(GENERAL, Stretch(first, low=3, read_at=now, first_time=True))
    assert edge == Edge(3, someone=True, unsure=False, above=4, said=4)
    assert archive.places(GENERAL) == [0]
    second = [message(2, author=SAM), message(1)]
    archive.save_message(second[1], "backfill", read_at=now)
    edge = archive.settle_places(
        GENERAL, Stretch(second, edge=edge, low=1, read_at=now, first_time=True)
    )
    assert edge == Edge(1, unsure=False, above=1, said=1)
    assert archive.places(GENERAL) == [1]


@pytest.mark.parametrize("oldest", [1, 2])
def test_reading_goes_on_from_another_message(archive: Archive, pg_conn: Conn, oldest: int) -> None:
    for mid, author in ((1, SAM), (2, ALEX), (3, SAM)):
        archive.save_message(message(mid, author=author), "live")
    archive.advance_cursor(GENERAL, oldest, 3)
    archive.opt_out(SAM.id)
    cursor = archive.cursor(GENERAL)
    assert (cursor.oldest, cursor.newest) == (2, 2)


def test_reading_remembers_no_message_that_is_not_stored(archive: Archive) -> None:
    """When its author leaves later, nothing would say that this ID is theirs."""
    archive.save_message(message(3), "live")
    archive.unlist(GENERAL)
    page = [message(5, author=SAM), message(4, author=BOT), message(3), message(2, author=SAM)]
    now = archive.now()
    archive.advance_cursor(GENERAL, stretch=Stretch(page, low=2, read_at=now))
    assert archive.cursor(GENERAL) == Cursor(3, 4)  # a bot doesn't leave
    later = [message(6, author=BOT), message(7, author=SAM)]
    archive.advance_cursor(GENERAL, ahead=later, read_at=now)
    assert archive.cursor(GENERAL) == Cursor(3, 6)


@pytest.mark.parametrize("said_above", [False, True])
def test_what_discord_wrote_goes_between_two_pages(archive: Archive, said_above: bool) -> None:
    """ "Sam pinned a message" was the last entry of a page. It goes with Sam, and nobody said
    anything there, unless Sam also wrote the next one above."""
    now = archive.now() + timedelta(minutes=1)
    first = [replace(message(3, author=SAM), kind="pins_add")]
    if said_above:
        first.insert(0, message(4, author=SAM))
    for m in first:
        archive.save_message(m, "backfill", read_at=now)
    page = Stretch(first, low=3, read_at=now, first_time=True)
    edge = archive.settle_places(GENERAL, page)
    archive.opt_out(SAM.id)
    archive.save_message(message(1), "backfill", read_at=now)
    rest = Stretch([message(1)], edge=edge, low=1, read_at=now, first_time=True)
    edge = archive.settle_places(GENERAL, rest)
    archive.settle_places(GENERAL, Stretch(edge=edge, low=0, read_at=now, first_time=True))
    assert archive.places(GENERAL) == ([1] if said_above else [])


def test_a_channel_off_the_list_keeps_its_placeholder(archive: Archive) -> None:
    """What was written there isn't taken any more, so reading it says nothing new; also if the
    message and the channel's beginning come with two pages."""
    archive.opt_out(SAM.id)
    archive.save_message(message(1, author=SAM), "live")
    assert archive.places(GENERAL) == [0]
    archive.unlist(GENERAL)
    now = archive.now()
    edge = archive.settle_places(GENERAL, Stretch([message(1, author=SAM)], low=1, read_at=now))
    assert edge.unsure
    archive.settle_places(GENERAL, Stretch(edge=edge, low=0, read_at=now))
    assert archive.places(GENERAL) == [0]


def test_a_position_with_nothing_else_around(archive: Archive) -> None:
    """Then reading begins again from the newest message."""
    archive.save_message(message(1, author=SAM), "live")
    archive.advance_cursor(GENERAL, 1, 1)
    archive.opt_out(SAM.id)
    cursor = archive.cursor(GENERAL)
    assert (cursor.oldest, cursor.newest, cursor.backfill_done) == (None, None, False)


# ---------- keys ----------


def test_a_destroyed_key_tells_only_the_day(archive: Archive, pg_conn: Conn) -> None:
    """When it was made is about when they first wrote, and together with the moment they left that
    could point to them."""
    archive.save_profile(SAM)
    pg_conn.execute("UPDATE keystore.author_keys SET created_at = now() - interval '40 days'")
    archive.opt_out(SAM.id)
    row = pg_conn.execute(
        "SELECT created_at = destroyed_at, destroyed_at ="
        " date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
        " FROM keystore.author_keys"
    ).fetchone()
    assert row == (True, True)


LIVE_KEYS = "SELECT count(*) FROM keystore.author_keys WHERE wrapped_key IS NOT NULL"


def test_an_old_backup_of_the_keys_after_the_return(archive: Archive, pg_conn: Conn) -> None:
    """It has the key from before they left, which would open older backups of the archive."""
    archive.save_profile(SAM)
    pg_conn.execute("CREATE TEMP TABLE kept AS TABLE keystore.author_keys")
    archive.opt_out(SAM.id)
    archive.opt_in(SAM.id, archive.now())
    with pg_conn.transaction():
        pg_conn.execute("SET LOCAL session_replication_role = replica")
        pg_conn.execute("DELETE FROM keystore.author_keys")
        pg_conn.execute("INSERT INTO keystore.author_keys SELECT * FROM kept")
    Checks(archive).restored()
    assert count(pg_conn, LIVE_KEYS) == 0
    archive.save_profile(SAM)
    assert archive.read_profile(SAM.id) is not None  # under a new one


def test_the_key_from_after_the_return_stays(archive: Archive, pg_conn: Conn) -> None:
    """Even if it looks older than the return, because Discord's clock is ahead."""
    archive.save_profile(SAM)
    archive.opt_out(SAM.id)
    back = archive.now() + timedelta(hours=1)
    archive.opt_in(SAM.id, back)
    post = replace(message(1, author=SAM), created_at=back + timedelta(hours=1))
    assert archive.save_message(post, "live")
    Checks(archive).restored()
    assert count(pg_conn, LIVE_KEYS) == 1


# ---------- names, profiles, lists ----------


def test_a_profile_and_the_key_go(archive: Archive, pg_conn: Conn) -> None:
    archive.save_profile(SAM)
    archive.opt_out(SAM.id)
    assert archive.read_profile(SAM.id) is None
    assert count(pg_conn, "SELECT count(*) FROM authors") == 0
    assert (
        count(pg_conn, "SELECT count(*) FROM keystore.author_keys WHERE wrapped_key IS NULL") == 1
    )
    archive.opt_in(SAM.id, T0)
    assert archive.save_message(message(1, author=SAM), "live")
    assert said(archive, 1) == message(1, author=SAM).content  # under a new key


def test_the_title_of_a_post_stays_with_its_starter(archive: Archive) -> None:
    """In a forum the title is a text of its own, not the first message's words."""
    forum = Channel(MEDIA, GUILD, "ideas", "forum")
    post = Channel(MEDIA + 7, GUILD, "a title", "thread", MEDIA, private=False, owner_id=ROBIN.id)
    archive.save_channel(forum, archived=True)
    archive.save_profile(ROBIN)
    archive.save_channel(post)
    assert archive.channel_name(post.id) == "a title"
    archive.opt_out(SAM.id)
    assert archive.channel_name(post.id) == "a title"
    archive.opt_out(ROBIN.id)
    assert archive.channel_name(post.id) is None


def test_a_name_that_mentions_them(archive: Archive) -> None:
    thread = Channel(
        1, GUILD, f"for <@{SAM.id}>", "thread", GENERAL, private=False, owner_id=ALEX.id
    )
    archive.save_message(message(1), "live")
    archive.save_channel(thread)
    archive.opt_out(SAM.id)
    assert archive.channel_name(1) == f"for {SOMEONE}"
    assert archive.forget_mentions() == 1
    assert archive.channel_name(1) == f"for {SOMEONE}"


@pytest.mark.parametrize("leave", [Archive.opt_out, Archive.erase])
def test_the_list_holds_no_id_and_no_time_of_leaving(
    archive: Archive, pg_conn: Conn, leave: Callable[[Archive, int], int]
) -> None:
    leave(archive, SAM.id)
    cursor = pg_conn.execute("SELECT * FROM rights.leavers")
    assert [c.name for c in cursor.description or ()] == [
        "author_hash",
        "for_good",
        "returned_at",
        "mentions_gone",
    ]
    row = cursor.fetchone()
    assert row is not None
    assert row[0] == KEYRING.author_hash(SAM.id)
    assert row[2] is None


def test_out_for_good_stays_for_good(archive: Archive) -> None:
    archive.erase(SAM.id)
    archive.opt_out(SAM.id)
    archive.opt_in(SAM.id)
    assert archive.member(SAM.id).erased
    assert archive.is_excluded(SAM.id)


def test_what_a_backup_brings_back_goes_again(archive: Archive, pg_conn: Conn) -> None:
    """One is out, and one came back in the meantime."""
    for mid, author in ((1, SAM), (2, ALEX), (3, ROBIN), (4, ROBIN)):
        archive.save_message(message(mid, author=author), "live")
    for author, back in ((SAM, None), (ROBIN, T0 + timedelta(minutes=3))):
        pg_conn.execute(
            "INSERT INTO rights.leavers (author_hash, for_good, returned_at)"
            " VALUES (%s, false, %s)",
            (KEYRING.author_hash(author.id), back),
        )
    Checks(archive).restored()
    assert archive.stored_ids(GENERAL) == [2, 4]
    assert archive.places(GENERAL) == [0, 2]


# ---------- the lists from before ----------


def test_the_migration_takes_over_the_old_lists(pg_conn: Conn) -> None:
    pg_conn.execute(LEDGER_DDL)
    for m in (m for m in discover() if m.version < 12):
        pg_conn.execute(m.sql.encode())
        pg_conn.execute(
            "INSERT INTO icearchive_migrations (version, name, checksum) VALUES (%s, %s, %s)",
            (m.version, m.name, m.checksum),
        )
    gone, out, back = (KEYRING.author_hash(a.id) for a in (SAM, ROBIN, ALEX))
    day = timedelta(days=1)
    pg_conn.execute("INSERT INTO rights.erasures (author_hash) VALUES (%s)", (gone,))
    pg_conn.execute("INSERT INTO rights.opt_outs (author_hash) VALUES (%s)", (out,))
    for who, start, end in (
        (back, T0, T0 + day),
        (back, T0 + 2 * day, T0 + 3 * day),
        (out, T0, T0),
    ):
        pg_conn.execute("INSERT INTO rights.opt_out_periods VALUES (%s, %s, %s)", (who, start, end))
    pg_conn.commit()
    migrate(pg_conn)
    rows = pg_conn.execute(
        "SELECT author_hash, for_good, returned_at, mentions_gone FROM rights.leavers"
    ).fetchall()
    assert {bytes(r[0]): r[1:] for r in rows} == {
        gone: (True, None, False),
        out: (False, None, False),
        back: (False, T0 + 3 * day, False),
    }
    left = pg_conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'rights'"
    ).fetchall()
    assert {str(r[0]) for r in left} == {
        "capture_gaps",
        "deleted_messages",
        "key_checks",
        "leavers",
        "off_list",
    }


def test_the_migration_takes_over_marks(pg_conn: Conn) -> None:
    """Withheld words stay hidden until Discord was asked, hidden names go, and so do edits that
    waited for their message."""
    pg_conn.execute(LEDGER_DDL)
    for m in (m for m in discover() if m.version < 12):
        pg_conn.execute(m.sql.encode())
        pg_conn.execute(
            "INSERT INTO icearchive_migrations (version, name, checksum) VALUES (%s, %s, %s)",
            (m.version, m.name, m.checksum),
        )
    pg_conn.execute("INSERT INTO guilds (guild_id, name) VALUES (%s, 'Example')", (GUILD,))
    pg_conn.execute(
        "INSERT INTO channels (channel_id, guild_id, kind, name, archived)"
        " VALUES (%s, %s, 'text', 'general', true)",
        (GENERAL, GUILD),
    )
    pg_conn.execute("INSERT INTO authors (author_id) VALUES (%s)", (ALEX.id,))
    key = pg_conn.execute(
        "INSERT INTO keystore.author_keys (author_id, kek_id, wrapped_key)"
        " VALUES (%s, 'kek', 'x') RETURNING key_id",
        (ALEX.id,),
    ).fetchone()
    assert key is not None
    for mid in (1, 2, 3):
        pg_conn.execute(
            "INSERT INTO messages (message_id, channel_id, author_id, created_at, capture_source)"
            " VALUES (%s, %s, %s, %s, 'live')",
            (mid, GENERAL, ALEX.id, T0),
        )
        pg_conn.execute(  # the threads started from them; the second one's name is hidden
            "INSERT INTO channels (channel_id, guild_id, parent_id, kind, owner_id, name_key_id,"
            " sealed_name, name_hidden) VALUES (%s, %s, %s, 'thread', %s, %s, %s, %s)",
            (mid, GUILD, GENERAL, ALEX.id, key[0], b"\x01" + bytes(40), mid == 2),
        )
    pg_conn.execute("INSERT INTO rights.withheld VALUES (1), (99)")  # 99: not in this archive
    pg_conn.execute(
        "INSERT INTO early_edits (message_id, author_id, edited_at, key_id, sealed)"
        " VALUES (4, %s, now(), %s, 'x')",
        (ALEX.id, key[0]),
    )
    assert count(pg_conn, "SELECT count(*) FROM rights.hidden_names") == 1
    pg_conn.commit()
    migrate(pg_conn)
    hidden = pg_conn.execute(
        "SELECT message_id, cause, asked_at IS NULL FROM refused_messages"
    ).fetchall()
    assert hidden == [(1, "not_written", True)]
    named = pg_conn.execute(
        "SELECT channel_id FROM channels WHERE sealed_name IS NOT NULL ORDER BY 1"
    ).fetchall()
    assert named == [(1,), (3,)]  # the first is hidden with its message until Discord was asked
    for table in ("rights.withheld", "rights.hidden_names", "early_edits"):
        assert count(pg_conn, "SELECT count(to_regclass(%s))", table) == 0


def test_the_migration_beside_newer_rights(archive: Archive, pg_conn: Conn) -> None:
    """An old archive backup beside the newest copy of the rights schema, which has it already."""
    archive.opt_out(SAM.id)
    pg_conn.commit()
    (path,) = Path(migrate.__code__.co_filename).parent.glob("migrations/0012_*.sql")
    text = path.read_text(encoding="utf-8")
    start = text.index("CREATE TABLE IF NOT EXISTS rights.leavers")
    end = text.index("-- 4. ")
    pg_conn.execute(text[start:end].encode())
    assert archive.is_excluded(SAM.id)


def test_a_thread_started_before_the_return_has_no_name(archive: Archive) -> None:
    thread = Channel(
        GENERAL + 500, GUILD, "a title", "thread", GENERAL, private=False, owner_id=ROBIN.id
    )
    archive.save_message(message(thread.id), "live")
    archive.opt_out(ROBIN.id)
    archive.opt_in(ROBIN.id, snowflake_time(thread.id))
    archive.save_profile(ROBIN)
    archive.save_channel(thread)
    assert archive.channel_name(thread.id) is None
