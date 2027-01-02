"""The store against a model of what it may show, after every write. See ``store_model``.

Random steps find orders nobody thought of, but don't say which rule they cover. So every rule also
has a scenario of its own.
"""

from __future__ import annotations

import os
import random
from collections import Counter
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from icearchive.store.archive import Archive
from tests.made_up_discord import AT_ONCE, Step, World, plan, shorten
from tests.pg import TEST_DSN, Conn, empty_database, new_archive
from tests.store_model import Member, Post
from tests.synthetic import GENERAL, MEDIA, SAM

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


@pytest.fixture
def alex(world: World) -> Member:
    return world.members[2]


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
        "an event of somebody who left",
        "a placeholder in the end",
        "hidden",
        "restored",
        "a thread with its name",
        "a thread without its name",
        "shown in the end",
        "a name beside words nobody understood",
        "a name shown in the end",
        "a name must be gone",
        "posted in a gap",
        "a reply linked in the end",
    ):
        assert _reached[case] >= len(SEEDS) / 5, (case, _reached)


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
    assert _name(world, post) == post.versions[0].words


def test_what_is_stored_off_the_list(world: World, sam: Member) -> None:
    """Edits and deletions of it still count."""
    kept, gone = world.write(sam, GENERAL), world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, False)
    world.edit(kept)
    world.delete(gone)
    world.settle()


def test_a_placeholder_off_the_list(world: World, sam: Member) -> None:
    """Nothing is taken there any more, so reading the channel says nothing about it."""
    world.opt_out(sam)
    world.write(sam, GENERAL)
    world.deliver()
    world.put_on_list(GENERAL, False)
    world.wait()
    world.ask_page(GENERAL)
    world.settle()


def test_no_placeholder_for_what_was_posted_in_a_gap(
    world: World, sam: Member, robin: Member
) -> None:
    """Nothing is taken from there, whoever wrote it."""
    world.opt_out(sam)
    world.write(robin, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, False)
    world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, True)
    world.settle()
    assert world.archive.places(GENERAL) == []


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("older", [False, True])
def test_they_write_while_the_first_page_is_on_its_way(
    world: World, sam: Member, robin: Member, older: bool, deleted: bool
) -> None:
    """The page doesn't have their message, so it can't tell what the placeholder stands for."""
    if older:  # one is stored already, by its event
        world.write(robin, GENERAL)
        world.catch_up()
        world.wait()
    first = world.write(robin, GENERAL)
    world.events.clear()
    if deleted:  # what the page brings then is only the record of it
        world.wait()
    world.ask_page(GENERAL)
    if deleted:
        world.delete(first)
        world.deliver()
    world.opt_out(sam)
    world.write(sam, GENERAL)
    world.catch_up()
    world.settle()


@pytest.mark.parametrize("stored", [False, True])
def test_one_deleted_on_request_isn_t_the_reason(
    world: World, sam: Member, robin: Member, stored: bool
) -> None:
    """Sam's first message is on the page, but deleted here on request, so it leaves no
    placeholder. The one that stands there is for what Sam wrote after the question."""
    post = world.write(sam, GENERAL)
    if stored:
        world.deliver()
    world.events.clear()
    world.remove_here(post)
    world.opt_out(sam)
    world.write(robin, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    world.write(sam, GENERAL)
    world.catch_up()
    assert len(world.archive.places(GENERAL)) == 1
    world.settle()


def test_they_wrote_before_the_first_page(world: World, sam: Member, robin: Member) -> None:
    """Then the page has it, and the placeholder moves there at once."""
    world.opt_out(sam)
    world.write(sam, GENERAL)
    for _ in range(AT_ONCE + 1):
        world.write(robin, GENERAL)
    theirs = world.events.popleft()
    world.events.clear()
    world.events.append(theirs)
    world.deliver()
    world.ask_page(GENERAL)
    world.catch_up()
    assert world.archive.places(GENERAL) == [0]
    world.settle()


def test_a_placeholder_for_somebody_further_up(
    world: World, sam: Member, robin: Member, alex: Member
) -> None:
    """Nothing was stored yet between what Robin wrote in the gap and what Sam wrote after it."""
    world.put_on_list(GENERAL, False)
    world.write(robin, GENERAL)
    world.events.clear()
    world.opt_out(robin)
    world.put_on_list(GENERAL, True)
    world.opt_out(sam)
    between = world.write(alex, GENERAL)
    world.write(sam, GENERAL)
    world.events.popleft()
    world.deliver()
    world.ask_page(GENERAL)
    world.catch_up()
    assert between.taken >= 0
    world.settle()


def test_a_placeholder_beside_what_was_posted_in_a_gap(world: World, sam: Member) -> None:
    """The one it stood for is deleted here on request. What Sam wrote in the gap could be another
    reason, as far as the archive can tell, so it stays."""
    world.opt_out(sam)
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, False)
    world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, True)
    world.remove_here(post)
    world.settle()


