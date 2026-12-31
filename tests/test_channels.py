from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from icearchive.capture.channels import select
from icearchive.config import load
from icearchive.model import Channel, Guild
from tests.synthetic import GENERAL, GUILD, MEDIA, UNLISTED

GENERAL_CH = Channel(GENERAL, GUILD, "general")
MEDIA_CH = Channel(MEDIA, GUILD, "media")
UNLISTED_CH = Channel(UNLISTED, GUILD, "not-archived")
THREAD = Channel(GENERAL + 500, GUILD, "a thread", "thread", parent_id=GENERAL, private=False)


def test_only_listed_channels_are_chosen() -> None:
    got = select([UNLISTED_CH, MEDIA_CH, GENERAL_CH], [GENERAL, MEDIA])
    assert got.chosen == (GENERAL_CH, MEDIA_CH)
    assert got.missing == ()


def test_an_empty_list_chooses_nothing() -> None:
    assert select([GENERAL_CH, THREAD], []).chosen == ()


def test_public_threads_follow_their_channel() -> None:
    other = replace(THREAD, id=UNLISTED + 500, parent_id=UNLISTED)
    got = select([THREAD, other, GENERAL_CH, UNLISTED_CH], [GENERAL])
    assert got.chosen == (GENERAL_CH, THREAD)


def test_private_threads_need_their_own_listing() -> None:
    private = replace(THREAD, private=True)
    assert select([GENERAL_CH, private], [GENERAL]).chosen == (GENERAL_CH,)
    got = select([GENERAL_CH, private], [private.id])
    assert got.chosen == (private,)
    assert got.parents == (GENERAL_CH,)  # its row only
    assert select([GENERAL_CH, private], [GENERAL, private.id]).parents == ()


def test_a_thread_whose_channel_is_unknown_is_missing() -> None:
    private = replace(THREAD, private=True)
    got = select([private], [private.id])
    assert got.chosen == ()
    assert got.missing == (private.id,)


def test_a_thread_not_known_to_be_public_counts_as_private() -> None:
    unknown = Channel(GENERAL + 501, GUILD, "a thread", "thread", parent_id=GENERAL)
    assert unknown.private is None
    assert select([GENERAL_CH, unknown], [GENERAL]).chosen == (GENERAL_CH,)
    assert select([GENERAL_CH, unknown], [unknown.id]).chosen == (unknown,)


def test_names_stay_out_of_reprs() -> None:
    assert "a thread" not in repr(THREAD)
    assert "Example Server" not in repr(Guild(GUILD, "Example Server"))


def test_a_category_does_not_list_its_channels() -> None:
    category = 910000000000000900
    assert select([replace(GENERAL_CH, parent_id=category)], [category]).chosen == ()


def test_missing_ids_are_reported() -> None:
    assert select([GENERAL_CH], [GENERAL, 7, 5]).missing == (5, 7)


def test_the_list_comes_from_the_settings_file(settings_file: Path) -> None:
    listed = load(settings_file, environ={}).discord.channels
    here = Channel(listed[0], GUILD, "listed")
    assert select([here, UNLISTED_CH], listed) == select([here], listed)
    assert select([here, UNLISTED_CH], listed).missing == listed[1:]
