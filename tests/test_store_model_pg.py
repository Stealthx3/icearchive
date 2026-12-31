"""The store against a model of what it may show, after every write. See ``store_model``.

Random steps find orders nobody thought of, but don't say which rule they cover. So every rule also
has a scenario of its own. Those of rules that aren't built yet must fail: the change that builds
one has to take its mark away.
"""

from __future__ import annotations

import functools
import os
import random
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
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
Scenario = Callable[..., None]
TOLD = "shows version 0, but the archive was told of version 1"
_reached: Counter[str] = Counter()
_ran: set[int] = set()
_shortened: list[int] = []


def not_built(rule: str, fails_with: str) -> Callable[[Scenario], Scenario]:
    """The scenario must fail, and for the right reason."""

    def mark(scenario: Scenario) -> Scenario:
        @functools.wraps(scenario)
        def run(**given: Any) -> None:
            with pytest.raises(AssertionError, match=fails_with):
                scenario(**given)
            pytest.xfail(f"step 1: {rule}")

        return run

    return mark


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
    ):
        assert _reached[case] >= len(SEEDS) / 4, (case, _reached)


# ---------- one scenario per rule that is built ----------


def test_a_deletion_before_an_older_page(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.delete(post)
    world.deliver()
    world.settle()


def test_an_older_page_after_an_edit(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL, with_file=True)
    world.deliver()
    world.ask_page(GENERAL)
    world.edit(post, keep_files=False)
    world.deliver()
    world.settle()


def test_an_event_that_waited_while_the_message_was_read(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.edit(post)
    world.edit(post)
    world.ask_one(post)
    world.settle()


def test_an_older_page_after_an_edit_nobody_understands(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.ask_page(GENERAL)
    world.edit(post, understood=False)
    world.deliver()
    world.settle()


def test_that_edit_before_the_message_is_stored(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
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
    world.ask_page(GENERAL)
    world.delete(post)
    world.deliver()
    world.settle()


def test_an_edit_of_an_erased_member_leaves_no_note(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.erase(sam)
    world.edit(post)
    world.catch_up()
    assert world.archive.refused_messages() == {}
    world.edit(post)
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
    world.archive.unlist(GENERAL)
    world.edit(kept)
    world.delete(gone)
    world.settle()


# ---------- one per rule that isn't ----------


@not_built(
    "remember an edit that is refused for a wish",
    TOLD,
)
def test_an_edit_while_out_and_a_page_on_its_way(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.opt_in(sam)
    world.settle()


@not_built(
    "remember an edit that is refused for a wish",
    TOLD,
)
def test_an_edit_while_out_that_is_read_before_the_first_event(world: World, sam: Member) -> None:
    """Found by the random steps. The reader is told of the edit while the first event waits."""
    post = world.write(sam, GENERAL)
    world.opt_out(sam)
    world.edit(post)
    world.opt_in(sam)
    world.ask_one(post)
    world.settle()


@not_built("a margin for answers that lag", TOLD)
def test_an_answer_that_lags(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post, understood=False)
    world.deliver()
    world.ask_page(GENERAL, late=True)
    world.settle()


@not_built("note the ID of a deletion nobody understands", "but it was deleted")
def test_a_deletion_nobody_understands(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.delete(post, understood=False)
    world.deliver()
    world.settle()


@not_built("thread names by the count of hidings", "name still says old words")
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


@not_built("the store refuses new messages off the list", "off the list is stored")
def test_a_new_message_off_the_list(world: World, sam: Member) -> None:
    world.archive.unlist(GENERAL)
    post = world.write(sam, GENERAL)
    world.deliver()
    assert world.archive.read_message(world.ids[post.number][0]) is None, "off the list is stored"