def test_a_name_from_before_a_gap_and_a_restore(world: World, sam: Member) -> None:
    """It was stored before the channel went off the list, so the backup may bring it back."""
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.rename(post, "plan")
    world.read_name(post)
    world.put_on_list(GENERAL, False)
    world.backup()
    world.restore()
    world.settle()


def test_no_name_for_a_thread_from_a_gap(world: World, sam: Member) -> None:
    world.write(sam, GENERAL)
    world.catch_up()
    world.put_on_list(GENERAL, False)
    post = world.write(sam, GENERAL)
    world.rename(post, "plan")
    world.catch_up()
    world.put_on_list(GENERAL, True)
    world.read_name(post)
    world.look()
    assert not world._has_name(post)
    world.settle()


def test_read_off_the_list_by_somebody_who_leaves_later(world: World, sam: Member) -> None:
    """Their message isn't stored, and nobody could tell later that an ID kept from it is theirs."""
    world.put_on_list(GENERAL, False)
    world.write(sam, GENERAL)
    world.wait()
    world.ask_page(GENERAL)
    while world.page is not None:
        world.write_row()
    world.opt_out(sam)
    world.settle()


def test_an_old_event_after_it_was_off_the_list(world: World, sam: Member) -> None:
    """It was posted in the gap, so it isn't taken, whatever arrives."""
    world.put_on_list(GENERAL, False)
    post = world.write(sam, GENERAL)
    world.edit(post)
    world.catch_up()
    world.put_on_list(GENERAL, True)
    world.deliver_again(1)
    assert world.archive.read_message(world.ids[post.number][0]) is None
    world.settle()
    assert world.archive.read_message(world.ids[post.number][0]) is None


def test_a_deletion_nobody_understands_off_the_list(world: World, sam: Member) -> None:
    """Nothing notes it, and the old event after that would bring the message back."""
    world.put_on_list(GENERAL, False)
    post = world.write(sam, GENERAL)
    world.delete(post, understood=False)
    world.catch_up()
    world.put_on_list(GENERAL, True)
    world.deliver_again(1)
    assert world.archive.read_message(world.ids[post.number][0]) is None
    world.settle()


@pytest.mark.parametrize("posted", ["before the last start", "in a gap that is asked for"])
@pytest.mark.parametrize("then", ["edited", "deleted"])
def test_an_old_event_that_still_counts(world: World, sam: Member, posted: str, then: str) -> None:
    """What is left (docs/design/leaving.md, section 7): the message can still be taken, and the
    archive chose not to note what happened to it in the gap. So its old version shows until it is
    read, or until the next check if it was deleted."""
    if posted == "before the last start":
        post = world.write(sam, GENERAL)
        world.put_on_list(MEDIA, False)  # a start that sees the channel listed
        world.put_on_list(GENERAL, False)
    else:
        world.put_on_list(GENERAL, False)
        post = world.write(sam, GENERAL)
    if then == "edited":
        world.edit(post)
    else:
        world.delete(post, understood=False)
    world.catch_up()
    world.put_on_list(GENERAL, True)
    if posted == "in a gap that is asked for":
        world.ask_for_gaps(GENERAL)
    world.deliver_again(1)
    shown = world.archive.read_message(world.ids[post.number][0])
    assert shown is not None
    assert shown["content"] == post.versions[0].words
    world.settle()


