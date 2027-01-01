"""The store against a model of what it may show, after every write. See ``store_model``.

Random steps find orders nobody thought of, but don't say which rule they cover. So every rule also
has a scenario of its own.
"""

from __future__ import annotations

import os
import random
import time
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from icearchive.store.archive import Archive
from tests.made_up_discord import Step, World, plan, shorten
from tests.pg import TEST_DSN, Conn, empty_database, new_archive
from tests.store_model import Member, Post
from tests.synthetic import GENERAL

pytestmark = pytest.mark.pg

SEEDS = range(int(os.environ.get("ICEARCHIVE_SEEDS", "40")))
SHORTEN = float(os.environ.get("ICEARCHIVE_SHORTEN_SECONDS", "90"))  # for each failing seed
STEPS = 150
_reached: Counter[str] = Counter()
_ran: set[int] = set()
_shortened: list[int] = []


@pytest.fixture
def world(archive: Archive, pg_conn: Conn) -> World:
    return World(archive, pg_conn)


@pytest.fixture
def sam(world: World) -> Member:
    return world.members[0]


@pytest.fixture
def robin(world: World) -> Member:
    return world.members[1]


def play(steps: list[Step], root: Path) -> tuple[str | None, World]:
    """The steps in an empty database, until something goes wrong. What did, and the world then."""
    empty_database()
    with psycopg.connect(TEST_DSN) as conn:
        world = World(new_archive(conn, root / uuid4().hex), conn)
        try:
            for step in steps:
                world.do(step)
            world.settle()
        except Exception as exc:
            conn.rollback()
            return f"{type(exc).__name__}: {exc}", world
    return None, world


@pytest.mark.parametrize("seed", SEEDS)
def test_random_steps(tmp_path: Path, seed: int) -> None:
    if not TEST_DSN:
        pytest.skip("set ICEARCHIVE_TEST_DSN to run PostgreSQL tests")
    _ran.add(seed)
    steps = plan(random.Random(seed), STEPS)  # noqa: S311  (the same steps every time)
    mistake, world = play(steps, tmp_path)
    if mistake and len(_shortened) < 3:  # each can take a minute and a half
        _shortened.append(seed)
        steps = shorten(steps, lambda fewer: play(fewer, tmp_path)[0], SHORTEN)
        mistake, world = play(steps, tmp_path)
    if mistake:
        pytest.fail(f"{mistake}\nWhat happened, in order:{world.story()}", pytrace=False)
    _reached.update({case for case, times in world.seen.items() if times})


def test_the_seeds_reach_every_case() -> None:
    """Or the test above proves less than it seems to. Counted in seeds: a single one can reach the
    same case a hundred times."""
    if _ran != set(SEEDS):
        assert not (TEST_DSN and "CI" in os.environ), "not every seed ran"
        pytest.skip("not every seed ran")
    for case in (
        "deleted",
        "deleted before it was stored",
        "not understood",
        "an edit against a wish",
        "hidden",
        "restored",
        "a thread with its name",
        "a thread without its name",
        "shown in the end",
        "shown again after a wish",
        "a name that a wish hides",
        "a name beside words nobody understood",
        "a name shown in the end",
        "a name must be gone",
        "words redacted",
    ):
        assert _reached[case] >= len(SEEDS) / 4, (case, _reached)


# ---------- one scenario per rule ----------


