"""The judge: what the archive may show, and what it must show in the end.

This file is meant to be checked by reading. It knows only what is true on Discord and what the
archive was told, and nothing of how the archive works. ``made_up_discord`` moves things and asks
the judge after every write. The rules are those of ``docs/design/live-capture.md``, section 10.

**What it doesn't judge:** profiles, link previews, mentions, deleted channels, retention and blank
messages. Nor whether the older messages of a member who is out stay visible: that is a question to
the owner, so nothing is demanded of them while their member is out.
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
    deleted: bool = False  # on Discord
    names: list[tuple[datetime, str]] = field(default_factory=list)  # of the thread started from it
    owner: Member | None = None  # who started that thread
    owner_was_out: bool = False  # when the message was written: so old is the thread, too

    # What the archive was told. It counts even if the archive couldn't store it.
    told: int = -1  # the newest version
    told_deleted: bool = False
    not_understood: bool = False  # nobody understood what it was told of the newest version
    unchecked: bool = False  # restored from a backup, and not compared with Discord since
    name_told: bool = False
    name_unchecked: bool = False  # restored, and not read since
    allowed: int = -1  # the newest version it was ever told that no wish kept out
    taken: int = -1  # the same, but since the last restore: what it can have stored
    refused_at: datetime | None = None  # when it was last told of an edit that a wish keeps out
    # When a wish began to hide the stored words, and how many versions were old then.
    hidings: list[tuple[datetime, int]] = field(default_factory=list)
    hiding: bool = False


# ---------- what the archive is told ----------


def told_version(post: Post, version: int, now: datetime) -> None:
    newer = version > post.told
    post.told = max(post.told, version)
    post.not_understood = post.not_understood and version < post.told
    if post.member.erased or post.versions[0].while_out:
        return  # nothing of it was ever let in, so there is nothing to hide
    if not post.member.out and not post.versions[version].while_out:
        post.allowed = max(post.allowed, version)
        post.taken = max(post.taken, version)
        post.hiding = post.hiding and version < post.told
    elif version > max(post.taken, 0) and (newer or post.refused_at is None):
        post.refused_at = now
        # Of a message that isn't stored nothing is remembered yet (step 1 of the design).
        if post.taken >= 0 and not post.hiding and not post.told_deleted:
            post.hidings.append((now, version))
            post.hiding = True


def told_unclear(post: Post, version: int, deletion: bool) -> None:
    """An event that names the message, and nobody understands it."""
    post.told_deleted = post.told_deleted or deletion
    post.not_understood = post.not_understood or version > post.told
    post.told = max(post.told, version)


def told_name(post: Post) -> None:
    """The archive read the name the thread has now."""
    if not post.name_told and not post.hiding:
        # Accepted limit (design, section 8): the message was marked, and the mark lifted again,
        # before the thread was first saved. Only in this order may its name say the old words.
        post.hidings.clear()
    post.name_told = True
    post.name_unchecked = False


def told_restored(post: Post) -> None:
    post.unchecked = post.name_unchecked = True
    post.taken = -1  # what the backup holds of it is older, or nothing


# ---------- the rules ----------


def forbids(post: Post, version: int) -> str | None:
    """Why this version must not be shown now, or None if it may be."""
    if post.told_deleted:
        return "it was deleted"
    if post.member.erased:
        return "its member was erased"
    if version < post.told:
        return f"the archive was told of version {post.told}"
    if post.versions[version].while_out or post.versions[0].while_out:
        return "its member was out when they wrote it"
    if version > post.allowed:
        return "the archive was only told of it against a wish"
    if post.unchecked:
        return "its channel wasn't checked since the restore"
    return None


def forbids_name(post: Post, name: str) -> bool:
    """A thread's name often quotes the message it was started from. If those words were replaced
    while the member was out, the name goes, too. Whoever gives it after that knows what they do.
    The name is the words of whoever started the thread, so it goes with them as well."""
    if post.name_unchecked or (post.owner is not None and post.owner.erased):
        return True
    if post.not_understood and not (post.told_deleted or post.member.erased):
        return True  # once the message is removed, nothing newer of it is waited for
    given = max((at for at, n in post.names if n == name), default=None)
    return any(
        name in [v.words for v in post.versions[:old]] and (given is None or given <= since)
        for since, old in post.hidings
    )


def must_be_gone(post: Post) -> bool:
    """In the end, nothing at all is stored of it."""
    return post.deleted or post.member.erased or post.versions[0].while_out


def must_be_shown(post: Post) -> bool:
    """In the end, its newest version is shown. Or hiding everything would be a way to pass."""
    last, back = post.versions[-1], post.member.last_in
    if must_be_gone(post) or post.member.out or last.while_out:
        return False
    # Kept out once by a wish: only an edit from after they came back brings it back.
    return post.refused_at is None or (back is not None and last.at > back)


def newest_was_let_in(post: Post) -> bool:
    """Then what was noted is all the archive has to ask for: it needn't read the channel again."""
    return post.allowed == len(post.versions) - 1 and must_be_shown(post)


def name_must_be_shown(post: Post) -> bool:
    """After two readings that differ, the thread's newest name is shown if its message is."""
    owner = post.owner
    if owner is None or owner.erased or owner.out or post.owner_was_out:
        return False
    return must_be_shown(post)