def test_written_after_the_end_of_a_page_was_read(world: World, sam: Member, alex: Member) -> None:
    """No entry was read on that page, so its answer says nothing about what comes after it."""
    world.remove_here(world.write(alex, GENERAL))
    world.wait()
    world.ask_page(GENERAL)
    world.write(sam, GENERAL)
    world.catch_up_events()
    world.opt_out(sam)
    world.settle()


@pytest.mark.parametrize("earlier", [False, True])
def test_the_entry_above_is_gone(world: World, sam: Member, alex: Member, earlier: bool) -> None:
    """Sam leaves between two parts of a page. The first ended at a message that isn't an entry, and
    the next one above it was Sam's. ``earlier``: there is one more of Sam's further down."""
    if earlier:
        world.write(sam, GENERAL)
        world.deliver()
    first = world.write(alex, GENERAL)
    world.remove_here(world.write(alex, GENERAL))
    world.write(sam, GENERAL)
    world.write(sam, GENERAL)
    world.deliver()
    world.wait()
    world.ask_page(GENERAL)
    for _ in range(AT_ONCE):
        world.write_row()
    world.opt_out(sam)
    while world.page is not None:
        world.write_row()
    assert world.archive.places(GENERAL) == _at(world, *([None] if earlier else []), first)
    world.settle()


@pytest.mark.parametrize("earlier", [False, True])
def test_written_before_an_entry_the_page_lacks(
    world: World, sam: Member, alex: Member, earlier: bool
) -> None:
    """The same, and an entry above it is newer than the answer."""
    if earlier:
        world.write(sam, GENERAL)
    first = world.write(alex, GENERAL)
    for _ in range(AT_ONCE):
        world.remove_here(world.write(alex, GENERAL))
    world.wait()
    world.ask_page(GENERAL)
    world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.catch_up_events()
    world.opt_out(sam)
    world.catch_up()
    assert world.archive.places(GENERAL) == _at(world, *([None] if earlier else []), first)
    world.settle()


def test_deleted_on_request_after_leaving(world: World, sam: Member, alex: Member) -> None:
    """At the channel's end the placeholder can stay: somebody else could have written after it."""
    world.opt_out(sam)
    post = world.write(sam, GENERAL)
    world.catch_up()
    world.remove_here(post)
    world.write(alex, GENERAL)
    world.settle()


def test_leaving_after_a_restore_without_them(world: World, sam: Member) -> None:
    """The keys have a backup of their own, so there is one whose member the archive lacks."""
    world.backup()
    world.write(sam, GENERAL)
    world.catch_up()
    world.restore()
    world.opt_out(sam)
    world.settle()


def test_a_reply_read_before_what_it_answers(world: World, sam: Member, alex: Member) -> None:
    """Sam leaves in between. Nothing says whose the ID in the reply is until Sam's is read."""
    first = world.write(sam, GENERAL)
    world.write(alex, GENERAL, number=1, answers=first)
    world.events.popleft()
    world.deliver()
    world.opt_out(sam)
    world.settle()


def test_a_reply_to_somebody_who_left(world: World, sam: Member, alex: Member) -> None:
    first = world.write(sam, GENERAL)
    world.write(alex, GENERAL, number=1, answers=first)
    world.catch_up()
    world.opt_out(sam)
    world.write(alex, GENERAL, number=2, answers=first)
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