def test_a_deletion_before_an_older_page(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.delete(post)
    world.deliver()
    world.settle()


def test_an_older_page_after_an_edit(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL, with_file=True)
    world.deliver()
    world.wait()
    world.ask_page(GENERAL)
    world.edit(post, keep_files=False)
    world.deliver()
    world.settle()


def test_an_event_that_waited_while_the_message_was_read(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.edit(post)
    world.edit(post)
    world.wait()
    world.ask_one(post)
    world.settle()


def test_an_older_page_after_an_edit_nobody_understands(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.wait()
    world.ask_page(GENERAL)
    world.edit(post, understood=False)
    world.deliver()
    world.settle()


def test_that_edit_before_the_message_is_stored(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.edit(post, understood=False)
    world.deliver()
    world.settle()


def test_an_opt_out_before_the_event_is_written(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post)
    world.write(sam, GENERAL)
    world.opt_out(sam)
    world.settle()


def test_an_event_from_before_the_opt_out(world: World, sam: Member) -> None:
    """The wish counts at the moment of the write. Nothing older is stored that could be hidden."""
    post = world.write(sam, GENERAL)
    world.opt_out(sam)
    world.deliver()
    assert world.archive.read_message(world.ids[post.number][0]) is None


def test_written_while_out_and_edited_after(world: World, sam: Member, robin: Member) -> None:
    """Never let in, so no mark. A thread named after it says what Sam wrote as a member again."""
    world.write(robin, GENERAL)
    world.opt_out(sam)
    post = world.write(sam, GENERAL)
    world.opt_in(sam)
    world.edit(post)
    world.catch_up()
    world.rename(post, post.versions[1].words)
    world.read_name(post)
    world.opt_out(sam)
    world.edit(post)
    world.settle()


def test_a_deletion_before_an_answer_with_an_edit_while_out(
    world: World, sam: Member, robin: Member
) -> None:
    post = world.write(sam, GENERAL)
    world.write(robin, GENERAL)
    world.catch_up()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    world.opt_out(sam)
    world.edit(post)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.delete(post)
    world.deliver()
    world.settle()


def test_an_edit_of_an_erased_member_leaves_no_note(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.erase(sam)
    world.edit(post)
    world.catch_up()
    assert _wishes(world) == world.archive.refused_messages() == {}
    world.edit(post)
    world.wait()
    world.ask_one(post)
    assert world.archive.refused_messages() == {}
    world.settle()


def test_an_edit_while_out_that_arrives_after_the_opt_in(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.opt_out(sam)
    world.edit(post)
    world.opt_in(sam)
    world.deliver()
    world.edit(post)
    world.settle()


def test_an_older_edit_that_arrives_after_the_opt_in(world: World, sam: Member) -> None:
    """Written before the opt-out, so no wish keeps it out. But Sam replaced it, too."""
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post)
    world.opt_out(sam)
    world.edit(post)
    world.wait()
    world.ask_one(post)
    world.opt_in(sam)
    world.deliver()
    world.settle()


def test_an_erasure_before_the_event_is_written(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post)
    world.write(sam, GENERAL)
    world.erase(sam)
    world.settle()


def test_a_note_about_an_erased_member_goes(world: World, sam: Member) -> None:
    """Once Discord has answered, nothing is left that says that there was a message."""
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post, understood=False)
    world.erase(sam)
    world.settle()


def test_a_restore_of_replaced_and_deleted_words(world: World, sam: Member) -> None:
    kept, gone = world.write(sam, GENERAL, with_file=True), world.write(sam, GENERAL)
    world.deliver()
    world.deliver()
    world.backup()
    world.edit(kept, keep_files=False)
    world.delete(gone)
    world.deliver()
    world.deliver()
    world.restore()
    world.settle()


def test_a_thread_named_after_words_that_were_replaced(
    world: World, sam: Member, robin: Member
) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(robin, GENERAL)  # the thread's owner has to be known
    world.deliver()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    assert world.archive.channel_name(world.ids[post.number][0]) == post.versions[0].words
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    world.opt_in(sam)
    world.edit(post)  # the mark goes, but not what the name says
    world.deliver()
    world.read_name(post)
    assert world.archive.channel_name(world.ids[post.number][0]) is None
    world.rename(post, "something else")
    world.read_name(post)
    assert world.archive.channel_name(world.ids[post.number][0]) == "something else"


def test_a_restore_of_a_hidden_name_whose_mark_is_gone(
    world: World, sam: Member, robin: Member
) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(robin, GENERAL)
    world.deliver()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    world.backup()
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.opt_in(sam)
    world.edit(post)
    world.deliver()
    world.restore()
    world.settle()
    world.check_names()


def _named(world: World, member: Member, robin: Member) -> Post:
    """A message, and a thread of Robin's with its words as a name."""
    post = world.write(member, GENERAL)
    world.write(robin, GENERAL)
    world.catch_up()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    assert _name(world, post) == post.versions[0].words
    return post


def _name(world: World, post: Post) -> str | None:
    return world.archive.channel_name(world.ids[post.number][0])


def test_a_name_goes_with_whoever_gave_it(world: World, sam: Member, robin: Member) -> None:
    post = _named(world, sam, robin)
    world.erase(robin)
    world.read_name(post)
    assert _name(world, post) is None
    world.settle()


def test_the_name_beside_an_edit_nobody_understands(
    world: World, sam: Member, robin: Member
) -> None:
    post = _named(world, sam, robin)
    world.edit(post, understood=False)
    world.deliver()
    assert _name(world, post) is None
    world.settle()


def test_a_name_after_a_restore(world: World, sam: Member, robin: Member) -> None:
    """The backup's name can be an old one. It shows once the list was read again."""
    post = _named(world, sam, robin)
    world.backup()
    world.restore()
    assert _name(world, post) is None
    world.settle()
    assert _name(world, post) == "the last name"


def test_a_thread_first_saved_after_the_mark_was_lifted(
    world: World, sam: Member, robin: Member
) -> None:
    """The accepted limit. If this fails, it is gone, and the judge should forget it, too."""
    post = world.write(sam, GENERAL)
    world.write(robin, GENERAL)
    world.catch_up()
    world.rename(post, post.versions[0].words)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.opt_in(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    assert _name(world, post) == post.versions[0].words
    world.settle()


def test_what_is_stored_off_the_list(world: World, sam: Member) -> None:
    """Edits and deletions of it still count."""
    kept, gone = world.write(sam, GENERAL), world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, False)
    world.edit(kept)
    world.delete(gone)
    world.settle()


def test_an_edit_while_out_and_a_page_on_its_way(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.opt_in(sam)
    world.settle()


def test_an_edit_while_out_that_is_read_before_the_first_event(world: World, sam: Member) -> None:
    """Found by the random steps. The reader is told of the edit while the first event waits."""
    post = world.write(sam, GENERAL)
    world.opt_out(sam)
    world.edit(post)
    world.opt_in(sam)
    world.wait()
    world.ask_one(post)
    world.settle()


def test_an_answer_that_lags(archive: Archive, pg_conn: Conn) -> None:
    world = World(archive, pg_conn, lag=1)
    post = world.write(world.members[0], GENERAL)
    world.deliver()
    world.wait()
    world.edit(post, understood=False)
    world.deliver()
    world.ask_page(GENERAL)
    assert world.page is not None
    assert list(world.page.rows) == [(post, 0)]
    world.settle()


def test_a_check_right_after_a_message_was_stored(archive: Archive, pg_conn: Conn) -> None:
    """Discord's answer doesn't have it yet. Taking it for deleted would be final."""
    world = World(archive, pg_conn, lag=1)
    post = world.write(world.members[0], GENERAL)
    world.deliver()
    world.check(GENERAL, at_once=True)
    assert not post.told_deleted
    world.settle()


def test_a_deletion_nobody_understands(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.delete(post, understood=False)
    world.deliver()
    world.settle()


def test_a_rename_the_archive_had_not_noticed(world: World, sam: Member, robin: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(robin, GENERAL)
    world.deliver()
    world.rename(post, "plan")
    world.read_name(post)
    world.rename(post, post.versions[0].words)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    world.opt_in(sam)
    world.edit(post)  # the mark goes
    world.deliver()


def test_a_new_message_off_the_list(world: World, sam: Member) -> None:
    world.put_on_list(GENERAL, False)
    post = world.write(sam, GENERAL)
    world.deliver()
    assert world.archive.read_message(world.ids[post.number][0]) is None
    assert world.archive.refused_messages() == {}


def test_a_list_of_names_from_before_the_mark(world: World, sam: Member, robin: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(robin, GENERAL)
    world.deliver()
    world.rename(post, "plan")
    world.read_name(post)
    world.rename(post, post.versions[0].words)
    world.ask_names()
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.write_names()
    assert _name(world, post) is None
    world.opt_in(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    assert _name(world, post) is None
    world.rename(post, "something else")
    world.read_name(post)
    assert _name(world, post) == "something else"


def test_deleted_on_request_and_restored(world: World, sam: Member, robin: Member) -> None:
    """Still on Discord, so a check would find it there and show it."""
    post = world.write(sam, GENERAL, with_file=True)
    world.deliver()
    world.write(robin, GENERAL)
    world.deliver()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    world.backup()
    world.remove_here(post)
    world.restore()
    assert world.archive.read_message(world.ids[post.number][0]) is None
    world.settle()
    world.check_names()
    assert world.archive.channel_name(world.ids[post.number][0]) is None


def test_deleted_on_request_before_its_page_is_written(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.remove_here(post)
    world.edit(post)
    world.settle()


def _wishes(world: World) -> dict[int, tuple[int, ...]]:
    rows = world.conn.execute("SELECT message_id FROM kept_out_edits").fetchall()
    return {int(message_id): () for (message_id,) in rows}


def test_a_note_of_a_kept_out_edit_ends(world: World, sam: Member) -> None:
    """And it is in no backup."""
    post, gone = world.write(sam, GENERAL), world.write(sam, GENERAL)
    world.events.clear()
    world.opt_out(sam)
    world.edit(post)
    world.edit(gone)
    world.catch_up()
    world.backup()
    row = world.conn.execute("SELECT count(*) FROM saved.kept_out_edits").fetchone()
    assert row == (0,)
    assert set(_wishes(world)) == {world.ids[p.number][0] for p in (post, gone)}
    world.delete(gone)
    world.catch_up()
    assert set(_wishes(world)) == {world.ids[post.number][0]}
    assert world.archive.expire_early() == 0
    assert world.archive.expire_early(timedelta(0)) == 2  # the note, and the early deletion
    assert _wishes(world) == {}


# ---------- redacted for good: an edit while its member is out ----------


def _redacted(world: World, member: Member) -> Post:
    post = world.write(member, GENERAL, with_file=True)
    world.catch_up()
    world.fetch_files()
    assert world._count_words(post) == 2
    world.opt_out(member)
    world.edit(post)
    world.deliver()
    return post


def test_old_words_are_removed_and_the_message_stays(world: World, sam: Member) -> None:
    post = _redacted(world, sam)
    message_id = world.ids[post.number][0]
    assert world._count_words(post) == 0
    assert world.archive.read_message(message_id) == {"withheld": True}
    assert world.archive.stored_ids(GENERAL) == [message_id]
    world.opt_in(sam)
    world.ask_page(GENERAL)
    world.catch_up()
    assert world._count_words(post) == 0  # it was written while Sam was out
    world.edit(post)
    world.settle()
    assert world._shown(post) == post.versions[2].words


def test_what_replaced_nothing_removes_nothing(world: World, sam: Member) -> None:
    """Discord tells of link previews, pins and flags too, with the edit time as it was."""
    plain = world.write(sam, GENERAL, with_file=True)
    edited = world.write(sam, GENERAL, with_file=True)
    world.edit(edited)
    world.catch_up()
    world.fetch_files()
    world.opt_out(sam)
    for event in list(world.delivered):
        world._deliver(*event)
    world.wait()
    world.ask_page(GENERAL)
    world.catch_up()
    assert world._count_words(plain) == world._count_words(edited) == 2
    world.opt_in(sam)
    world.settle()


def test_a_newer_time_with_the_same_words_removes_nothing(world: World, sam: Member) -> None:
    """Perhaps a moderator switched the link previews off, and Discord counts that as an edit."""
    post = world.write(sam, GENERAL, with_file=True)
    world.catch_up()
    world.fetch_files()
    world.opt_out(sam)
    touched = replace(world.message(post, 0), edited_at=world.tick(), embeds=({"title": "x"},))
    for read_at in (None, world.archive.now()):
        world.archive.save_message(touched, "live", content_known=True, read_at=read_at)
    assert world._count_words(post) == 2
    assert world._shown(post) == post.versions[0].words
    for other in (
        replace(touched, content="", attachments=()),  # the bot can't see it, so nobody can tell
        replace(touched, attachments=()),
    ):
        world.archive.save_message(other, "live", content_known=other.content != "")
        assert world._shown(post) is None
        assert world._count_words(post) == (0 if other.content else 2)


def test_an_edit_nobody_understands_removes_nothing(world: World, sam: Member) -> None:
    """Perhaps it was none. Discord is asked, and then it counts."""
    post = world.write(sam, GENERAL)
    world.deliver()
    world.opt_out(sam)
    world.edit(post, understood=False)
    world.deliver()
    assert world._shown(post) is None
    assert world._count_words(post) == 1
    world.wait()
    world.ask_one(post)
    assert world._count_words(post) == 0
    world.settle()


def test_a_file_that_arrives_after_the_words_are_gone(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL, with_file=True)
    world.deliver()
    world.move_file()
    assert world.download is not None
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.move_file()
    assert world._count_words(post) == 0
    assert world.seen["a file came too late"] == 1
    world.settle()


def test_a_restore_of_redacted_words(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL, with_file=True)
    world.catch_up()
    world.fetch_files()
    world.backup()
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.restore()
    assert world._count_words(post) == 0
    world.settle()
    world.opt_in(sam)
    world.settle()
    assert world._count_words(post) == 0


def test_a_restore_beside_older_rights(world: World, sam: Member) -> None:
    """The archive's backup knows of the redaction; the one of the exclusion lists doesn't yet."""
    post = _redacted(world, sam)
    world.backup()
    world.conn.execute("DELETE FROM rights.withheld")
    world.restore()
    world.opt_in(sam)
    world.settle()
    assert world._shown(post) is None


def test_out_and_in_a_second_time(world: World, sam: Member) -> None:
    """What was written in between was let in, and no wish concerns it any more."""
    post = _redacted(world, sam)
    world.opt_in(sam)
    world.edit(post)
    world.catch_up()
    world.opt_out(sam)
    world.opt_in(sam)
    world.settle()
    assert world._shown(post) == post.versions[2].words


@pytest.mark.parametrize("ahead", [-0.4, 0.4])
def test_discords_clock_is_another_one(archive: Archive, pg_conn: Conn, ahead: float) -> None:
    """Whether words were replaced is decided by Discord's times alone. Only when the member was
    out is told by the database's clock, so around the opt-in an edit can be kept out too long."""
    world = World(archive, pg_conn, ahead=ahead)
    sam = world.members[0]
    post = _redacted(world, sam)
    assert world._count_words(post) == 0
    kept = world.write(world.members[1], GENERAL)
    world.edit(kept)
    world.catch_up()
    assert world._shown(kept) == kept.versions[1].words
    world.opt_in(sam)
    time.sleep(abs(ahead))
    world.edit(post)
    world.deliver()
    assert world._shown(post) == post.versions[2].words


def test_events_twice_and_out_of_order(world: World, sam: Member) -> None:
    post, gone = world.write(sam, GENERAL), world.write(sam, GENERAL)
    world.edit(post)
    world.edit(post)
    world.delete(gone)
    world.events.reverse()
    world.catch_up()
    for event in list(world.delivered):
        world._deliver(*event)
    world.settle()


# ---------- the name of a thread, whoever started it ----------


def test_no_name_while_the_words_are_redacted(world: World, sam: Member, robin: Member) -> None:
    """Not even a new one: it may say what Sam wrote in between."""
    post = _named(world, sam, robin)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.rename(post, post.versions[1].words)
    world.read_name(post)
    assert not world._has_name(post)
    world.edit(post)
    world.catch_up()
    world.opt_in(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    assert _name(world, post) is None
    world.rename(post, "plan")
    world.read_name(post)
    assert _name(world, post) == "plan"


def test_a_list_of_names_from_before_the_return(world: World, sam: Member, robin: Member) -> None:
    """Otherwise it would count as the first name after it, and the one Discord has as a new one."""
    post = _named(world, sam, robin)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.ask_names()
    world.rename(post, post.versions[1].words)
    world.opt_in(sam)
    world.edit(post)
    world.deliver()
    world.write_names()
    world.read_name(post)
    assert _name(world, post) is None


@pytest.mark.parametrize("how", ["deleted", "not understood", "here", "erased"])
def test_a_name_goes_with_the_first_message(
    world: World, sam: Member, robin: Member, how: str
) -> None:
    """Robin started the thread, but its name says Sam's words."""
    post = _named(world, sam, robin)
    world.backup()
    if how == "here":
        world.remove_here(post)
    elif how == "erased":
        world.erase(sam)
    else:
        world.delete(post, understood=how == "deleted")
        world.deliver()
        world.wait()
        for asked in world._to_ask():
            world.ask_one(asked)
    assert not world._has_name(post)
    world.rename(post, "plan")
    world.read_name(post)
    assert not world._has_name(post)
    world.restore()
    assert _name(world, post) is None
    world.settle()
    world.check_names()
    assert not world._has_name(post)


def test_a_thread_first_saved_after_its_message_was_deleted(
    world: World, sam: Member, robin: Member
) -> None:
    post = world.write(sam, GENERAL)
    world.write(robin, GENERAL)
    world.catch_up()
    world.rename(post, post.versions[0].words)
    world.delete(post)
    world.deliver()
    world.read_name(post)
    assert not world._has_name(post)
