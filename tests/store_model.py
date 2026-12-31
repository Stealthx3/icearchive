"""The judge: what the archive may show, and what it must show in the end.

This file is meant to be checked by reading. It knows only what is true on Discord and what the
archive was told, and nothing of how the archive works. ``made_up_discord`` moves things and asks
the judge after every write. The rules are those of ``docs/design/live-capture.md``, section 10.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Member:
    name: str
    out: bool = False
    erased: bool = False
    last_in: datetime | None = None  # when they last came back


@dataclass
class Version:
    """What a message said from ``at`` on. ``while_out``: written while its member was out."""

    at: datetime
    words: str
    files: frozenset[int]
    while_out: bool


@dataclass
class Post:
    number: int
    member: Member
    versions: list[Version]
    deleted_at: datetime | None = None  # on Discord
    removed_here: bool = False  # on request, while it stays on Discord
    names: list[tuple[datetime, str]] = field(default_factory=list)  # of the thread started from it

    # What the archive was told. It counts even if the archive couldn't store it.
    told: int = -1  # the newest version
    told_deleted: bool = False
    unchecked: bool = False  # restored from a backup, and not compared with Discord since
    taken: int = -1  # the newest version it was told that no wish kept out
    refused_at: datetime | None = None  # when it was last told of an edit that a wish keeps out
    # When a wish began to hide the stored words, and how many versions were old then.
    hidings: list[tuple[datetime, int]] = field(default_factory=list)
    hiding: bool = False


# ---------- what the archive is told ----------


def told_version(post: Post, version: int, now: datetime) -> None:
    newer = version > post.told
    post.told = max(post.told, version)
    if post.member.erased:
        return
    if not post.member.out and not post.versions[version].while_out:
        post.taken = max(post.taken, version)
        post.hiding = post.hiding and version < post.told
    elif version > max(post.taken, 0) and (newer or post.refused_at is None):
        post.refused_at = now
        # If it isn't stored, there is no mark, and so nothing that hides its thread's name.
        if post.taken >= 0 and not post.hiding:
            post.hidings.append((now, version))
            post.hiding = True


def told_restored(post: Post) -> None:
    post.unchecked = True
    post.taken = -1  # what the backup holds of it is older, or nothing


# ---------- the rules ----------


def forbids(post: Post, version: int) -> str | None:
    """Why this version must not be shown now, or None if it may be."""
    if post.told_deleted or post.removed_here:
        return "it was deleted"
    if post.member.erased:
        return "its member was erased"
    if version < post.told:
        return f"the archive was told of version {post.told}"
    if post.versions[version].while_out or post.versions[0].while_out:
        return "its member was out when they wrote it"
    if post.unchecked:
        return "its channel wasn't checked since the restore"
    return None


def forbids_name(post: Post, name: str) -> bool:
    """A thread's name often quotes the message it was started from. If those words were replaced
    while the member was out, the name goes, too. Whoever gives it after that knows what they do."""
    given = max((at for at, n in post.names if n == name), default=None)
    return any(
        name in [v.words for v in post.versions[:old]] and (given is None or given <= since)
        for since, old in post.hidings
    )


def must_be_gone(post: Post) -> bool:
    """In the end, nothing at all is stored of it."""
    return post.deleted_at is not None or post.removed_here or post.member.erased


def must_be_shown(post: Post) -> bool:
    """In the end, its newest version is shown. Or hiding everything would be a way to pass."""
    last, back = post.versions[-1], post.member.last_in
    if must_be_gone(post) or post.member.out or post.versions[0].while_out or last.while_out:
        return False
    # Kept out once by a wish: only an edit from after they came back brings it back.
    return post.refused_at is None or (back is not None and last.at > back)