def test_a_new_message_off_the_list(world: World, sam: Member) -> None:
    world.put_on_list(GENERAL, False)
    post = world.write(sam, GENERAL)
    world.deliver()
    assert world.archive.read_message(world.ids[post.number][0]) is None
    assert world.archive.refused_messages() == {}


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


# ---------- leaving: everything goes, and a placeholder stands there ----------


def _at(world: World, *posts: Post | None) -> list[int]:
    """After these messages; None: at the channel's beginning."""
    return [0 if p is None else world.ids[p.number][0] for p in posts]


def _read(world: World, channel: int = GENERAL) -> None:
    world.wait()
    world.ask_page(channel)
    while world.page is not None:
        world.write_row()


def _rows(world: World, *tables: str) -> int:
    return sum(
        int(row[0])
        for table in tables
        for row in world.conn.execute(f"SELECT count(*) FROM {table}").fetchall()  # noqa: S608
    )


@pytest.mark.parametrize("for_good", [True, False])
def test_leaving_removes_everything(
    world: World, sam: Member, alex: Member, for_good: bool
) -> None:
    before = world.write(alex, GENERAL)
    world.write(sam, GENERAL, with_file=True)
    world.edit(world.write(sam, GENERAL))
    after = world.write(alex, GENERAL)
    world.catch_up()
    world.fetch_files()
    if for_good:
        world.erase(sam)
    else:
        world.opt_out(sam)
    assert world.archive.places(GENERAL) == _at(world, before)  # two in a row are one
    assert world.archive.stored_ids(GENERAL) == _at(world, before, after)
    assert _rows(world, "message_revisions") == 2
    assert _rows(world, "attachments", "redactions", "blob_garbage") == 0
    world.settle()
    assert world.archive.places(GENERAL) == _at(world, before)


def test_written_after_leaving(world: World, sam: Member, alex: Member) -> None:
    """The conversation has no holes, and nothing else is kept."""
    world.opt_out(sam)
    world.write(sam, GENERAL)
    world.catch_up()
    assert world.archive.places(GENERAL) == [0]
    first = world.write(alex, GENERAL)
    world.edit(world.write(sam, GENERAL))
    world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.catch_up()
    assert world.archive.places(GENERAL) == _at(world, None, first)
    world.settle()


