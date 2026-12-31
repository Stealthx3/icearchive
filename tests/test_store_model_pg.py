"""The store against a model of what it may show, after every write. See ``store_model``.

Random steps find orders nobody thought of, but don't say which rule they cover. So every rule also
has a scenario of its own. Those of rules that aren't built yet are expected to fail, strictly: the
change that builds one has to take its mark away.
"""

from __future__ import annotations

import random
from collections import Counter

import pytest

from icearchive.model import Channel
from icearchive.store.archive import Archive
from tests.pg import Conn
from tests.store_model import Member, World
from tests.synthetic import ALEX, GENERAL, GUILD, MEDIA, ROBIN, SAM

pytestmark = pytest.mark.pg

SEEDS = range(40)
STEPS = 70
_reached: Counter[str] = Counter()
_ran: set[int] = set()


def not_built(why: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"step 1: {why}")


@pytest.fixture
def world(archive: Archive, pg_conn: Conn) -> World:
    archive.save_channel(Channel(MEDIA, GUILD, "media"), archived=True)
    return World(archive, pg_conn, [GENERAL, MEDIA], [SAM, ALEX, ROBIN])


@pytest.fixture
def sam(world: World) -> Member:
    return world.members[0]


@pytest.mark.parametrize("seed", SEEDS)
def test_random_steps(world: World, seed: int) -> None:
    chance = random.Random(seed)  # noqa: S311  (the same steps every time)
    for _ in range(STEPS):
        world.step(chance)
    world.settle()
    _reached.update(world.seen)
    _ran.add(seed)


def test_the_seeds_reach_every_case() -> None:
    """Or the test above proves less than it seems to."""
    if _ran != set(SEEDS):
        pytest.skip("not every seed ran")
    for case in (
        "deleted",
        "deleted before it was stored",
        "not understood",
        "an edit against a wish",
        "hidden",
        "restored",
        "shown in the end",
    ):
        assert _reached[case] >= 20, (case, _reached)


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


def test_an_edit_while_out_that_arrives_after_the_opt_in(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.opt_out(sam)
    world.edit(post)
    world.opt_in(sam)
    world.deliver()
    world.edit(post)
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


def test_a_thread_named_after_words_that_were_replaced(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(world.members[2], GENERAL)  # the thread's owner has to be known
    world.deliver()
    world.rename(post, post.versions[0].words)
    world.read_name(post)
    assert world.archive.channel_name(post.id) == post.versions[0].words
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.read_name(post)
    world.rename(post, "something else")
    world.read_name(post)
    assert world.archive.channel_name(post.id) == "something else"


# ---------- one per rule that isn't ----------


@not_built("note the ID of an edit that is refused for a wish")
def test_an_edit_while_out_and_a_page_on_its_way(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.opt_out(sam)
    world.edit(post)
    world.deliver()
    world.opt_in(sam)
    world.settle()


@not_built("a margin for answers that lag")
def test_an_answer_that_lags(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.edit(post, understood=False)
    world.deliver()
    world.ask_page(GENERAL, stale=lambda _post: 0)
    world.settle()


@not_built("note the ID of a deletion nobody understands")
def test_a_deletion_nobody_understands(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.events.clear()
    world.ask_page(GENERAL)
    world.delete(post, understood=False)
    world.deliver()
    world.settle()


@not_built("thread names by the count of hidings")
def test_a_rename_the_archive_had_not_noticed(world: World, sam: Member) -> None:
    post = world.write(sam, GENERAL)
    world.deliver()
    world.write(world.members[2], GENERAL)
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


@not_built("the store refuses new messages off the list")
def test_a_new_message_off_the_list(world: World, sam: Member) -> None:
    world.archive.unlist(GENERAL)
    post = world.write(sam, GENERAL)
    world.deliver()
    assert world.archive.read_message(post.id) is None
