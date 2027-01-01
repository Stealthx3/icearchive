"""The judge: what the archive may show, and what it must show in the end.

This file is meant to be checked by reading. It knows only what is true on Discord and what the
archive was told, and nothing of how the archive works. ``made_up_discord`` moves things and asks
the judge after every write. The rules are those of ``docs/design/leaving.md``, section 6, and of
``docs/design/live-capture.md``, section 10.

**What it doesn't judge:** profiles, link previews, mentions, deleted channels, retention, blank
messages, and what a reply still holds of a message that was deleted. Those have tests of their own,
or are named in ``docs/design/leaving.md``, section 7.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Member:
    name: str
    out: bool = False  # left the archive, for good or not
    erased: bool = False  # for good


@dataclass
class Version:
    """What a message said from ``at`` on."""

    at: datetime
    words: str
    files: frozenset[int]


@dataclass
class Post:
    number: int
    member: Member
    versions: list[Version]
    someone: bool = False  # its member was out when they wrote it, or left afterwards: for good
    deleted_at: datetime | None = None  # on Discord
    removed_here: bool = False  # on request, while it stays on Discord
    names: list[tuple[datetime, str]] = field(default_factory=list)  # of the thread started from it
    owner: Member | None = None  # who started that thread
    owner_left: bool = False  # was out when it was started, or left afterwards: for good
    answers: Post | None = None  # the message it replies to
    says_whose: bool = True  # Discord says who wrote that one

    # What the archive was told. It counts even if the archive couldn't store it; but not what it
    # was told of a message it didn't have while the channel was off the list. (Only the few from
    # before the last start can still be taken afterwards: see docs/design/leaving.md, section 7.)
    told: int = -1  # the newest version
    told_deleted: bool = False
    gone: bool = False  # the same, since the last restore
    not_understood: bool = False  # nobody understood what it was told of the newest version
    unchecked: bool = False  # restored from a backup, and not compared with Discord since
    name_unchecked: bool = False  # restored, and not read since
    allowed: int = -1  # the newest version it was ever told that it could take
    taken: int = -1  # the same, but since the last restore: what it can have stored
    passed_over: bool = False  # posted in a gap: while its channel was off the list, or just before
    asked_for: bool = False  # the operator had that gap read after all
    told_gone: bool = False  # the archive had it, or was told of it, after its member left
    placed: bool = False  # it must have a placeholder: it was stored, or told of by an event
    reason: bool = False  # the archive had it once, or was told of it while it took it


# ---------- what the archive is told ----------


def told_version(post: Post, version: int, listed: bool = True, event: bool = False) -> None:
    """``listed``: whether the admins want its channel archived. If not, nothing new is taken. Nor
    is, ever after, what was posted in a gap."""
    listed = listed and not post.passed_over
    if post.someone:
        post.told_gone = True
        taken = listed and not _removed(post)
        post.reason = post.reason or taken
        post.placed = post.placed or (event and taken)
        return
    if noted_nowhere(post, listed):
        return
    post.told = max(post.told, version)
    post.not_understood = post.not_understood and version < post.told
    post.allowed = max(post.allowed, version)
    if listed or post.taken >= 0:
        post.taken = max(post.taken, version)
        post.reason = True


def noted_nowhere(post: Post, listed: bool) -> bool:
    """The archive chooses not to note an event about a message that it doesn't have and doesn't
    take: that would be a list of messages from channels nobody wants archived."""
    return post.allowed < 0 and (post.passed_over or not listed)


def told_unclear(post: Post, version: int, deletion: bool, listed: bool = True) -> None:
    """An event that names the message, and nobody understands it."""
    if noted_nowhere(post, listed):
        return
    listed = listed and not post.passed_over
    post.told_deleted = post.told_deleted or deletion
    if listed or post.taken >= 0:
        post.not_understood = post.not_understood or version > post.told
    post.told = max(post.told, version)


def told_deleted(post: Post) -> None:
    post.told_deleted = post.gone = True


def told_left(post: Post) -> None:
    """Its member left, for good or not."""
    was_there = post.taken >= 0 and not _removed(post)
    post.placed = post.placed or was_there
    post.told_gone = post.told_gone or post.taken >= 0
    post.someone = True


def told_passed_over(post: Post) -> None:
    """Its channel is on the list again, and the last start that saw it there before was older than
    the message. What is stored of it stays, and can change."""
    post.passed_over = True


def told_asked_for(post: Post) -> None:
    """The operator wants what was passed over after all."""
    post.asked_for = post.asked_for or post.passed_over
    post.passed_over = False


def told_name(post: Post) -> None:
    """The archive read the name the thread has now."""
    post.name_unchecked = False


def told_restored(post: Post) -> None:
    post.unchecked = post.name_unchecked = True
    post.taken = -1  # what the backup holds of it is older, or nothing
    post.gone = post.placed = post.told_gone = False  # the backup can be from before


# ---------- the rules ----------


def _removed(post: Post) -> bool:
    return post.told_deleted or post.removed_here


def forbids(post: Post, version: int) -> str | None:
    """Why this version must not be shown now, or None if it may be."""
    if _removed(post):
        return "it was deleted"
    if post.someone:
        return "its member left after writing it, or was out"
    if post.passed_over and post.allowed < 0:
        return "it was posted in a gap, and nobody asked for that"
    if version < post.told:
        return f"the archive was told of version {post.told}"
    if version > post.allowed:
        return "the archive was only told of it while its channel was off the list"
    if post.unchecked:
        return "its channel wasn't checked since the restore"
    return None


def no_trace_allowed(post: Post) -> bool:
    """Nothing may hold its ID: its member left. (A record of its deletion from before they left
    holds the ID, and no longer whose it was.)"""
    return post.someone and not (_removed(post) or post.deleted_at is not None)


def no_reply_may_name(post: Post) -> bool:
    """A reply can be read before what it answers, and holds its ID. If that member leaves before
    the archive reads theirs, nothing it stores says whose the ID is. Once it reads it, it goes."""
    return no_trace_allowed(post) and post.told_gone


def reply_must_be_linked(post: Post) -> bool:
    """In the end. Or keeping no reply's target would be a way to pass."""
    to = post.answers
    return (
        to is not None
        and post.says_whose
        and must_be_shown(post)
        and must_be_shown(to)
        and not (to.passed_over or to.asked_for)
    )


