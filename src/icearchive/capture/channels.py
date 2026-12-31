"""Which channels capture may read: only the ones the admin listed.

* A listed channel covers its public threads, including ones made later.
* A **private** thread, or one not known to be public, is captured only if its own ID is listed:
  listing its channel says nothing about a conversation most of that channel can't see.
* A listed thread whose channel isn't listed needs that channel's **row** in the store, unlisted,
  and nothing else of it: it is in ``parents``, not in ``chosen``.
* Listing a category doesn't list the channels in it. The admin names each channel.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from icearchive.model import Channel


@dataclass(frozen=True)
class Selection:
    chosen: tuple[Channel, ...]  # listed channels first, then their threads, each by ID
    missing: tuple[int, ...]  # listed IDs the source doesn't have: deleted, unreadable or mistyped
    parents: tuple[Channel, ...] = ()  # store these first, unlisted; capture nothing from them


def is_listed(channel: Channel, listed: frozenset[int]) -> bool:
    if channel.id in listed:
        return True
    return channel.is_thread and channel.private is False and channel.parent_id in listed


def is_wanted(
    channel_id: int, parent_id: int | None, is_thread: bool, listed: Iterable[int]
) -> bool:
    """Whether a stored channel the source doesn't show may still be on the list. For a thread that
    includes its channel's listing, since nobody can say now whether it is private."""
    wanted = frozenset(listed)
    return channel_id in wanted or (is_thread and parent_id in wanted)


def select(channels: Iterable[Channel], listed: Iterable[int]) -> Selection:
    """Pick the channels to capture from the settings file's ``discord.channels``."""
    wanted = frozenset(listed)
    known = {c.id: c for c in channels}
    picked = [c for c in known.values() if is_listed(c, wanted)]
    homeless = {c.id for c in picked if c.is_thread and c.parent_id not in known}
    chosen = sorted((c for c in picked if c.id not in homeless), key=lambda c: (c.is_thread, c.id))
    needed = {c.parent_id for c in chosen if c.is_thread} - {c.id for c in chosen}
    return Selection(
        chosen=tuple(chosen),
        missing=tuple(sorted((wanted - known.keys()) | homeless)),
        parents=tuple(known[p] for p in sorted(p for p in needed if p is not None)),
    )