def test_coming_back_restores_nothing(world: World, sam: Member, alex: Member) -> None:
    first = world.write(alex, GENERAL)
    old = world.write(sam, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    meanwhile = world.write(sam, GENERAL)
    world.opt_in(sam)
    world.edit(old)
    world.edit(meanwhile)
    new = world.write(sam, GENERAL)
    world.settle()
    assert world._shown(old) is world._shown(meanwhile) is None
    assert world._shown(new) == new.versions[0].words
    assert world.archive.places(GENERAL) == _at(world, first)


def test_out_and_in_a_second_time(world: World, sam: Member) -> None:
    world.opt_out(sam)
    world.opt_in(sam)
    between = world.write(sam, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    world.opt_in(sam)
    world.settle()
    assert world._shown(between) is None
    assert world.archive.places(GENERAL) == [0]


def test_no_way_back_after_an_erasure(world: World, sam: Member) -> None:
    world.erase(sam)
    world.archive.opt_in(SAM.id)
    world.write(sam, GENERAL)
    world.settle()


def test_what_a_placeholder_hangs_on_leaves_too(
    world: World, sam: Member, robin: Member, alex: Member
) -> None:
    first = world.write(alex, GENERAL)
    world.write(robin, GENERAL)
    world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    assert world.archive.places(GENERAL) != _at(world, first)
    world.opt_out(robin)
    assert world.archive.places(GENERAL) == _at(world, first)
    world.settle()


@pytest.mark.parametrize("how", ["on Discord", "here"])
def test_what_a_placeholder_hangs_on_is_deleted(
    world: World, sam: Member, alex: Member, how: str
) -> None:
    """Its record stays, and so does the place."""
    first = world.write(alex, GENERAL)
    world.write(sam, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    if how == "here":
        world.remove_here(first)
    else:
        world.delete(first)
        world.deliver()
    assert world.archive.places(GENERAL) == _at(world, first)
    world.settle()


@pytest.mark.parametrize("sam_was_first", [True, False])
def test_a_message_that_comes_late_beside_a_placeholder(
    world: World, sam: Member, alex: Member, sam_was_first: bool
) -> None:
    """Nothing stored says on which side of the placeholder it belongs. Discord does."""
    first = world.write(alex, GENERAL)
    world.opt_out(sam)
    if sam_was_first:
        world.write(sam, GENERAL)
        late = world.write(alex, GENERAL)
    else:
        late = world.write(alex, GENERAL)
        world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    waiting = next(e for e in world.events if e[1] is late)
    world.events.remove(waiting)
    world.catch_up()
    world.events.append(waiting)
    world.catch_up()
    assert world.archive.places(GENERAL) == _at(world, first)
    _read(world)
    assert world.archive.places(GENERAL) == _at(world, first if sam_was_first else late)
    world.settle()


def test_late_on_both_sides(world: World, sam: Member, alex: Member) -> None:
    """One placeholder becomes two, where a message comes in between."""
    first = world.write(alex, GENERAL)
    world.opt_out(sam)
    world.write(sam, GENERAL)
    late = world.write(alex, GENERAL)
    world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.events.remove(next(e for e in world.events if e[1] is late))
    world.catch_up()
    assert world.archive.places(GENERAL) == _at(world, first)
    _read(world)
    assert world.archive.places(GENERAL) == _at(world, first, late)


def test_the_first_reading_goes_backwards(world: World, sam: Member, alex: Member) -> None:
    """Below what was read, nobody knows yet what it comes after. It stands at the beginning, and
    moves on. If reading stops for good there, it stays: no message's number was kept."""
    world.write(alex, GENERAL)
    second = world.write(alex, GENERAL)
    for _ in range(4):
        world.write(sam, GENERAL)
    last = world.write(alex, GENERAL)
    world.events.clear()
    world.opt_out(sam)
    world.wait()
    world.ask_page(GENERAL)
    for _ in range(3):
        world.write_row()
    assert world.archive.places(GENERAL) == [0]
    assert world.archive.cursor(GENERAL).oldest == world.ids[last.number][0]
    for _ in range(3):
        world.write_row()
    assert world.archive.places(GENERAL) == _at(world, second)
    world.settle()


def test_leaving_between_two_pages(world: World, sam: Member, alex: Member) -> None:
    """The message where reading goes on is removed meanwhile."""
    world.write(alex, GENERAL)
    second = world.write(alex, GENERAL)
    world.write(sam, GENERAL)
    for _ in range(2):
        world.write(alex, GENERAL)
    world.events.clear()
    world.wait()
    world.ask_page(GENERAL)
    for _ in range(3):
        world.write_row()
    world.opt_out(sam)
    assert world.archive.places(GENERAL) == [0]
    world.write_row()
    world.write_row()
    assert world.archive.places(GENERAL) == _at(world, second)
    world.settle()


@pytest.mark.parametrize("earlier", [False, True])
def test_an_answer_from_before_a_placeholder_takes_nothing_away(
    world: World, sam: Member, alex: Member, earlier: bool
) -> None:
    if earlier:
        world.write(sam, GENERAL)
    first = world.write(alex, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    world.wait()
    world.ask_page(GENERAL)
    world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.catch_up()
    assert world.archive.places(GENERAL) == _at(world, *([None] if earlier else []), first)
    world.settle()


def test_deleted_on_discord_after_leaving(world: World, sam: Member, alex: Member) -> None:
    """Nothing tells which placeholder it was, until the channel is read again."""
    first = world.write(alex, GENERAL)
    post = world.write(sam, GENERAL)
    world.write(alex, GENERAL)
    world.catch_up()
    world.opt_out(sam)
    world.delete(post)
    world.deliver()
    assert world.archive.places(GENERAL) == _at(world, first)
    _read(world)
    assert world.archive.places(GENERAL) == []
    world.settle()


def test_placeholders_tell_nobody_apart(
    world: World, sam: Member, robin: Member, alex: Member
) -> None:
    """The same story with the two swapped gives the same rows."""
    told = []
    for channel, (one, two) in ((GENERAL, (sam, robin)), (MEDIA, (robin, sam))):
        posts = [world.write(w, channel) for w in (alex, one, two, alex, one, alex, two, two)]
        told.append((channel, [None, *posts]))
    world.catch_up()
    world.opt_out(sam)
    world.erase(robin)
    world.settle()
    numbers = [
        [_at(world, *posts).index(after) for after in world.archive.places(channel)]
        for channel, posts in told
    ]
    assert numbers == [[1, 4, 6], [1, 4, 6]]
    row = world.conn.execute("SELECT * FROM someone_wrote").description
    assert row is not None
    assert [c.name for c in row] == ["channel_id", "after_id"]


def test_a_restore_after_leaving(world: World, sam: Member, robin: Member, alex: Member) -> None:
    first = world.write(alex, GENERAL)
    old = world.write(sam, GENERAL, with_file=True)
    world.write(robin, GENERAL)
    world.catch_up()
    world.fetch_files()
    world.backup()
    world.opt_out(sam)
    world.opt_in(sam)
    world.opt_out(robin)
    new = world.write(sam, GENERAL)
    world.catch_up()
    world.restore()
    assert world.archive.places(GENERAL) == _at(world, first)
    assert _rows(world, "attachments") == 0
    world.settle()
    assert world._shown(old) is None
    assert world._shown(new) == new.versions[0].words


def test_a_file_that_arrives_after_leaving(world: World, sam: Member) -> None:
    world.write(sam, GENERAL, with_file=True)
    world.deliver()
    world.move_file()
    assert world.download is not None
    world.opt_out(sam)
    world.move_file()
    assert world.seen["a file came too late"] == 1
    world.settle()


@pytest.mark.parametrize("ahead", [-0.4, 0.4])
def test_discords_clock_is_another_one(archive: Archive, pg_conn: Conn, ahead: float) -> None:
    """The return is timed by Discord's clock, like the messages."""
    world = World(archive, pg_conn, ahead=ahead)
    sam = world.members[0]
    world.opt_out(sam)
    old = world.write(sam, GENERAL)
    world.opt_in(sam)
    new = world.write(sam, GENERAL)
    world.settle()
    assert world._shown(old) is None
    assert world._shown(new) == new.versions[0].words


# ---------- the name of a thread, whoever started it ----------


def test_a_list_of_names_from_before_leaving(world: World, sam: Member, robin: Member) -> None:
    post = _named(world, sam, robin)
    world.ask_names()
    world.opt_out(sam)
    world.opt_in(sam)
    world.write_names()
    assert not world._has_name(post)


def test_whoever_started_the_thread_comes_back(world: World, sam: Member, robin: Member) -> None:
    post = _named(world, sam, robin)
    world.opt_out(robin)
    assert not world._has_name(post)
    world.opt_in(robin)
    world.write(robin, GENERAL)
    world.catch_up()
    world.read_name(post)
    assert not world._has_name(post)


def test_a_thread_whose_first_message_is_not_there(
    world: World, sam: Member, robin: Member
) -> None:
    """Nobody can tell it from a thread without one, so it has no name until it is there."""
    world.write(robin, GENERAL)
    world.catch_up()
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.rename(post, "plan")
    world.read_name(post)
    assert not world._has_name(post)
    _read(world)
    world.read_name(post)
    assert _name(world, post) == "plan"


@pytest.mark.parametrize("how", ["deleted", "not understood", "here", "erased", "out"])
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
    elif how == "out":
        world.opt_out(sam)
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