def name_must_be_gone(post: Post) -> bool:
    """A thread's name often quotes the message it was started from. So none is stored, and not only
    hidden, once that message went, whichever way; nor once whoever started the thread left."""
    return post.someone or post.removed_here or post.gone or post.owner_left


def forbids_name(post: Post) -> bool:
    if name_must_be_gone(post) or post.name_unchecked:
        return True
    if post.passed_over and not post.reason:
        return True  # started in a gap: not taken, no more than its first message
    return post.not_understood and not post.told_deleted  # then nothing newer is waited for


def must_be_gone(post: Post) -> bool:
    """In the end, nothing at all is stored of it."""
    return post.deleted_at is not None or post.removed_here or post.someone


def must_be_shown(post: Post) -> bool:
    """In the end, its newest version is shown. Or hiding everything would be a way to pass."""
    return not must_be_gone(post) and (post.taken >= 0 or not post.passed_over)


def newest_was_let_in(post: Post) -> bool:
    """Then what was noted is all the archive has to ask for: it needn't read the channel again."""
    return post.allowed == len(post.versions) - 1 and must_be_shown(post)


def name_must_be_shown(post: Post) -> bool:
    """Not if the thread was started in a gap: its name is taken no more than its messages."""
    if post.passed_over:
        return False
    return must_be_shown(post) and post.owner is not None and not post.owner_left


# ---------- placeholders: "Someone wrote something here." ----------


def must_have_a_place(post: Post) -> bool:
    """A placeholder that the archive had reason for doesn't vanish, unless its message did."""
    return post.someone and post.placed and post.deleted_at is None and not _removed(post)


def places_at_the_end(
    posts: Sequence[tuple[int, Post]], entries: Sequence[int]
) -> tuple[set[int], set[int]]:
    """After which entries of a channel a placeholder must stand in the end, and after which one
    may. ``posts``: all there ever were, with their IDs. ``entries``: the IDs of what others wrote
    and the archive stores, or has a record of. 0 is the channel's beginning.

    Exactly one wherever somebody who left wrote between two entries, however many wrote there, and
    none elsewhere. Where none must stand, one may if the archive ever had a reason for it: it had
    a message there, or was told of it while it took it. And if it can't know that the reason is
    gone: that message was deleted on Discord; or it was deleted here on request, and nothing newer
    stands in the channel, or something from a gap stands beside it, of which reading says nothing.
    What was posted in a gap is no reason itself. But beside it a placeholder may also stand for
    somebody further up, from when nothing was stored in between."""
    must: set[int] = set()
    reason: set[int] = set()
    unknown: set[int] = {max(entries, default=0)}
    beside_a_gap: set[int] = set()
    for message_id, post in posts:
        if not post.someone:
            continue
        after = max((e for e in entries if e < message_id), default=0)
        if post.deleted_at is None and not post.passed_over and not post.removed_here:
            must.add(after)
        if post.reason:
            reason.add(after)
        if not post.removed_here and (post.passed_over or post.reason):
            unknown.add(after)
        if post.passed_over and not post.removed_here:
            beside_a_gap.add(after)
    return must, must | (reason & unknown) | {
        e for e in beside_a_gap if e <= max(reason, default=-1)
    }
